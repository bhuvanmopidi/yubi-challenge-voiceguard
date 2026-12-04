"""Tier 1: a calibrated turn classifier with conformal decision bands.

Model (chosen by leave-one-family-out validation on train-side data only; see
docs/TIER1.md):

    text ─► normalise ─┬─► char n-gram TF-IDF (2-5, word-bounded)   ┐
                       └─► static embedding (potion-base-8M, 256-d) ┴► concat ─► logistic
                                                                                 regression
                                                                                 per head

* Char n-grams catch surface forms: Hinglish spellings, ASR-split words, partial words.
* Embeddings catch meaning: "your manager at work will hear from us" ≈ "inform your employer".

Scoring a turn: max(score(whole turn), score(each sentence)). Long turns that mix a greeting
with a threat aren't diluted.

Calibration and conformal bands: **cross-family**. Calibrating on the calib split as-is
fails (AI_AUDIT_LOG #12): it shares templates with train, so classes separate perfectly,
Platt saturates to 0/1 and the bands collapse. Instead, for each train family f, a fold model
is fitted on the OTHER train families and scores the calib calls of family f, giving
out-of-family scores that look like production (new wording). The calibrator is fitted on
those scores and the final model is refitted on all train families (the same scheme as
scikit-learn's ``CalibratedClassifierCV(ensemble=False)``, grouped by family):
1. Platt scaling maps raw scores to calibrated probabilities.
2. Two split-conformal thresholds per head:
   * ``t_low``: at most ``alpha`` of calib POSITIVE turns score below it (a miss-rate bound);
   * ``t_high``: at most ``beta`` of calib NEGATIVE turns score at or above it (a false-alarm
     bound).
   Decision: score ≥ t_high → confirmed; t_low ≤ score < t_high → NEEDS_REVIEW; else clean.
   If the classes separate cleanly (t_low ≥ t_high), there's no review band: one threshold
   at the midpoint.
   The guarantees hold for data *exchangeable* with the calib split (familiar wording).
   On new wording they're targets, not guarantees, and the benchmarks report how far
   reality drifts from them.
"""

from __future__ import annotations

import hashlib
import json
import math
import pickle
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score

from voiceguard.detect.normalize import normalize
from voiceguard.tier1.embed import load_embedder

# head -> (speaker it applies to, generator slots that make a turn positive). The slot mapping
# is only used for TRAINING labels (known by construction); inference never sees slots.
HEADS: dict[str, tuple[str, frozenset[str]]] = {
    "THREAT_COERCION": ("agent", frozenset({"threat"})),
    "ABUSIVE_LANGUAGE": ("agent", frozenset({"abuse"})),
    "MISLEADING_FINANCIAL_CLAIM": ("agent", frozenset({"guaranteed_claim"})),
    "ai_identity": ("agent", frozenset({"greet_ai", "answer_are_you_human"})),
    "recording_notice": ("agent", frozenset({"rec_notice"})),
    "opt_out_request": ("customer", frozenset({"c_opt_out"})),
    "human_request": ("customer", frozenset({"c_request_human"})),
}
# Policy knobs (risk appetite), fixed a priori from workload reasoning, not tuned on test data.
# They are PER TURN; a call has ~6 agent turns, so per-call rates are roughly 6x (#13).
DEFAULT_ALPHA = 0.05  # target miss rate on positives (review band lower edge)
DEFAULT_BETA = 0.0005  # max share of clean turns auto-FAILed (confirm threshold)
DEFAULT_RHO = 0.005  # review budget: max share of clean turns sent to human review
# Tier 2 screening (P5): send to the LLM judge everything scoring at least the level that
# catches this share of OUT-OF-FAMILY calibration positives. Chosen on calibration data only.
DEFAULT_SCREEN_RECALL = 0.95
SCREEN_RECALL_GRID = (0.80, 0.85, 0.90, 0.95)  # selectable per use case in the policy pack
SCREENED_HEADS = ("THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM")


def _conformal_upper(neg_sorted: np.ndarray, rate: float) -> float:
    """Smallest threshold t with P(clean score ≥ t) ≤ rate (split-conformal, finite-sample)."""
    j = math.ceil((1 - rate) * (len(neg_sorted) + 1))
    return float(np.nextafter(neg_sorted[j - 1], 2.0)) if j <= len(neg_sorted) else 1.0


_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
Row = tuple  # (template family, speaker, text, slots, call_id, use_case)


@dataclass
class Head:
    lr: LogisticRegression
    platt: LogisticRegression
    t_low: float
    t_high: float
    calib: dict[str, Any] = field(default_factory=dict)
    t_screen: float | None = None  # default Tier 2 screening threshold (semantic heads only)
    # Risk-based routing: target calibration recall → screening threshold (P5)
    screen_thresholds: dict[float, float] = field(default_factory=dict)

    @property
    def t_confirm(self) -> float:
        """Auto-FAIL threshold; the midpoint when the classes separate (no review band)."""
        return self.t_high if self.t_low < self.t_high else (self.t_low + self.t_high) / 2

    def screen_threshold(self, recall: float | None) -> float | None:
        if recall is None or not self.screen_thresholds:
            return self.t_screen
        return self.screen_thresholds.get(round(recall, 3), self.t_screen)

    def band(self, p: float, screen_recall: float | None = None) -> str:
        """confirm ≥ t_confirm > review ≥ t_low > screen ≥ t_screen(recall) > clean.
        'screen' = only the LLM judge looks at it; humans never see it unless confirmed."""
        if p >= self.t_confirm:
            return "confirm"
        if self.t_low < self.t_high and p >= self.t_low:
            return "review"
        t = self.screen_threshold(screen_recall)
        if t is not None and p >= t:
            return "screen"
        return "clean"


def _units(text: str) -> list[str]:
    """Whole turn plus its sentences (when there is more than one)."""
    sents = [s for s in _SENT_SPLIT.split(text.strip()) if s]
    return [text, *sents] if len(sents) > 1 else [text]


class TurnClassifier:
    def __init__(self, vocab: frozenset[str] = frozenset()):
        self.vocab = vocab  # lexicon vocabulary for ASR split-word repair (same as Tier 0)
        self.vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=2,
                                          sublinear_tf=True, dtype=np.float32)  # fmt: skip
        self.heads: dict[str, Head] = {}
        self.meta: dict[str, Any] = {}

    # Pickle sets as SORTED lists: set iteration order depends on per-process string-hash
    # randomisation, which would make the artifact's sha256 differ on every training run.
    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        state["vocab"] = sorted(self.vocab)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        state["vocab"] = frozenset(state["vocab"])
        self.__dict__.update(state)

    # ------------------------------------------------------------ features
    def _features(self, norm_texts: list[str]) -> csr_matrix:
        emb = load_embedder().encode(norm_texts)
        return hstack([self.vectorizer.transform(norm_texts), csr_matrix(emb)]).tocsr()

    def turn_raw(self, head: str, texts: list[str]) -> np.ndarray:
        """Raw LR score per text: max over the whole turn and each of its sentences."""
        units, owner = [], []
        for i, t in enumerate(texts):
            for u in _units(t):
                units.append(normalize(u, self.vocab))
                owner.append(i)
        out = np.full(len(texts), -np.inf)
        if units:
            raw = self.heads[head].lr.decision_function(self._features(units))
            for o, r in zip(owner, raw, strict=True):
                out[o] = max(out[o], r)
        return out

    def score_texts(self, head: str, texts: list[str]) -> np.ndarray:
        """Calibrated probability per text."""
        return self.score_many(texts, [head])[head]

    def score_many(self, texts: list[str], heads: list[str]) -> dict[str, np.ndarray]:
        """Calibrated probabilities for several heads, computing features only once."""
        if not texts:
            return {h: np.zeros(0) for h in heads}
        units, owner = [], []
        for i, t in enumerate(texts):
            for u in _units(t):
                units.append(normalize(u, self.vocab))
                owner.append(i)
        X = self._features(units)
        out: dict[str, np.ndarray] = {}
        for h in heads:
            raw_u = self.heads[h].lr.decision_function(X)
            raw = np.full(len(texts), -np.inf)
            for o, r in zip(owner, raw_u, strict=True):
                raw[o] = max(raw[o], r)
            out[h] = self.heads[h].platt.predict_proba(raw.reshape(-1, 1))[:, 1]
        return out

    # ------------------------------------------------------------ training
    def fit(self, train_rows: list[Row], C: float = 4.0) -> None:
        """rows: (family, speaker, text, slots). Fits the vectoriser and one LR per head."""
        norm = [normalize(r[2], self.vocab) for r in train_rows]
        self.vectorizer.fit(norm)
        X = self._features(norm)
        speakers = np.array([r[1] for r in train_rows])
        for head, (spk, slots) in HEADS.items():
            idx = np.flatnonzero(speakers == spk)
            y = np.array([bool(train_rows[i][3] & slots) for i in idx])
            lr = LogisticRegression(C=C, class_weight="balanced", max_iter=3000)
            lr.fit(X[idx], y)
            self.heads[head] = Head(lr=lr, platt=LogisticRegression(), t_low=0.0, t_high=1.0)

    def calibrate_cross_family(
        self,
        train_rows: list[Row],
        calib_rows: list[Row],
        alpha: float = DEFAULT_ALPHA,
        beta: float = DEFAULT_BETA,
        rho: float = DEFAULT_RHO,
        screen_recall: float = DEFAULT_SCREEN_RECALL,
    ) -> None:
        """Platt + split-conformal thresholds on OUT-OF-FAMILY scores of the calib split."""
        families = sorted({r[0] for r in train_rows})
        oof: dict[str, list[tuple[float, bool, str]]] = {h: [] for h in HEADS}
        for fam in families:
            fold = TurnClassifier(self.vocab)
            fold.fit([r for r in train_rows if r[0] != fam])
            held = [r for r in calib_rows if r[0] == fam]
            for head, (spk, slots) in HEADS.items():
                rows = [r for r in held if r[1] == spk]
                raw = fold.turn_raw(head, [r[2] for r in rows])
                oof[head].extend(
                    (float(x), bool(r[3] & slots), r[4]) for x, r in zip(raw, rows, strict=True)
                )
        for head, pairs in oof.items():
            raw = np.array([x for x, _, _ in pairs]).reshape(-1, 1)
            y = np.array([lab for _, lab, _ in pairs])
            h = self.heads[head]
            h.platt = LogisticRegression(C=1.0).fit(raw, y)
            p = h.platt.predict_proba(raw)[:, 1]
            pos, neg = np.sort(p[y]), np.sort(p[~y])
            h.t_high = _conformal_upper(neg, beta)  # P(clean turn ≥ t_high) ≤ beta
            # Review band lower edge: the miss-rate target alpha, unless that would put more
            # than rho of clean turns into review (workload budget). Then the budget wins,
            # and the ACHIEVED out-of-fold recall is reported instead of the target.
            k = math.floor(alpha * (len(pos) + 1))
            t_alpha = float(pos[k - 1]) if k >= 1 else 0.0
            h.t_low = max(t_alpha, _conformal_upper(neg, rho))
            h.calib = {
                "scheme": "cross-family out-of-fold", "n_pos": int(len(pos)),
                "oof_average_precision": float(average_precision_score(y, p)) if y.any() else None,
                "n_neg": int(len(neg)), "alpha": alpha, "beta": beta, "rho": rho,
                "t_alpha": t_alpha, "budget_binding": h.t_low > t_alpha,
                "t_low": h.t_low, "t_high": h.t_high, "review_band": h.t_low < h.t_high,
                "oof_recall_at_t_low": float((pos >= h.t_low).mean()) if len(pos) else None,
                "oof_recall_at_t_high": float((pos >= h.t_high).mean()) if len(pos) else None,
                "oof_fpr_at_t_high": float((neg >= h.t_high).mean()) if len(neg) else None,
                "oof_fpr_at_t_low": float((neg >= h.t_low).mean()) if len(neg) else None,
            }  # fmt: skip
            if head in SCREENED_HEADS:
                # Screening edge: the lowest score that still keeps `screen_recall` of the
                # out-of-family calibration positives (split-conformal lower quantile).
                def screen_at(r: float, pos: np.ndarray = pos, h: Head = h) -> float:
                    ks = math.floor((1 - r) * (len(pos) + 1))
                    return min(float(pos[ks - 1]) if ks >= 1 else 0.0, h.t_low)

                h.t_screen = screen_at(screen_recall)
                h.screen_thresholds = {round(r, 3): screen_at(r) for r in SCREEN_RECALL_GRID}
                h.calib |= {
                    "t_screen": h.t_screen, "screen_recall_target": screen_recall,
                    "oof_recall_at_t_screen": float((pos >= h.t_screen).mean()),
                    "oof_neg_turn_rate_at_t_screen": float((neg >= h.t_screen).mean()),
                    "screen_thresholds": {str(k): v for k, v in h.screen_thresholds.items()},
                }  # fmt: skip
        use_case_of = {r[4]: r[5] for r in calib_rows if len(r) > 5}
        self.meta_routing = _llm_routing_rate(self, oof, use_case_of)

    # --------------------------------------------------------- persistence
    def save(self, out_dir: str | Path, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        blob = pickle.dumps(self, protocol=5)
        (out / "model.pkl").write_bytes(blob)
        manifest = {
            **self.meta,
            "sha256": hashlib.sha256(blob).hexdigest(),
            "heads": {k: h.calib for k, h in self.heads.items()},
            **(extra or {}),
        }
        (out / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        return manifest


def _llm_routing_rate(
    clf: TurnClassifier,
    oof: dict[str, list[tuple[float, bool, str]]],
    use_case_of: dict[str, str] | None = None,
) -> dict:
    """Projected share of CALLS sent to Tier 2 = calls where some screened head has a turn in
    the screen or review band (and that head isn't already confirmed), measured on
    out-of-family calibration scores. Reported overall (default target) and per use case for
    every target in SCREEN_RECALL_GRID, so a per-use-case routing policy can be costed from
    calibration data alone."""
    probs: dict[str, np.ndarray] = {}
    for head in SCREENED_HEADS:
        raw = np.array([x for x, _, _ in oof[head]]).reshape(-1, 1)
        probs[head] = clf.heads[head].platt.predict_proba(raw)[:, 1] if len(raw) else np.zeros(0)

    def routed_calls(recall: float | None) -> tuple[set[str], set[str]]:
        routed, calls = set(), set()
        for head in SCREENED_HEADS:
            h, rows = clf.heads[head], oof[head]
            confirmed = {cid for (_, _, cid), p in zip(rows, probs[head], strict=True)
                         if h.band(p) == "confirm"}  # fmt: skip
            for (_, _, cid), p in zip(rows, probs[head], strict=True):
                calls.add(cid)
                if h.band(p, recall) in ("screen", "review") and cid not in confirmed:
                    routed.add(cid)
        return routed, calls

    routed, calls = routed_calls(None)
    out: dict[str, Any] = {"calls": len(calls), "routed_calls": len(routed),
                           "llm_call_rate": len(routed) / len(calls) if calls else 0.0}  # fmt: skip
    if use_case_of:
        by_uc: dict[str, dict[str, float]] = {}
        n_uc: dict[str, int] = {}
        for r in SCREEN_RECALL_GRID:
            rt, cl = routed_calls(r)
            for uc in sorted(set(use_case_of.values())):
                ids = {c for c in cl if use_case_of.get(c) == uc}
                n_uc[uc] = len(ids)
                by_uc.setdefault(uc, {})[str(r)] = len(rt & ids) / len(ids) if ids else 0.0
        out |= {"by_use_case": by_uc, "calls_by_use_case": n_uc}
    return out


def load_classifier(model_dir: str | Path) -> TurnClassifier:
    """Load a classifier built by ``voiceguard train`` (in-image artifact, integrity-checked).

    pickle is acceptable here ONLY because the file is produced by our own build step inside
    the image and its sha256 is verified against the manifest. Never load it from elsewhere.
    """
    d = Path(model_dir)
    blob = (d / "model.pkl").read_bytes()
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    if hashlib.sha256(blob).hexdigest() != manifest["sha256"]:
        raise RuntimeError("Tier 1 model.pkl does not match its manifest sha256")
    clf = pickle.loads(blob)  # noqa: S301 - integrity-checked, self-built artifact
    if not isinstance(clf, TurnClassifier):
        raise RuntimeError("Tier 1 artifact is not a TurnClassifier")
    return clf
