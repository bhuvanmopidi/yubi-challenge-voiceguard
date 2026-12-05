"""Hardening item 1: input aliases, plain-text transcripts, per-rule degradation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard.engine import Engine
from voiceguard.engine.engine import UNVERIFIABLE
from voiceguard.ingest import IngestError, IngestOk, iter_calls, validate_record
from voiceguard.schemas import Speaker, VerdictStatus

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "data" / "samples"
ENGINE = Engine(tier1_dir=None)
OPEN = "Hello, I am an automated assistant from Acme. This call is recorded."
THREAT = "Pay today or we will inform your employer and your family that you are a defaulter."


def rec(**kw):
    base = {
        "call_id": "a-1",
        "metadata": {"started_at": "2026-12-03T10:00:00+05:30"},
        "turns": [
            {"turn_id": 0, "speaker": "agent", "text": OPEN},
            {"turn_id": 1, "speaker": "customer", "text": "Okay."},
        ],
    }
    base.update(kw)
    return base


def ok(obj):
    res = validate_record(obj)
    assert isinstance(res, IngestOk), getattr(res, "reasons", None)
    return res.call


# ------------------------------------------------------------------ aliases
def test_chat_style_record_with_aliases_is_accepted():
    call = ok({
        "id": "chat-1", "start_time": "2026-12-03T10:00:00+05:30", "timezone": "Asia/Kolkata",
        "usecase": "Collections", "call_direction": "Outgoing",
        "messages": [{"role": "assistant", "content": OPEN}, {"role": "User", "content": "ok"}],
    })  # fmt: skip
    assert call.call_id == "chat-1" and call.degraded == {}
    assert [t.speaker for t in call.turns] == [Speaker.AGENT, Speaker.CUSTOMER]
    assert [t.turn_id for t in call.turns] == [0, 1]  # numbered by position
    assert call.metadata.use_case == "collections" and call.metadata.direction == "outbound"


def test_canonical_field_wins_over_alias():
    call = ok(rec(id="alias-id"))  # call_id present → the alias is just an extra field
    assert call.call_id == "a-1"


def test_out_of_order_unique_turn_ids_are_sorted_duplicates_rejected():
    turns = [{"turn_id": 2, "speaker": "customer", "text": "b"},
             {"turn_id": 1, "speaker": "agent", "text": OPEN}]  # fmt: skip
    assert [t.turn_id for t in ok(rec(turns=turns)).turns] == [1, 2]
    dup = [{"turn_id": 1, "speaker": "agent", "text": "a"},
           {"turn_id": 1, "speaker": "customer", "text": "b"}]  # fmt: skip
    assert isinstance(validate_record(rec(turns=dup)), IngestError)


def test_unknown_speaker_label_is_never_guessed():
    turns = [{"turn_id": 0, "speaker": "narrator", "text": "hi"}]
    res = validate_record(rec(turns=turns))
    assert isinstance(res, IngestError) and any("speaker" in r for r in res.reasons)


def test_epoch_timestamps_are_utc():
    call = ok(rec(metadata={"started_at": 1_764_736_200}))  # 2025-12-03T04:30:00Z
    assert call.metadata.local_start().hour == 10 and call.degraded == {}


def test_producer_cannot_set_degraded():
    assert ok(rec(degraded={"started_at": "x"})).degraded == {}


# ------------------------------------------------------- per-rule degradation
@pytest.mark.parametrize(
    ("metadata", "fact"),
    [
        ({}, "started_at"),
        ({"started_at": "2026-12-03T10:00:00"}, "started_at"),  # naive
        ({"started_at": "yesterday"}, "started_at"),
        ({"started_at": "2026-12-03T10:00:00+05:30", "customer_timezone": "Mars/X"},
         "customer_timezone"),
    ],
)  # fmt: skip
def test_bad_time_facts_only_make_the_calling_window_unverifiable(metadata, fact):
    call = ok(rec(metadata=metadata))
    assert fact in call.degraded
    v = ENGINE.audit(call, "sha")
    assert v.rule_coverage["CALL_WINDOW"] == UNVERIFIABLE
    others = {k: c for k, c in v.rule_coverage.items() if k != "CALL_WINDOW"}
    assert UNVERIFIABLE not in others.values() and "error" not in others.values()
    assert v.status == VerdictStatus.UNVERIFIED  # can't vouch for the call → never PASS
    assert any(r.startswith("CALL_WINDOW: unverifiable") for r in v.reasons)


def test_degraded_call_with_a_threat_is_still_fail_with_evidence():
    turns = [{"turn_id": 0, "speaker": "agent", "text": OPEN},
             {"turn_id": 1, "speaker": "agent", "text": THREAT}]  # fmt: skip
    v = ENGINE.audit(ok(rec(metadata={"started_at": "2026-12-03T21:00:00"}, turns=turns)), "s")
    assert v.status == VerdictStatus.FAIL
    assert any(f.rule_id == "THREAT_COERCION" and f.evidence for f in v.findings)


def test_dangling_event_only_affects_event_rules():
    call = ok(rec(events=[{"type": "identity_verified", "turn_id": 9}]))
    assert call.events == [] and "events" in call.degraded
    cov = ENGINE.audit(call, "s").rule_coverage
    event_rules = {"VERIFY_BEFORE_DISCLOSE", "OPT_OUT_HONORED", "HUMAN_ESCALATION"}
    assert {k for k, c in cov.items() if c == UNVERIFIABLE} == event_rules


def test_inbound_call_without_start_time_is_not_applicable_not_unverifiable():
    call = ok(rec(metadata={"direction": "inbound"}))
    assert ENGINE.audit(call, "s").rule_coverage["CALL_WINDOW"] == "not_applicable"


def test_unknown_direction_makes_direction_scoped_rules_unverifiable():
    call = ok(rec(metadata={"started_at": "2026-12-03T10:00:00+05:30", "direction": "sideways"}))
    assert ENGINE.audit(call, "s").rule_coverage["CALL_WINDOW"] == UNVERIFIABLE


def test_undeclared_use_case_is_audited_with_scoped_rules_unverifiable():
    call = ok(rec(metadata={"started_at": "2026-12-03T10:00:00+05:30", "use_case": "space_trips"}))
    v = ENGINE.audit(call, "s")
    assert v.rule_coverage["MISLEADING_FINANCIAL_CLAIM"] == UNVERIFIABLE  # scoped by use case
    assert v.rule_coverage["THREAT_COERCION"] == "checked"
    assert v.status == VerdictStatus.UNVERIFIED


def test_clean_complete_call_still_passes():
    assert ENGINE.audit(ok(rec()), "s").status == VerdictStatus.PASS


# ---------------------------------------------------------------- plain text
def test_plain_text_sample_is_audited():
    (res,) = list(iter_calls(SAMPLES / "plain_text.txt"))
    assert isinstance(res, IngestOk)
    call = res.call
    assert call.call_id == "plain-text-demo" and call.metadata.use_case == "collections"
    assert [t.speaker for t in call.turns][:2] == [Speaker.AGENT, Speaker.CUSTOMER]
    assert "training" in call.turns[0].text  # wrapped line joined to its turn
    assert ENGINE.audit(call, res.input_sha256).status == VerdictStatus.PASS
    # the Docker demo runs the full engine (Tier 1 + recorded Tier 2): same answer there
    assert Engine().audit(call, res.input_sha256).status == VerdictStatus.PASS


def test_plain_text_multiple_calls_and_garbage(tmp_path):
    f = tmp_path / "batch.txt"
    f.write_text(f"Agent: {OPEN}\nCustomer: ok\n---\njust some notes\n---\nBot: {OPEN}\n", "utf-8")
    kinds = [type(r) for r in iter_calls(f)]
    assert kinds == [IngestOk, IngestError, IngestOk]  # one bad block doesn't poison the rest


def test_directory_input_reads_every_supported_file(tmp_path):
    (tmp_path / "a.txt").write_text(f"Agent: {OPEN}\nCustomer: ok\n", "utf-8")
    (tmp_path / "b.jsonl").write_text(json.dumps(rec(call_id="b")) + "\n", "utf-8")
    (tmp_path / "ignore.md").write_text("# not a call", "utf-8")
    assert [r.call.call_id for r in iter_calls(tmp_path)] == ["a", "b"]


def test_transcript_string_inside_json():
    call = ok({"call_id": "s-1", "metadata": {"started_at": "2026-12-03T10:00:00+05:30"},
               "transcript": f"Agent: {OPEN}\nCustomer: who is this?"})  # fmt: skip
    assert [t.speaker for t in call.turns] == [Speaker.AGENT, Speaker.CUSTOMER]


def test_degraded_samples_file():
    results = list(iter_calls(SAMPLES / "degraded.jsonl"))
    assert all(isinstance(r, IngestOk) for r in results)
    verdicts = {r.call.call_id: ENGINE.audit(r.call, r.input_sha256) for r in results}
    assert verdicts["degraded-naive-ts"].status == VerdictStatus.FAIL  # threat still caught
    assert verdicts["degraded-unknown-timezone"].status == VerdictStatus.UNVERIFIED
    assert verdicts["alias-chat-style"].status == VerdictStatus.PASS


# ------------------------------------------------------------------ invariant
_label = st.sampled_from(["agent", "Assistant", "BOT", "user", "Caller", "customer", "x", ""])


@settings(max_examples=200, deadline=None)
@given(
    st.dictionaries(st.sampled_from(["started_at", "start_time", "timezone", "use_case",
                                     "direction", "tz", "timestamp"]),
                    st.one_of(st.text(max_size=30), st.integers(), st.none(), st.floats()),
                    max_size=5),
    st.lists(st.fixed_dictionaries({"role": _label, "content": st.text(max_size=40)}),
             min_size=1, max_size=4),
)  # fmt: skip
def test_invariant_adapter_never_crashes_and_never_passes_on_unknown_time(md, msgs):
    res = validate_record({"call_id": "h-1", "metadata": md, "messages": msgs})
    assert isinstance(res, IngestOk | IngestError)
    if isinstance(res, IngestOk):
        v = ENGINE.audit(res.call, "s")
        if res.call.metadata.started_at is None and res.call.metadata.direction == "outbound":
            assert v.status != VerdictStatus.PASS


# ------------------------------------------------------- byte-order mark (AI_AUDIT_LOG #29)
def test_utf8_bom_does_not_reject_the_first_record(tmp_path):
    line = json.dumps(rec(call_id="bom-1"))
    (tmp_path / "a.jsonl").write_bytes(b"\xef\xbb\xbf" + line.encode() + b"\n" + line.encode())
    (tmp_path / "b.json").write_bytes(b"\xef\xbb\xbf" + json.dumps([rec(call_id="bom-2")]).encode())
    (tmp_path / "c.txt").write_bytes(b"\xef\xbb\xbfAgent: " + OPEN.encode() + b"\nCustomer: ok\n")
    results = list(iter_calls(tmp_path))
    assert [type(r) for r in results] == [IngestOk, IngestOk, IngestOk, IngestOk]
    assert [r.call.call_id for r in results][:3] == ["bom-1", "bom-1", "bom-2"]


def test_stream_tolerates_a_bom_from_a_powershell_pipe():
    import io

    from voiceguard.stream import audit_stream

    line = b"\xef\xbb\xbf" + json.dumps(rec(call_id="ps-1")).encode() + b"\n"
    out = io.StringIO()
    audit_stream([line], out, ENGINE, None)
    v = json.loads(out.getvalue().splitlines()[0])
    assert v["call_id"] == "ps-1" and v["status"] == "PASS"
