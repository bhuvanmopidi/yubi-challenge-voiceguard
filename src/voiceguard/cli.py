"""Command-line entry point: ``voiceguard <command>``.

P0 commands:
  run      ingest + validate a call file; writes out/ingest_report.json and
           out/verdicts.jsonl (UNVERIFIED verdicts for rejected records).
           The policy engine plugs in here from P2 onward.
  schema   print the JSON Schema of the input contract.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from voiceguard import ENGINE_VERSION
from voiceguard.ingest import IngestError, IngestOk, iter_calls
from voiceguard.schemas import Call, CallVerdict, Finding, Severity, VerdictSource, VerdictStatus

POLICY_VERSION_P0 = "none"  # no policy pack loaded yet (arrives in P2)


def _rejected_verdict(err: IngestError) -> CallVerdict:
    return CallVerdict(
        call_id=err.call_id,
        policy_version=POLICY_VERSION_P0,
        engine_version=ENGINE_VERSION,
        input_sha256=err.input_sha256,
        status=VerdictStatus.UNVERIFIED,
        reasons=err.reasons,
        source_line=err.source_line,
        findings=[
            Finding(
                rule_id="SYS.INPUT_INVALID",
                severity=Severity.HIGH,
                source=VerdictSource.SYSTEM,
                message="Record failed input validation; it was not audited.",
            )
        ],
    )


def cmd_run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    reason_counts: Counter[str] = Counter()
    ok = rejected = 0
    with (out_dir / "verdicts.jsonl").open("w", encoding="utf-8") as vfh:
        for res in iter_calls(args.input):
            if isinstance(res, IngestOk):
                ok += 1
                continue
            assert isinstance(res, IngestError)
            rejected += 1
            for r in res.reasons:
                reason_counts[r.split(":")[0]] += 1
            vfh.write(_rejected_verdict(res).model_dump_json() + "\n")

    report = {
        "engine_version": ENGINE_VERSION,
        "input": str(args.input),
        "records_valid": ok,
        "records_rejected": rejected,
        "rejection_fields": dict(reason_counts.most_common()),
    }
    (out_dir / "ingest_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[voiceguard] input={args.input}  valid={ok}  rejected(UNVERIFIED)={rejected}")
    print(f"[voiceguard] wrote {out_dir / 'ingest_report.json'} and {out_dir / 'verdicts.jsonl'}")
    return 0


def cmd_generate(args: argparse.Namespace) -> int:
    from voiceguard.synth import write_dataset  # evaluation-only dependency, imported lazily

    manifest = write_dataset(args.out, base_seed=args.seed, scale=args.scale, splits=args.splits)
    for name, info in manifest["splits"].items():
        print(
            f"[voiceguard] {name:17s} calls={info['n_calls']:5d}  "
            f"with_violation={info['calls_with_violation']:5d}  families={info['families']}"
        )
    print(f"[voiceguard] wrote {Path(args.out) / 'manifest.json'}")
    return 0


def cmd_schema(_: argparse.Namespace) -> int:
    print(json.dumps(Call.model_json_schema(), indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="voiceguard", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="ingest, validate and (later) audit a call file")
    run.add_argument("--input", default="data/samples/calls.jsonl")
    run.add_argument("--out", default="out")
    run.set_defaults(func=cmd_run)

    gen = sub.add_parser("generate", help="generate labelled synthetic evaluation splits")
    gen.add_argument("--out", default="out/data")
    gen.add_argument("--seed", type=int, default=7)
    gen.add_argument("--scale", type=float, default=1.0, help="multiply default split sizes")
    gen.add_argument("--splits", nargs="*", default=None, help="subset of splits (default: all)")
    gen.set_defaults(func=cmd_generate)

    schema = sub.add_parser("schema", help="print the input JSON Schema")
    schema.set_defaults(func=cmd_schema)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
