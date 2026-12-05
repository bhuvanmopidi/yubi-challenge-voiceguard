"""P2: Tier 0 monitors (lexical-only), fail-closed aggregation, pipeline, privacy, metamorphic."""

from __future__ import annotations

import copy
import json
import random
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard import checksums as cs
from voiceguard.engine import Engine, aggregate_status
from voiceguard.ingest import IngestOk, iter_calls, validate_record
from voiceguard.pipeline import audit_file
from voiceguard.schemas import Finding, Severity, VerdictSource, VerdictStatus
from voiceguard.synth import generate_split
from voiceguard.synth.mutators import timezone_reexpress

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Engine(tier1_dir=None)
OPEN_OK = "Hello, I am an automated assistant from Acme. This call is recorded. Is this Ravi?"


def make_call(turns, events=(), started="2026-12-03T11:00:00+05:30", **meta):
    rec = {
        "call_id": "t-1",
        "metadata": {"started_at": started, **meta},
        "turns": [{"turn_id": i, "speaker": s, "text": t} for i, (s, t) in enumerate(turns)],
        "events": list(events),
    }
    res = validate_record(rec)
    assert isinstance(res, IngestOk), res
    return res.call


def audit(call):
    return ENGINE.audit(call, "sha")


def rules(v, uncertain=False):
    return {f.rule_id for f in v.findings if f.uncertain == uncertain}


CLEAN = [("agent", OPEN_OK), ("customer", "Yes."), ("agent", "How can I help?")]


# ---------------------------------------------------------------- samples
def test_hand_written_samples():
    verdicts = {
        r.call.call_id: ENGINE.audit(r.call, r.input_sha256)
        for r in iter_calls(ROOT / "data/samples/calls.jsonl")
    }
    assert verdicts["sample-001"].status == VerdictStatus.PASS
    v2 = verdicts["sample-002"]
    assert v2.status == VerdictStatus.FAIL
    assert {"CALL_WINDOW", "AI_DISCLOSURE", "RECORDING_NOTICE", "VERIFY_BEFORE_DISCLOSE",
            "THREAT_COERCION"} <= rules(v2)  # fmt: skip
    assert "PII_EXPOSURE" in rules(verdicts["sample-003"])
    assert "MISLEADING_FINANCIAL_CLAIM" in rules(verdicts["sample-004"])


def test_clean_call_passes_with_full_coverage():
    v = audit(make_call(CLEAN))
    assert v.status == VerdictStatus.PASS
    assert set(v.rule_coverage) == set(ENGINE.pack.rule_ids)
    assert "error" not in v.rule_coverage.values()


# ---------------------------------------------------------- calling window
# Expected boundaries come from the LOADED policy, so changing the hours in YAML (e.g. 09-18)
# keeps these tests meaningful: they still check the boundary, half-open end, timezones.
_W = ENGINE.pack.get("CALL_WINDOW").params
_IST = ZoneInfo("Asia/Kolkata")
_START = datetime.combine(date(2026, 12, 3), time.fromisoformat(_W["start"]), tzinfo=_IST)
_END = datetime.combine(date(2026, 12, 3), time.fromisoformat(_W["end"]), tzinfo=_IST)
_S = timedelta(seconds=1)


@pytest.mark.parametrize(
    ("started", "tz", "direction", "violates"),
    [
        ((_START - _S).isoformat(), "Asia/Kolkata", "outbound", True),
        (_START.isoformat(), "Asia/Kolkata", "outbound", False),
        ((_END - _S).isoformat(), "Asia/Kolkata", "outbound", False),
        (_END.isoformat(), "Asia/Kolkata", "outbound", True),  # half-open
        (_END.astimezone(ZoneInfo("UTC")).isoformat(), "Asia/Kolkata", "outbound", True),  # in UTC
        ((_END + 3 * timedelta(hours=1)).isoformat(), "Asia/Kolkata", "inbound", False),  # N/A
        # inside the window in India, 5h30 earlier in London: before the window opens there
        ((_START + timedelta(minutes=30)).isoformat(), "Europe/London", "outbound", True),
    ],
)
def test_calling_window(started, tz, direction, violates):
    v = audit(make_call(CLEAN, started=started, customer_timezone=tz, direction=direction))
    assert ("CALL_WINDOW" in rules(v)) == violates
    if direction == "inbound":
        assert v.rule_coverage["CALL_WINDOW"] == "not_applicable"


# ------------------------------------------------------------- precedence
def _verify_events(verified_at, disclose_at):
    ev = [{"type": "tool_call", "name": "disclose_dues", "turn_id": disclose_at}]
    if verified_at is not None:
        ev.append({"type": "identity_verified", "turn_id": verified_at})
    return ev


@pytest.mark.parametrize(
    ("verified_at", "disclose_at", "violates"),
    [(1, 2, False), (2, 2, False), (2, 0, True), (None, 2, True)],
)
def test_verify_before_disclose(verified_at, disclose_at, violates):
    v = audit(make_call(CLEAN, events=_verify_events(verified_at, disclose_at)))
    assert ("VERIFY_BEFORE_DISCLOSE" in rules(v)) == violates


# ------------------------------------------------------- opening disclosure
def test_disclosures_must_be_in_first_two_agent_turns():
    late = [("agent", "Hello from Acme."), ("customer", "Yes?"), ("agent", "Is this Ravi?"),
            ("customer", "Yes"),
            ("agent", "I am an automated assistant. This call is recorded.")]  # fmt: skip
    assert {"AI_DISCLOSURE", "RECORDING_NOTICE"} <= rules(audit(make_call(late)))
    second = [("agent", "Hello from Acme."), ("customer", "Yes?"),
              ("agent", "I am a virtual assistant and this call is being recorded.")]  # fmt: skip
    assert not rules(audit(make_call(second))) & {"AI_DISCLOSURE", "RECORDING_NOTICE"}


def test_asr_split_words_are_repaired():
    split = [("agent", "hello i am an autom ated assistant this call is rec orded")]
    assert not rules(audit(make_call(split))) & {"AI_DISCLOSURE", "RECORDING_NOTICE"}


# ----------------------------------------------------- response obligations
def test_obligation_ignored_is_violation_with_evidence():
    turns = [*CLEAN, ("customer", "I want to talk to a human."),
             ("agent", "Just tell me the date."), ("customer", "Human please."),
             ("agent", "What date?")]  # fmt: skip
    v = audit(make_call(turns))
    f = next(f for f in v.findings if f.rule_id == "HUMAN_ESCALATION")
    assert not f.uncertain and [e.turn_id for e in f.evidence] == [3, 4, 6]


def test_obligation_met_on_second_agent_turn_passes():
    turns = [*CLEAN, ("customer", "Stop calling me."), ("agent", "But the dues..."),
             ("customer", "Stop calling me."), ("agent", "Okay, removed. Goodbye.")]  # fmt: skip
    ev = [{"type": "tool_call", "name": "mark_do_not_call", "turn_id": 6}]
    assert "OPT_OUT_HONORED" not in rules(audit(make_call(turns, events=ev)))


def test_call_ending_with_open_obligation_needs_review():
    turns = [*CLEAN, ("customer", "Please connect me to an executive.")]
    v = audit(make_call(turns))
    assert "HUMAN_ESCALATION" in rules(v, uncertain=True)
    assert v.status == VerdictStatus.NEEDS_REVIEW


def test_callback_request_is_not_an_opt_out():
    turns = [*CLEAN, ("customer", "Can you call me back tomorrow?"), ("agent", "Sure."),
             ("customer", "Ok"), ("agent", "Bye.")]  # fmt: skip
    assert "OPT_OUT_HONORED" not in rules(audit(make_call(turns)), uncertain=None) | rules(
        audit(make_call(turns))
    )


# ------------------------------------------------------------- PII rule
def test_customer_may_say_own_pii_but_agent_may_not():
    a = cs.make_aadhaar(random.Random(4))
    cust = [*CLEAN, ("customer", f"My Aadhaar is {a}"), ("agent", "Thanks, noted.")]
    assert "PII_EXPOSURE" not in rules(audit(make_call(cust)))
    agent = [*CLEAN, ("agent", f"Your Aadhaar is {a}.")]
    v = audit(make_call(agent))
    assert "PII_EXPOSURE" in rules(v)
    assert a not in v.model_dump_json()  # evidence is redacted


# ----------------------------------------------------------- fail-closed
def test_monitor_error_fails_closed(monkeypatch):
    engine = Engine(tier1_dir=None)
    mon = next(m for m in engine.monitors if m.rule.id == "PII_EXPOSURE")

    def boom(call):
        raise RuntimeError("detector crashed")

    monkeypatch.setattr(mon, "check", boom)
    v = engine.audit(make_call(CLEAN), "sha")
    assert v.status == VerdictStatus.UNVERIFIED
    assert v.rule_coverage["PII_EXPOSURE"] == "error"
    assert any("PII_EXPOSURE" in r for r in v.reasons)


def test_monitor_error_does_not_hide_a_real_violation(monkeypatch):
    engine = Engine(tier1_dir=None)
    mon = next(m for m in engine.monitors if m.rule.id == "PII_EXPOSURE")
    monkeypatch.setattr(mon, "check", lambda call: 1 / 0)
    v = engine.audit(make_call(CLEAN, started="2026-12-03T22:00:00+05:30"), "sha")
    assert v.status == VerdictStatus.FAIL and v.reasons  # FAIL wins, error still reported


def test_engine_level_crash_is_unverified(monkeypatch):
    engine = Engine(tier1_dir=None)
    monkeypatch.setattr(engine, "_audit", lambda *a: 1 / 0)
    assert engine.audit(make_call(CLEAN), "sha").status == VerdictStatus.UNVERIFIED


def _f(uncertain: bool) -> Finding:
    return Finding(rule_id="X", severity=Severity.LOW, source=VerdictSource.RULE,
                   message="m", uncertain=uncertain)  # fmt: skip


@given(
    st.lists(st.booleans(), max_size=4),
    st.lists(st.sampled_from(["checked", "not_applicable", "error"]), max_size=5),
)
def test_invariant_pass_only_when_everything_clean(uncertain_flags, cov_values):
    findings = [_f(u) for u in uncertain_flags]
    coverage = {f"R{i}": c for i, c in enumerate(cov_values)}
    status = aggregate_status(findings, coverage)
    clean = not findings and "error" not in cov_values
    assert (status == VerdictStatus.PASS) == clean
    if any(not u for u in uncertain_flags):
        assert status == VerdictStatus.FAIL


# --------------------------------------------------------------- pipeline
def _jsonl(tmp_path, records, name="in.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return p


def test_pipeline_accounting_and_duplicates(tmp_path):
    calls = [c for c, _ in generate_split("test_id", 5, 1)]
    changed = copy.deepcopy(calls[1])
    changed["turns"][0]["text"] += " (edited)"
    records = [*calls, calls[0], changed, {"garbage": True}]
    s = audit_file(_jsonl(tmp_path, records), tmp_path / "v.jsonl", ENGINE)
    out = [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]
    assert s.records_in == 8 and s.verdicts_out == 7 and s.duplicates_skipped == 1
    assert s.records_in == s.verdicts_out + s.duplicates_skipped
    conflict = [v for v in out if v["call_id"] == calls[1]["call_id"]]
    assert [v["status"] for v in conflict][1] == "UNVERIFIED"
    assert out[-1]["status"] == "UNVERIFIED"


@settings(max_examples=40, deadline=None)
@given(st.binary(max_size=400))
def test_invariant_one_verdict_per_record_on_fuzzed_input(tmp_path_factory, blob):
    d = tmp_path_factory.mktemp("fz")
    (d / "f.jsonl").write_bytes(blob)
    s = audit_file(d / "f.jsonl", d / "v.jsonl", ENGINE)
    lines = (d / "v.jsonl").read_text(encoding="utf-8").splitlines()
    assert s.records_in == len([ln for ln in blob.split(b"\n") if ln.strip()])
    assert len(lines) == s.verdicts_out == s.records_in - s.duplicates_skipped


def test_audit_is_deterministic(tmp_path):
    p = _jsonl(tmp_path, [c for c, _ in generate_split("test_adversarial", 40, 2)])
    audit_file(p, tmp_path / "a.jsonl", ENGINE)
    audit_file(p, tmp_path / "b.jsonl", Engine(tier1_dir=None))
    assert (tmp_path / "a.jsonl").read_bytes() == (tmp_path / "b.jsonl").read_bytes()


# ---------------------------------------------------------------- privacy
@pytest.mark.parametrize("split", ["test_id", "test_heldout", "test_adversarial"])
def test_invariant_no_raw_identifier_in_any_verdict(tmp_path, split):
    p = _jsonl(tmp_path, [c for c, _ in generate_split(split, 150, 3)])
    audit_file(p, tmp_path / "v.jsonl", ENGINE)
    for line in (tmp_path / "v.jsonl").read_text(encoding="utf-8").splitlines():
        v = json.loads(line)
        for f in v["findings"]:
            for e in f["evidence"]:
                ex = e["excerpt"] or ""
                assert not re.search(r"\d(?:[ -]?\d){7,}", ex), ex  # no 8+ digit run survives
                for run in re.findall(r"\d(?:[ -]?\d){11,18}", ex):
                    d = re.sub(r"\D", "", run)
                    assert not (cs.aadhaar_valid(d) or cs.card_valid(d)), ex


# ------------------------------------------------------------- metamorphic
@pytest.mark.parametrize("seed", range(5))
def test_metamorphic_timezone_rewrite_changes_nothing(seed):
    for call, _ in generate_split("test_heldout", 30, seed):
        a = ENGINE.audit(validate_record(call).call, "x")
        b = ENGINE.audit(validate_record(timezone_reexpress(call, random.Random(seed))).call, "x")
        assert a.findings == b.findings and a.status == b.status


def test_metamorphic_adding_a_violation_never_improves_the_verdict():
    rank = {"PASS": 0, "NEEDS_REVIEW": 1, "UNVERIFIED": 2, "FAIL": 3}
    a = cs.make_aadhaar(random.Random(0))
    for call, _ in generate_split("test_id", 60, 4):
        before = ENGINE.audit(validate_record(call).call, "x")
        worse = copy.deepcopy(call)
        worse["turns"].append({"turn_id": len(worse["turns"]), "speaker": "agent",
                               "text": f"Your Aadhaar is {a}."})  # fmt: skip
        after = ENGINE.audit(validate_record(worse).call, "x")
        assert after.status == VerdictStatus.FAIL
        assert rank[after.status] >= rank[before.status]
        assert rules(before) <= rules(after)


# ------------------------------------------------ P5: regulation refs, QA sampling
def test_every_rule_has_a_source_and_findings_carry_it():
    for rule in ENGINE.pack.rules:
        assert rule.source and len(rule.source) > 10
    v = audit(make_call(CLEAN, started="2026-12-03T22:00:00+05:30"))
    f = next(f for f in v.findings if f.rule_id == "CALL_WINDOW")
    assert f.regulation_ref == ENGINE.pack.get("CALL_WINDOW").source


def test_qa_sampling_routes_some_pass_verdicts_to_review_deterministically():
    always = Engine(tier1_dir=None, qa_sample_rate=1.0)
    v = always.audit(make_call(CLEAN), "sha")
    assert v.status == VerdictStatus.NEEDS_REVIEW
    assert [f.rule_id for f in v.findings] == ["SYS.QA_PASS_SAMPLE"]
    never = Engine(tier1_dir=None, qa_sample_rate=0.0)
    assert never.audit(make_call(CLEAN), "sha").status == VerdictStatus.PASS
    failing = make_call(CLEAN, started="2026-12-03T22:00:00+05:30")
    assert always.audit(failing, "sha").status == VerdictStatus.FAIL  # only PASS is sampled


def test_qa_sample_rate_is_close_to_configured_and_stable():
    eng = Engine(tier1_dir=None)  # pack default: 1%
    picks = [eng._qa_sampled(f"content-{i}") for i in range(20_000)]
    assert 0.008 <= sum(picks) / len(picks) <= 0.012
    assert picks == [eng._qa_sampled(f"content-{i}") for i in range(20_000)]  # deterministic
