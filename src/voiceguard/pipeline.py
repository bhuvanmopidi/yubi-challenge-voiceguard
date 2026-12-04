"""Batch pipeline: input file → one verdict per record → verdicts.jsonl + summary.

Accounting invariant: ``records_in == verdicts_out + duplicates_skipped``. Every non-blank
input record is accounted for exactly once.

Duplicates within one run (same ``call_id``):
* same content hash → idempotent replay: skipped, counted, no second verdict
* different content → the later record is UNVERIFIED ("conflicting duplicate"); we can't
  know which version is authoritative
(P4 makes this durable across runs with a store keyed on (call_id, policy_version).)
"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.ingest import IngestError, IngestOk, iter_calls


@dataclass
class RunSummary:
    input: str
    policy_version: str
    records_in: int = 0
    verdicts_out: int = 0
    duplicates_skipped: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    findings_by_rule: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def calls_per_second(self) -> float:
        return self.verdicts_out / self.seconds if self.seconds else 0.0


def audit_file(input_path: str | Path, out_path: str | Path, engine: Engine) -> RunSummary:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    summary = RunSummary(str(input_path), engine.policy_version)
    statuses: Counter[str] = Counter()
    by_rule: Counter[str] = Counter()
    seen: dict[str, str] = {}  # call_id -> input sha256
    t0 = time.perf_counter()
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        for res in iter_calls(input_path):
            summary.records_in += 1
            if isinstance(res, IngestError):
                verdict = engine.rejected(
                    res.call_id, res.input_sha256, res.reasons, res.source_line
                )
            else:
                assert isinstance(res, IngestOk)
                cid = res.call.call_id
                if cid in seen and seen[cid] == res.input_sha256:
                    summary.duplicates_skipped += 1
                    continue
                if cid in seen:
                    verdict = engine.rejected(
                        cid, res.input_sha256,
                        ["conflicting duplicate call_id: same id, different content"],
                        res.source_line,
                    )  # fmt: skip
                else:
                    seen[cid] = res.input_sha256
                    verdict = engine.audit(res.call, res.input_sha256, res.source_line)
            statuses[verdict.status.value] += 1
            by_rule.update(f.rule_id for f in verdict.findings)
            fh.write(verdict.model_dump_json() + "\n")
            summary.verdicts_out += 1
    summary.seconds = time.perf_counter() - t0
    summary.status_counts = dict(sorted(statuses.items()))
    summary.findings_by_rule = dict(sorted(by_rule.items()))
    return summary


def write_summary(summary: RunSummary, path: str | Path) -> None:
    data = asdict(summary) | {"calls_per_second": round(summary.calls_per_second, 1)}
    Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
