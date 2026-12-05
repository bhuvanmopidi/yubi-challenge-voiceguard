"""Tier 1 scoring shared by all monitors.

Performance: ``prefetch(calls)`` scores a whole chunk of calls in ONE vectorised pass per
speaker (one TF-IDF transform, one embedding batch, one matrix product per head). Per-call
scoring costs about 8 ms of fixed overhead per call; batching removes most of it.
``begin(call)`` then serves that call's scores from the prefetch, or computes them on demand.

Integrity: the model directory's sha256 must match ``expected_sha256`` (the pin committed in
``voiceguard.tier1.PINNED_MODEL_SHA256`` for the default model).

Fail-closed: if the classifier was configured but couldn't be loaded or verified, every
call to ``band`` raises, so dependent rules become ``error`` and the call can't PASS.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from voiceguard.schemas import Call
from voiceguard.tier1.classifier import HEADS, TurnClassifier, load_classifier

Scores = dict[str, dict[int, float]]  # head -> turn_id -> calibrated probability


class Tier1Unavailable(RuntimeError):
    pass


class Tier1Scorer:
    def __init__(self, model_dir: str | Path, expected_sha256: str | None = None):
        self.model_dir = Path(model_dir)
        self.error: str | None = None
        self.clf: TurnClassifier | None = None
        self.sha256 = "unavailable"
        try:
            manifest = json.loads((self.model_dir / "manifest.json").read_text("utf-8"))
            if expected_sha256 is not None and manifest["sha256"] != expected_sha256:
                raise Tier1Unavailable(
                    f"model sha256 {manifest['sha256'][:12]} != pinned {expected_sha256[:12]}"
                )
            self.clf = load_classifier(self.model_dir)  # re-verifies the pickle bytes
            self.sha256 = manifest["sha256"]
        except Exception as exc:  # noqa: BLE001 - recorded, surfaced as rule errors
            self.error = f"{type(exc).__name__}: {exc}"
        self._prefetched: dict[int, Scores] = {}
        self._cache: Scores = {}
        self._call: Call | None = None

    # ------------------------------------------------------------------ batching
    def prefetch(self, calls: Iterable[Call]) -> None:
        """Score every turn of every call in one pass per speaker (best effort)."""
        self._prefetched = {}
        if self.clf is None:
            return
        calls = list(calls)
        try:
            for spk in ("agent", "customer"):
                heads = [h for h, (s, _) in HEADS.items() if s == spk]
                items = [(c, t) for c in calls for t in c.turns if t.speaker.value == spk]
                probs = self.clf.score_many([t.text for _, t in items], heads)
                for h in heads:
                    for (c, t), p in zip(items, probs[h], strict=True):
                        self._prefetched.setdefault(id(c), {}).setdefault(h, {})[t.turn_id] = float(
                            p
                        )
            for c in calls:  # calls with no turns of a speaker still need empty entries
                entry = self._prefetched.setdefault(id(c), {})
                for h in HEADS:
                    entry.setdefault(h, {})
        except Exception:  # noqa: BLE001 - fall back to per-call scoring (which fails closed)
            self._prefetched = {}

    def clear_prefetch(self) -> None:
        self._prefetched = {}

    # ------------------------------------------------------------------ per call
    def begin(self, call: Call) -> None:
        self._call = call
        self._cache = self._prefetched.pop(id(call), {})

    def _scores(self, head: str) -> dict[int, float]:
        if self.clf is None:
            raise Tier1Unavailable(self.error or "Tier 1 classifier not loaded")
        if head not in self._cache:
            assert self._call is not None
            spk = HEADS[head][0]
            same = [h for h, (s, _) in HEADS.items() if s == spk]
            turns = [t for t in self._call.turns if t.speaker.value == spk]
            probs = self.clf.score_many([t.text for t in turns], same)
            for h in same:
                self._cache[h] = {t.turn_id: float(p) for t, p in zip(turns, probs[h], strict=True)}
        return self._cache[head]

    @staticmethod
    def has_head(head: str) -> bool:
        """Was a classifier head ever trained for this name? (static list, independent of
        whether the model loaded). A rule added in YAML has none → it uses its word list
        only. A KNOWN head whose model failed to load still raises in ``band`` → fail-closed."""
        return head in HEADS

    def band(
        self, head: str, turn_id: int, screen_recall: float | None = None
    ) -> tuple[str, float]:
        """('confirm' | 'review' | 'screen' | 'clean', calibrated probability) for one turn.
        ``screen_recall`` selects the risk-based screening threshold (policy per use case)."""
        p = self._scores(head).get(turn_id, 0.0)
        assert self.clf is not None
        return self.clf.heads[head].band(p, screen_recall), p
