"""Batch pipeline: input file → one verdict per record → verdicts.jsonl + summary.

Accounting invariant: ``records_in == verdicts_out + duplicates_skipped``. Every non-blank
input record is accounted for exactly once.

Duplicates within one run (same ``call_id``):
* same content hash → idempotent replay: skipped, counted, no second verdict
* different content → the later record is UNVERIFIED ("conflicting duplicate"); we can't
  know which version is authoritative

Performance: records are read in chunks of ``CHUNK_SIZE``. Tier 1 scores each chunk in one
vectorised pass (``engine.prefetch``), then records are audited one by one, in input order.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TextIO

from voiceguard.engine import Engine
from voiceguard.ingest import IngestError, IngestOk, IngestResult, iter_calls
from voiceguard.schemas import CallVerdict
from voiceguard.store import VerdictStore

CHUNK_SIZE = 256


@dataclass
class RunSummary:
    input: str
    policy_version: str
    records_in: int = 0
    verdicts_out: int = 0
    duplicates_skipped: int = 0
    store_hits: int = 0  # verdicts reused from the durable store (not re-audited)
    status_counts: dict[str, int] = field(default_factory=dict)
    findings_by_rule: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def calls_per_second(self) -> float:
        return self.verdicts_out / self.seconds if self.seconds else 0.0


def _chunks(items: Iterable[IngestResult], n: int) -> Iterator[list[IngestResult]]:
    buf: list[IngestResult] = []
    for x in items:
        buf.append(x)
        if len(buf) >= n:
            yield buf
            buf = []
    if buf:
        yield buf


class _Run:
    """State of one ``audit_file`` run: counters, seen ids, output handle."""

    def __init__(
        self, engine: Engine, summary: RunSummary, fh: TextIO, store: VerdictStore | None = None
    ):
        self.engine, self.summary, self.fh, self.store = engine, summary, fh, store
        self.statuses: Counter[str] = Counter()
        self.by_rule: Counter[str] = Counter()
        self.seen: dict[str, str] = {}  # call_id -> input sha256

    def verdict_for(self, res: IngestResult) -> CallVerdict | None:
        """The verdict for one record, or None for an idempotent duplicate (skipped)."""
        if isinstance(res, IngestError):
            return self.engine.rejected(res.call_id, res.input_sha256, res.reasons, res.source_line)
        assert isinstance(res, IngestOk)
        cid = res.call.call_id
        if cid in self.seen and self.seen[cid] == res.input_sha256:
            return None
        if cid in self.seen:
            reason = "conflicting duplicate call_id: same id, different content"
            return self.engine.rejected(cid, res.input_sha256, [reason], res.source_line)
        self.seen[cid] = res.input_sha256
        if self.store is not None:  # durable idempotency across runs
            stored = self.store.get(res.input_sha256, self.engine.policy_version)
            if stored is not None:
                self.summary.store_hits += 1
                return stored.model_copy(update={"source_line": res.source_line})
        verdict = self.engine.audit(res.call, res.input_sha256, res.source_line)
        if self.store is not None:
            self.store.put(verdict)
        return verdict

    def process(self, res: IngestResult) -> None:
        self.summary.records_in += 1
        verdict = self.verdict_for(res)
        if verdict is None:
            self.summary.duplicates_skipped += 1
            return
        self.statuses[verdict.status.value] += 1
        self.by_rule.update(f.rule_id for f in verdict.findings)
        self.fh.write(verdict.model_dump_json() + "\n")
        self.summary.verdicts_out += 1


def audit_file(
    input_path: str | Path,
    out_path: str | Path,
    engine: Engine,
    store: VerdictStore | None = None,
) -> RunSummary:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    summary = RunSummary(str(input_path), engine.policy_version)
    t0 = time.perf_counter()
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        run = _Run(engine, summary, fh, store)
        for chunk in _chunks(iter_calls(input_path), CHUNK_SIZE):
            engine.prefetch([r.call for r in chunk if isinstance(r, IngestOk)])
            for res in chunk:
                run.process(res)
            engine.clear_prefetch()
    summary.seconds = time.perf_counter() - t0
    summary.status_counts = dict(sorted(run.statuses.items()))
    summary.findings_by_rule = dict(sorted(run.by_rule.items()))
    return summary


def write_summary(summary: RunSummary, path: str | Path) -> None:
    data = asdict(summary) | {"calls_per_second": round(summary.calls_per_second, 1)}
    Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
