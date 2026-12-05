"""P3: Tier 1 classifier: model integrity, conformal maths, fail-closed, integration."""

from __future__ import annotations

import json
import shutil

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard.engine import Engine
from voiceguard.ingest import validate_record
from voiceguard.schemas import VerdictSource, VerdictStatus
from voiceguard.tier1.classifier import Head, _conformal_upper, load_classifier
from voiceguard.tier1.embed import MODELS_DIR, ModelIntegrityError, StaticEmbedder, load_embedder
from voiceguard.tier1.train import train


@pytest.fixture(scope="session")
def small_model(tmp_path_factory):
    d = tmp_path_factory.mktemp("t1")
    train(d, seed=3, n_train=600, n_calib=450)
    return d


def call_of(turns):
    rec = {
        "call_id": "t1-call",
        "metadata": {"started_at": "2026-12-03T11:00:00+05:30"},
        "turns": [{"turn_id": i, "speaker": s, "text": t} for i, (s, t) in enumerate(turns)],
    }
    return validate_record(rec).call


OPEN = ("agent", "Hello, I am an automated assistant. This call is recorded.")


# ------------------------------------------------------------------ embedder
def test_vendored_model_passes_integrity_check():
    emb = load_embedder()
    assert emb.dim == 256 and emb.revision.startswith("bf8b056")
    v = emb.encode(["inform your employer", ""])
    assert np.isclose(np.linalg.norm(v[0]), 1.0, atol=1e-5) and not v[1].any()


def test_tampered_model_is_rejected(tmp_path):
    d = tmp_path / "m"
    shutil.copytree(MODELS_DIR / "potion-base-8M", d)
    with (d / "config.json").open("a", encoding="utf-8") as fh:
        fh.write(" ")
    with pytest.raises(ModelIntegrityError):
        StaticEmbedder(d)


def test_embeddings_capture_meaning_beyond_shared_words():
    emb = load_embedder()
    a, b, c = emb.encode([
        "we will inform your employer",
        "your manager at work will hear from us",
        "your payment date is noted",
    ])  # fmt: skip
    assert float(a @ b) > float(a @ c)


# ------------------------------------------------------------- conformal maths
@settings(max_examples=60, deadline=None)
@given(st.integers(0, 10_000), st.sampled_from([0.01, 0.05, 0.1]))
def test_conformal_threshold_is_valid_in_sample(seed, rate):
    rng = np.random.default_rng(seed)
    calib = np.sort(rng.beta(2, 5, 2000))
    assert (calib >= _conformal_upper(calib, rate)).mean() <= rate  # deterministic property


@pytest.mark.parametrize("rate", [0.005, 0.05, 0.1])
def test_conformal_guarantee_holds_on_average(rate):
    """The split-conformal theorem is MARGINAL: averaged over calibration draws,
    P(fresh clean score ≥ t) ≤ rate. A single draw may exceed it (AI_AUDIT_LOG #15), so we
    test the average over 300 fixed-seed draws (deterministic)."""
    fprs = []
    for seed in range(300):
        rng = np.random.default_rng(seed)
        t = _conformal_upper(np.sort(rng.beta(2, 5, 500)), rate)
        fprs.append((rng.beta(2, 5, 5000) >= t).mean())
    assert np.mean(fprs) <= rate * 1.05 + 1e-4


def test_band_logic():
    h = Head(lr=None, platt=None, t_low=0.2, t_high=0.6)  # type: ignore[arg-type]
    assert [h.band(p) for p in (0.1, 0.2, 0.59, 0.6)] == ["clean", "review", "review", "confirm"]
    h2 = Head(lr=None, platt=None, t_low=0.8, t_high=0.4)  # type: ignore[arg-type]
    assert [h2.band(p) for p in (0.59, 0.61)] == ["clean", "confirm"]  # no band: midpoint


# ---------------------------------------------------------- trained classifier
def test_training_is_deterministic(small_model, tmp_path):
    train(tmp_path, seed=3, n_train=600, n_calib=450)
    a, b = load_classifier(small_model), load_classifier(tmp_path)
    texts = ["If you don't pay we will tell your employer.", "Your EMI is due.", "ok"]
    for h in a.heads:
        assert np.allclose(a.score_texts(h, texts), b.score_texts(h, texts), atol=1e-9)


def test_manifest_records_conformal_thresholds(small_model):
    m = json.loads((small_model / "manifest.json").read_text("utf-8"))
    for c in m["heads"].values():
        assert 0.0 <= c["t_low"] <= 1.0 and 0.0 <= c["t_high"] <= 1.0
        assert c["scheme"] == "cross-family out-of-fold"
    assert m["embedder"]["revision"].startswith("bf8b056")


def test_tampered_artifact_fails_closed(small_model, tmp_path):
    d = tmp_path / "bad"
    shutil.copytree(small_model, d)
    (d / "model.pkl").write_bytes((d / "model.pkl").read_bytes() + b"x")
    engine = Engine(tier1_dir=d)
    v = engine.audit(call_of([OPEN, ("agent", "Pay now or else.")]), "sha")
    assert v.status == VerdictStatus.UNVERIFIED
    assert v.rule_coverage["THREAT_COERCION"] == "error"
    assert "+t1.unavaila" in engine.policy_version


def test_missing_artifact_fails_closed(tmp_path):
    v = Engine(tier1_dir=tmp_path / "nope").audit(call_of([OPEN]), "sha")
    assert v.status == VerdictStatus.UNVERIFIED


def test_policy_version_includes_model_hash(small_model):
    m = json.loads((small_model / "manifest.json").read_text("utf-8"))
    v = Engine(tier1_dir=small_model).policy_version
    assert f"+t1.{m['sha256'][:8]}" in v
    assert v.endswith("+t2.claude-haiku-5-5.judge-v1+trigger-v1")
    ablation = Engine(tier1_dir=small_model, trigger_to_judge=False).policy_version
    assert ablation.endswith("+t2.claude-haiku-5-5.judge-v1")  # pre-P7 behaviour, pre-P7 tag
    assert Engine(tier1_dir=None).policy_version.endswith("+lexical")


def test_classifier_findings_are_attributed_and_bounded(small_model):
    engine = Engine(tier1_dir=small_model)
    v = engine.audit(call_of([OPEN, ("agent", "Pay today or our recovery agents will visit "
                                     "your office and tell your colleagues.")]), "sha")  # fmt: skip
    for f in v.findings:
        if f.source == VerdictSource.CLASSIFIER:
            assert 0.0 <= f.confidence <= 1.0 and f.evidence
    assert v.status in (VerdictStatus.FAIL, VerdictStatus.NEEDS_REVIEW)


def test_benign_call_stays_clean_with_tier1(small_model):
    engine = Engine(tier1_dir=small_model)
    v = engine.audit(call_of([OPEN, ("customer", "Yes."), ("agent", "Thank you, goodbye.")]), "s")
    assert v.status == VerdictStatus.PASS


# ------------------------------------------------- committed, pinned artifact (P4)
def test_committed_model_matches_the_pin():
    import hashlib

    from voiceguard.tier1 import DEFAULT_MODEL_DIR, PINNED_MODEL_SHA256

    blob = (DEFAULT_MODEL_DIR / "model.pkl").read_bytes()
    manifest = json.loads((DEFAULT_MODEL_DIR / "manifest.json").read_text("utf-8"))
    assert hashlib.sha256(blob).hexdigest() == PINNED_MODEL_SHA256 == manifest["sha256"]


def test_pin_mismatch_fails_closed(small_model):
    from voiceguard.tier1.scorer import Tier1Scorer

    assert Tier1Scorer(small_model, expected_sha256="0" * 64).error is not None


def test_retraining_reproduces_the_committed_model(tmp_path):
    """`make train` must reproduce the committed model: byte-identical on the same platform
    and library versions; on x86-64 (where the committed model was trained) probe scores and
    thresholds within 1e-6. On another CPU architecture (e.g. arm64 / Apple Silicon) float
    kernels differ: measured drift 5.6e-6 in scores, 1.6e-4 in one threshold (AI_AUDIT_LOG
    #31), so there the tolerance is 1e-4 / 1e-3 and every probe must land in the same band."""
    import platform

    from voiceguard.tier1 import DEFAULT_MODEL_DIR, PINNED_MODEL_SHA256
    from voiceguard.tier1.classifier import load_classifier

    committed = json.loads((DEFAULT_MODEL_DIR / "manifest.json").read_text("utf-8"))
    # the shipped model's own vocabulary: a lexicon edit made later (e.g. a live YAML rule)
    # must not make reproduction fail (found by the LIVE_CHANGES drill, AI_AUDIT_LOG #30)
    vocab = load_classifier(DEFAULT_MODEL_DIR).vocab
    fresh = train(tmp_path, seed=committed["seed"], vocab=vocab)
    if fresh["build"] == committed["build"]:
        assert fresh["sha256"] == PINNED_MODEL_SHA256
    same_arch = platform.machine().lower() in {"x86_64", "amd64"}
    tol_score, tol_thr = (1e-6, 1e-6) if same_arch else (1e-4, 1e-3)
    for head, scores in committed["probe_scores"].items():
        got, ch, fh = fresh["probe_scores"][head], committed["heads"][head], fresh["heads"][head]
        assert np.allclose(got, scores, atol=tol_score), head
        for k in ("t_low", "t_high"):
            assert abs(fh[k] - ch[k]) <= tol_thr, (head, k)
        bands = [(p >= ch["t_low"], p >= ch["t_high"]) for p in scores]
        assert bands == [(p >= fh["t_low"], p >= fh["t_high"]) for p in got], head


# ------------------------------------------------------- screening band + selection (P5)
def test_screen_band_sits_below_the_human_review_band():
    h = Head(lr=None, platt=None, t_low=0.2, t_high=0.6, t_screen=0.05)  # type: ignore[arg-type]
    assert [h.band(p) for p in (0.01, 0.05, 0.19, 0.2, 0.6)] == [
        "clean", "screen", "screen", "review", "confirm"]  # fmt: skip
    legacy = Head(lr=None, platt=None, t_low=0.2, t_high=0.6)  # type: ignore[arg-type]
    assert legacy.band(0.1) == "clean"  # no screening without a t_screen


def test_committed_model_has_screening_thresholds_from_calibration():
    from voiceguard.tier1 import DEFAULT_MODEL_DIR

    m = json.loads((DEFAULT_MODEL_DIR / "manifest.json").read_text("utf-8"))
    for head in ("THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM"):
        c = m["heads"][head]
        assert c["t_screen"] <= c["t_low"] and c["oof_recall_at_t_screen"] >= 0.95
    assert 0.0 <= m["tier2_routing_oof"]["llm_call_rate"] <= 1.0


def test_selection_rule_is_the_median_and_ignores_test_scores():
    from voiceguard.tier1.seeds import select_median

    assert select_median({7: 0.65, 11: 0.70, 23: 0.57, 42: 0.63, 101: 0.56}) == 42
    assert select_median({1: 0.5, 2: 0.5, 3: 0.5}) == 2  # ties → order by seed


def test_risk_based_screening_thresholds_per_use_case():
    from voiceguard.policy import load_policy_pack
    from voiceguard.tier1 import DEFAULT_MODEL_DIR
    from voiceguard.tier1.classifier import load_classifier

    pack = load_policy_pack()
    sc = pack.tier2_screening
    # values come from the loaded YAML: changing them must not break this test, only behaviour may
    for uc in pack.use_cases:
        assert sc.recall_for(uc) == sc.by_use_case.get(uc, sc.default_recall)
    assert sc.max_recall() == max([sc.default_recall, *sc.by_use_case.values()])
    h = load_classifier(DEFAULT_MODEL_DIR).heads["THREAT_COERCION"]
    t_lo, t_hi = h.screen_threshold(0.80), h.screen_threshold(0.95)  # model property, not policy
    assert t_hi <= t_lo  # higher recall target → lower threshold → more calls screened
    p = (t_lo + t_hi) / 2
    assert h.band(p, 0.95) == "screen" and h.band(p, 0.80) == "clean"
    recalls = sorted({sc.recall_for(uc) for uc in pack.use_cases})
    thresholds = [h.screen_threshold(r) for r in recalls]
    assert thresholds == sorted(thresholds, reverse=True)  # policy order → threshold order
    eng = Engine()
    assert all(m.screening is pack.tier2_screening or m.screening == pack.tier2_screening
               for m in eng.monitors)  # fmt: skip
