"""P6: durable store: a call is never audited twice across runs."""

from __future__ import annotations

import json
import threading

from voiceguard.engine import Engine
from voiceguard.pipeline import audit_file
from voiceguard.schemas import CallVerdict, VerdictStatus
from voiceguard.store import VerdictStore
from voiceguard.synth import generate_split


def _write(tmp_path, calls, name="in.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps(c) + "\n" for c in calls), encoding="utf-8")
    return p


def _counting(engine, monkeypatch):
    calls = {"n": 0}
    real = engine.audit

    def counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(engine, "audit", counted)
    return calls


def test_second_run_reuses_every_verdict_without_auditing(tmp_path, monkeypatch):
    calls = [c for c, _ in generate_split("test_id", 25, 8)]
    src = _write(tmp_path, calls)
    eng = Engine(tier1_dir=None)
    counter = _counting(eng, monkeypatch)
    store = VerdictStore(tmp_path / "s.sqlite")
    s1 = audit_file(src, tmp_path / "v1.jsonl", eng, store)
    assert counter["n"] == 25 and s1.store_hits == 0 and store.count() == 25
    store.close()
    store2 = VerdictStore(tmp_path / "s.sqlite")  # a NEW process/run, same file
    s2 = audit_file(src, tmp_path / "v2.jsonl", eng, store2)
    assert counter["n"] == 25 and s2.store_hits == 25  # nothing audited again
    assert (tmp_path / "v1.jsonl").read_text() == (tmp_path / "v2.jsonl").read_text()


def test_edited_content_or_new_policy_is_audited_again(tmp_path, monkeypatch):
    calls = [c for c, _ in generate_split("test_id", 5, 8)]
    eng = Engine(tier1_dir=None)
    counter = _counting(eng, monkeypatch)
    store = VerdictStore(tmp_path / "s.sqlite")
    audit_file(_write(tmp_path, calls, "in1.jsonl"), tmp_path / "out1.jsonl", eng, store)
    calls[0]["turns"][0]["text"] += " Please hold."  # same call_id, different content
    audit_file(_write(tmp_path, calls, "in2.jsonl"), tmp_path / "out2.jsonl", eng, store)
    assert counter["n"] == 6  # only the edited call was audited again
    first = store.get(json.loads((tmp_path / "out1.jsonl").read_text().splitlines()[1])[
        "input_sha256"], eng.policy_version)  # fmt: skip
    assert first is not None
    assert store.get(first.input_sha256, eng.policy_version + "+new-model") is None


def test_unique_key_holds_under_concurrent_writers(tmp_path):
    store = VerdictStore(tmp_path / "s.sqlite")
    v = CallVerdict(call_id="c1", policy_version="pv", engine_version="e", input_sha256="h",
                    status=VerdictStatus.PASS)  # fmt: skip
    results: list[bool] = []
    lock = threading.Lock()

    def put():
        r = VerdictStore(tmp_path / "s.sqlite").put(v)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=put) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert store.count() == 1 and results.count(True) == 1  # exactly one writer won
