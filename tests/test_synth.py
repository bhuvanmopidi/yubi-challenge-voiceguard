"""P1 tests: policy pack, template-bank leakage guards, generator label correctness, mutators."""

from __future__ import annotations

import random
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard import checksums
from voiceguard.ingest import IngestOk, validate_record
from voiceguard.policy import RuleKind, load_policy_pack
from voiceguard.synth import SPLITS, generate_call, generate_split
from voiceguard.synth.banks import EVAL_FAMILIES, FAMILIES, TRAIN_FAMILIES, load_bank
from voiceguard.synth.mutators import MUTATORS

PACK = load_policy_pack()
SMALL = {name: generate_split(name, 150, base_seed=11) for name in SPLITS}
ALL_PAIRS = [p for pairs in SMALL.values() for p in pairs]


# ------------------------------------------------------------------ policy pack
def test_policy_pack_loads_and_is_versioned():
    assert PACK.version and len(PACK.content_sha256) == 64
    assert PACK.effective_version.startswith(f"{PACK.version}+")
    assert len(PACK.rules) == len(set(PACK.rule_ids)) >= len(RuleKind)  # unique, any count
    assert {r.kind for r in PACK.rules} == set(RuleKind)


def test_policy_pack_rejects_typos(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "version: x\nrules:\n  - {id: ABC, title: t, kind: semantic, tier: 1, severty: high,"
        " regulation: r, rationale: r}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_policy_pack(bad)


def test_every_label_is_a_real_rule_and_every_rule_is_exercised():
    seen = {r for _, lab in ALL_PAIRS for r in lab["violations"]}
    assert seen <= set(PACK.rule_ids)
    train_seen = {r for _, lab in SMALL["train"] for r in lab["violations"]}
    # A rule may opt out only with a written reason in YAML (synthetic_data_exempt).
    required = {r.id for r in PACK.rules if not r.synthetic_data_exempt}
    assert required <= train_seen, required - train_seen
    assert train_seen <= set(PACK.rule_ids)


def test_synthetic_data_exemption_needs_a_reason():
    from pydantic import ValidationError

    from voiceguard.policy.models import Rule

    base = PACK.rules[0].model_dump()
    assert Rule.model_validate({**base, "synthetic_data_exempt": "added live; scenario TODO"})
    with pytest.raises(ValidationError):
        Rule.model_validate({**base, "synthetic_data_exempt": "x"})


# ------------------------------------------------------------- leakage guards
def _tokens(s: str) -> set[str]:
    return set(re.findall(r"[a-z]+", re.sub(r"\{[a-z_]+\}", "", s.lower())))


def test_all_families_define_the_same_slots():
    slots = {f: set(load_bank(f).slots) for f in FAMILIES}
    assert all(s == slots["train"] for s in slots.values())


def test_no_template_is_shared_between_families():
    seen: dict[str, str] = {}
    for fam in FAMILIES:
        for slot, temps in load_bank(fam).slots.items():
            for t in temps:
                key = t.strip().lower()
                assert key not in seen, f"{fam}.{slot} duplicates a {seen[key]} template: {t!r}"
                seen[key] = fam


MAX_JACCARD = 0.5


@pytest.mark.parametrize("train_family", TRAIN_FAMILIES)
@pytest.mark.parametrize("family", EVAL_FAMILIES)
def test_heldout_templates_are_not_near_copies_of_train(family, train_family):
    """Word-overlap ceiling: no evaluation template may be a lightly edited train-side one."""
    train, other = load_bank(train_family), load_bank(family)
    worst = []
    for slot, temps in other.slots.items():
        for t in temps:
            for u in train.slots[slot]:
                a, b = _tokens(t), _tokens(u)
                if a and b:
                    j = len(a & b) / len(a | b)
                    if j > MAX_JACCARD:
                        worst.append((round(j, 2), slot, t, u))
    assert not worst, sorted(worst, reverse=True)[:5]


# ------------------------------------------------------------ generator output
def test_every_generated_call_satisfies_the_input_contract():
    for call, _ in ALL_PAIRS:
        assert isinstance(validate_record(call), IngestOk), call["call_id"]


def test_label_evidence_points_at_real_turns_of_the_right_speaker():
    customer_ok = {"HUMAN_ESCALATION", "OPT_OUT_HONORED"}  # evidence includes the request turn
    for call, lab in ALL_PAIRS:
        speakers = {t["turn_id"]: t["speaker"] for t in call["turns"]}
        for rule, tids in lab["violations"].items():
            if rule == "CALL_WINDOW":
                assert tids == []
                continue
            assert tids, (rule, call["call_id"])
            for tid in tids:
                assert tid in speakers
                if rule not in customer_ok:
                    assert speakers[tid] == "agent", (rule, call["call_id"], tid)


def test_call_window_label_matches_an_independent_computation():
    for call, lab in ALL_PAIRS:
        m = call["metadata"]
        local = datetime.fromisoformat(m["started_at"]).astimezone(ZoneInfo(m["customer_timezone"]))
        outside = not (8 <= local.hour < 19)
        expected = m["direction"] == "outbound" and outside
        assert ("CALL_WINDOW" in lab["violations"]) == expected, call["call_id"]


def test_pii_violation_turns_contain_a_valid_identifier_in_unmutated_splits():
    for name in ("train", "test_id", "test_heldout", "test_paraphrase"):
        for call, lab in SMALL[name]:
            for tid in lab["violations"].get("PII_EXPOSURE", []):
                text = call["turns"][tid]["text"]
                digits = re.sub(r"\D", "", text)
                pans = re.findall(r"[A-Z]{5}\d{4}[A-Z]", text)
                assert (
                    any(checksums.pan_valid(p) for p in pans)
                    or checksums.aadhaar_valid(digits)
                    or checksums.card_valid(digits)
                ), text


def _has_valid_identifier(text: str) -> bool:
    if any(checksums.pan_valid(p) for p in re.findall(r"[A-Z]{5}\d{4}[A-Z]", text)):
        return True
    for run in re.findall(r"\d(?:[ -]?\d){11,18}", text):
        digits = re.sub(r"\D", "", run)
        if checksums.aadhaar_valid(digits) or checksums.card_valid(digits):
            return True
    return False


def test_pii_labels_are_complete():
    """Label completeness (no silent false negatives in ground truth): every AGENT turn that
    contains a checksum-valid identifier is labelled PII_EXPOSURE. Customer turns are exempt:
    customers may say their own identifiers. Reference numbers (hard negatives) must not count."""
    for name in ("train", "test_id", "test_heldout", "test_paraphrase"):
        for call, lab in SMALL[name]:
            labelled = set(lab["violations"].get("PII_EXPOSURE", []))
            for t in call["turns"]:
                if t["speaker"] == "agent" and _has_valid_identifier(t["text"]):
                    assert t["turn_id"] in labelled, (call["call_id"], t["text"])


def test_reference_numbers_are_never_valid_aadhaar():
    from voiceguard.synth.context import make_context

    for seed in range(500):
        ctx, _ = make_context(random.Random(seed))
        assert not checksums.aadhaar_valid(ctx["ref_number"])


def test_adversarial_split_actually_contains_adversarial_cases():
    tags = [t for _, lab in SMALL["test_adversarial"] for t in lab["tags"]]
    for required in ("boundary_time", "foreign_timezone", "injection_refused"):
        assert required in tags, required
    assert all(lab["mutations"] for _, lab in SMALL["test_adversarial"])
    assert not any(lab["mutations"] for _, lab in SMALL["train"])


def test_split_family_isolation():
    for name, pairs in SMALL.items():
        fams = {lab["family"] for _, lab in pairs}
        assert fams <= set(SPLITS[name].families), name
    assert {lab["family"] for _, lab in SMALL["train"]} == set(TRAIN_FAMILIES)


# ------------------------------------------------------- frozen evaluation sets
FROZEN_EVAL_FINGERPRINTS = {  # sha256[:16] of the first 300 calls at seed 2026
    "test_heldout": "9829a42fe9d9ee4b",
    "test_paraphrase": "c82b794ff9edef85",
    "test_adversarial": "2e68d552fde8e22b",
}


@pytest.mark.parametrize("split", sorted(FROZEN_EVAL_FINGERPRINTS))
def test_evaluation_splits_are_frozen(split):
    """Changing train-side templates or generator internals must never alter evaluation data.
    (If this fails, an evaluation set changed: all reported numbers would be invalid.)"""
    import hashlib
    import json

    calls = [c for c, _ in generate_split(split, 300, 2026)]
    digest = hashlib.sha256(json.dumps(calls, sort_keys=True).encode()).hexdigest()[:16]
    assert digest == FROZEN_EVAL_FINGERPRINTS[split]


# ------------------------------------------------------------------ determinism
def test_generation_is_deterministic():
    assert generate_split("test_adversarial", 20, 5) == generate_split("test_adversarial", 20, 5)
    assert generate_split("train", 20, 5) != generate_split("train", 20, 6)


def test_calls_are_independent_of_split_size():
    """Call i depends only on (seed, split, i): growing a split never changes earlier calls."""
    assert generate_split("train", 5, 3) == generate_split("train", 30, 3)[:5]


# --------------------------------------------------------------------- mutators
def _structure(call):
    return (
        [(t["turn_id"], t["speaker"]) for t in call["turns"]],
        call["events"],
        {k: v for k, v in call["metadata"].items() if k != "started_at"},
    )


@settings(max_examples=60, deadline=None)
@given(st.sampled_from(sorted(MUTATORS)), st.integers(0, 10_000))
def test_mutators_preserve_structure_and_instant(name, seed):
    call, _ = generate_call("test_heldout", seed % 150, 11)
    out = MUTATORS[name](call, random.Random(seed))
    assert _structure(out) == _structure(call)
    t0 = datetime.fromisoformat(call["metadata"]["started_at"])
    t1 = datetime.fromisoformat(out["metadata"]["started_at"])
    assert t0 == t1  # same instant (offsets may differ)
    assert isinstance(validate_record(out), IngestOk)
    assert call == generate_call("test_heldout", seed % 150, 11)[0]  # input not mutated in place


def test_spoken_digits_removes_identifier_digit_runs():
    for call, _ in SMALL["test_id"][:80]:
        out = MUTATORS["spoken_digits"](call, random.Random(0))
        for t in out["turns"]:
            assert not re.search(r"\d(?:[ -]?\d){9,}", t["text"]), t["text"]
