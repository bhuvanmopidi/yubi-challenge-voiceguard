"""P0 tests: the input contract and the "never crash on bad input" guarantee."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from voiceguard.ingest import IngestError, IngestOk, canonical_sha256, iter_calls, validate_record

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "data" / "samples"


def _minimal(**overrides):
    rec = {
        "call_id": "t-1",
        "metadata": {"started_at": "2026-12-03T10:00:00+05:30"},
        "turns": [{"turn_id": 0, "speaker": "agent", "text": "hello"}],
    }
    rec.update(overrides)
    return rec


# ------------------------------------------------------------------ happy path


def test_sample_calls_all_valid():
    results = list(iter_calls(SAMPLES / "calls.jsonl"))
    assert len(results) == 4
    assert all(isinstance(r, IngestOk) for r in results)


def test_minimal_record_gets_defaults():
    res = validate_record(_minimal())
    assert isinstance(res, IngestOk)
    assert res.call.metadata.customer_timezone == "Asia/Kolkata"
    assert res.call.events == []


def test_utc_timestamp_converted_to_customer_local_time():
    res = validate_record(_minimal(metadata={"started_at": "2026-12-03T05:30:00Z"}))
    assert isinstance(res, IngestOk)
    assert res.call.metadata.local_start().hour == 11  # 05:30 UTC == 11:00 IST


def test_unknown_extra_fields_are_tolerated():
    res = validate_record(_minimal(vendor_field={"x": 1}))
    assert isinstance(res, IngestOk)


def test_json_array_file(tmp_path):
    f = tmp_path / "calls.json"
    f.write_text(json.dumps([_minimal(call_id="a"), _minimal(call_id="b")]), encoding="utf-8")
    assert [type(r) for r in iter_calls(f)] == [IngestOk, IngestOk]


# ------------------------------------------------------------- rejection paths


def test_every_malformed_sample_is_rejected_with_reason():
    results = list(iter_calls(SAMPLES / "malformed.jsonl"))
    assert len(results) == 8
    for r in results:
        assert isinstance(r, IngestError)
        assert r.reasons and all(isinstance(x, str) and x for x in r.reasons)


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"turns": []}, "turns"),
        ({"call_id": "has space"}, "call_id"),
        ({"turns": [{"turn_id": 0, "speaker": "narrator", "text": "hi"}]}, "speaker"),
        (
            {
                "turns": [
                    {"turn_id": 1, "speaker": "agent", "text": "a"},
                    {"turn_id": 1, "speaker": "customer", "text": "b"},
                ]
            },
            "strictly increasing",
        ),
        ({"schema_version": "2.0"}, "unsupported schema_version"),
    ],
)
def test_specific_rejections(override, fragment):
    res = validate_record(_minimal(**override))
    assert isinstance(res, IngestError)
    assert any(fragment in r for r in res.reasons), res.reasons


def test_rejection_keeps_call_id_when_readable():
    res = validate_record(_minimal(turns=[]))
    assert isinstance(res, IngestError) and res.call_id == "t-1"


def test_missing_file_is_an_error_not_an_exception(tmp_path):
    results = list(iter_calls(tmp_path / "nope.jsonl"))
    assert len(results) == 1 and isinstance(results[0], IngestError)


def test_non_utf8_line_rejected(tmp_path):
    f = tmp_path / "x.jsonl"
    f.write_bytes(b"\xff\xfe\x00garbage\n" + json.dumps(_minimal()).encode() + b"\n")
    kinds = [type(r) for r in iter_calls(f)]
    assert kinds == [IngestError, IngestOk]  # one bad line does not poison the rest


def test_hostile_json_values_do_not_crash(tmp_path):
    """Regression (AI_AUDIT_LOG #2): valid JSON that Python's json module refuses to load."""
    f = tmp_path / "evil.jsonl"
    huge_int = '{"call_id": ' + "1" * 5000 + "}"
    deep = "[" * 100_000 + "]" * 100_000
    f.write_text("\n".join([huge_int, deep, json.dumps(_minimal())]) + "\n", encoding="utf-8")
    kinds = [type(r) for r in iter_calls(f)]
    assert kinds == [IngestError, IngestError, IngestOk]


def test_hostile_json_file_does_not_crash(tmp_path):
    f = tmp_path / "evil.json"
    f.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    results = list(iter_calls(f))
    assert len(results) == 1 and isinstance(results[0], IngestError)


# ------------------------------------------------------------------ invariants

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=20),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(max_size=10), children, max_size=4),
    max_leaves=20,
)


@settings(max_examples=300, deadline=None)
@given(json_values)
def test_invariant_validate_never_raises(value):
    """Any JSON value → exactly one IngestOk/IngestError, never an exception."""
    assert isinstance(validate_record(value), IngestOk | IngestError)


@settings(max_examples=200, deadline=None)
@given(st.binary(max_size=300))
def test_invariant_one_result_per_nonblank_line(tmp_path_factory, blob):
    f = tmp_path_factory.mktemp("fuzz") / "f.jsonl"
    f.write_bytes(blob)
    nonblank = [ln for ln in blob.split(b"\n") if ln.strip()]
    assert len(list(iter_calls(f))) == len(nonblank)


@settings(max_examples=100, deadline=None)
@given(st.permutations(["call_id", "metadata", "turns"]))
def test_invariant_hash_ignores_key_order(order):
    rec = _minimal()
    assert canonical_sha256({k: rec[k] for k in order}) == canonical_sha256(rec)


def test_published_json_schema_matches_models():
    """docs/schema/call.schema.json must not drift from the code (regenerate: make schema)."""
    from voiceguard.schemas import Call

    published = json.loads((ROOT / "docs" / "schema" / "call.schema.json").read_text("utf-8"))
    assert published == Call.model_json_schema()


def test_json_error_column_points_at_real_position():
    """Regression (AI_AUDIT_LOG #3): trailing newline used to shift errors to 'col 1'."""
    results = list(iter_calls(SAMPLES / "malformed.jsonl"))
    assert any("(col 37)" in r for r in results[1].reasons), results[1].reasons
