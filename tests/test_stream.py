"""P5: streaming mode: one verdict per call, emitted as each call arrives."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.stream import audit_stream, follow
from voiceguard.synth import generate_split

ROOT = Path(__file__).resolve().parents[1]


class CountingWriter(io.StringIO):
    flushes = 0

    def flush(self):
        self.flushes += 1
        super().flush()


def _lines(n=5, seed=3):
    return [(json.dumps(c) + "\n").encode() for c, _ in generate_split("test_id", n, seed)]


def test_one_verdict_per_record_in_order_flushed_each_time():
    calls = _lines(5)
    lines = [calls[0], b"\n", b'{"broken": \n', calls[1], calls[1], *calls[2:]]
    out = CountingWriter()
    s = audit_stream(lines, out, Engine(tier1_dir=None))
    verdicts = [json.loads(x) for x in out.getvalue().splitlines()]
    assert s.records_in == 7 and s.duplicates_skipped == 1 and len(verdicts) == 6
    assert verdicts[1]["status"] == "UNVERIFIED"  # malformed line → fail-closed, never dropped
    ids = [v["call_id"] for v in verdicts if v["call_id"]]
    assert ids == [json.loads(c)["call_id"] for c in calls]  # arrival order preserved
    assert out.flushes >= len(verdicts)  # flushed per record, not at the end


def test_stream_and_batch_give_identical_verdicts(tmp_path):
    from voiceguard.pipeline import audit_file

    lines = _lines(20, seed=9)
    (tmp_path / "in.jsonl").write_bytes(b"".join(lines))
    eng = Engine(tier1_dir=None)
    audit_file(tmp_path / "in.jsonl", tmp_path / "batch.jsonl", eng)
    out = io.StringIO()
    audit_stream(lines, out, eng)
    assert out.getvalue() == (tmp_path / "batch.jsonl").read_text(encoding="utf-8")


def test_follow_tails_a_growing_file(tmp_path):
    f = tmp_path / "live.jsonl"
    f.write_bytes(b"")
    lines = _lines(3)

    def producer():
        for ln in lines:
            time.sleep(0.15)
            with f.open("ab") as fh:
                fh.write(ln)

    t = threading.Thread(target=producer)
    t.start()
    got = list(follow(f, poll_s=0.05, idle_timeout_s=0.8))
    t.join()
    assert got == lines


def test_cli_emits_each_verdict_before_the_next_call_arrives():
    """Real subprocess: send one call, read its verdict, THEN send the next one."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "voiceguard", "stream"], cwd=ROOT,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**__import__("os").environ, "VOICEGUARD_TIER2": "off"},
    )  # fmt: skip
    q: queue.Queue[bytes] = queue.Queue()
    threading.Thread(target=lambda: [q.put(x) for x in iter(proc.stdout.readline, b"")],
                     daemon=True).start()  # fmt: skip
    try:
        for line in _lines(3, seed=5):
            proc.stdin.write(line)
            proc.stdin.flush()
            verdict = json.loads(q.get(timeout=60))  # arrives while stdin is still open
            assert verdict["call_id"] == json.loads(line)["call_id"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=60)
    assert proc.returncode == 0
