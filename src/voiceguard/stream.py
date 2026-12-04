"""Streaming mode: continuous auditing, one verdict per call AS SOON AS it arrives.

    producer | voiceguard stream                          # JSONL on stdin → verdict JSONL on stdout
    voiceguard stream --follow calls.jsonl                # tail a growing file (like `tail -f`)

Each input line is parsed, audited and its verdict written and FLUSHED before the next line
is read, so a downstream consumer sees verdicts in real time. It uses the same parser,
engine, duplicate handling and fail-closed rules as batch mode (``pipeline._Run``). There's no
batching here: per-call latency matters more than throughput.

No broker is needed: stdin or a tailed file are enough for a demo and for simple
deployments. A Kafka/Kinesis consumer would call ``audit_stream`` with the message iterator.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TextIO

from voiceguard.engine import Engine
from voiceguard.ingest import IngestOk, parse_line
from voiceguard.pipeline import RunSummary, _Run
from voiceguard.store import VerdictStore


def follow(path: Path, poll_s: float = 0.2, idle_timeout_s: float | None = None) -> Iterator[bytes]:
    """Yield complete lines appended to ``path``, like ``tail -f`` from the beginning.
    Stops after ``idle_timeout_s`` seconds without new data (None = run forever)."""
    buf, idle = b"", 0.0
    with path.open("rb") as fh:
        while True:
            chunk = fh.readline()
            if chunk:
                idle = 0.0
                buf += chunk
                if buf.endswith(b"\n"):
                    yield buf
                    buf = b""
                continue
            if idle_timeout_s is not None and idle >= idle_timeout_s:
                if buf.strip():
                    yield buf  # a final line without a newline
                return
            time.sleep(poll_s)
            idle += poll_s


def audit_stream(
    lines: Iterable[bytes], out: TextIO, engine: Engine, store: VerdictStore | None = None
) -> RunSummary:
    summary = RunSummary("<stream>", engine.policy_version)
    run = _Run(engine, summary, out, store)
    t0 = time.perf_counter()
    for lineno, raw in enumerate(lines, start=1):
        res = parse_line(raw, lineno)
        if res is None:
            continue
        if isinstance(res, IngestOk):
            engine.prefetch([res.call])  # single-call scoring: lowest latency
        run.process(res)
        engine.clear_prefetch()
        out.flush()  # the consumer sees this verdict now, not at end of stream
    summary.seconds = time.perf_counter() - t0
    summary.status_counts = dict(sorted(run.statuses.items()))
    summary.findings_by_rule = dict(sorted(run.by_rule.items()))
    return summary


def stdin_lines() -> Iterator[bytes]:
    yield from sys.stdin.buffer
