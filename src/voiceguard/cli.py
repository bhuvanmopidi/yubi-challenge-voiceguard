"""Command-line entry point: ``voiceguard <command>``.

run       audit one call file (.jsonl/.json): out/verdicts.jsonl + out/summary.json
generate  write labelled synthetic evaluation splits
demo      end to end: audit the samples, generate data, audit every test split, score
schema    print the JSON Schema of the input contract
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.pipeline import RunSummary, audit_file, write_summary
from voiceguard.schemas import Call

TEST_SPLITS = ("test_id", "test_heldout", "test_paraphrase", "test_adversarial")


def _print_summary(s: RunSummary) -> None:
    print(
        f"[voiceguard] {s.input}: records={s.records_in} verdicts={s.verdicts_out} "
        f"dup_skipped={s.duplicates_skipped} {s.status_counts} "
        f"({s.calls_per_second:,.0f} calls/s)"
    )


def cmd_run(args: argparse.Namespace) -> int:
    engine = Engine()
    out = Path(args.out)
    summary = audit_file(args.input, out / "verdicts.jsonl", engine)
    write_summary(summary, out / "summary.json")
    _print_summary(summary)
    print(f"[voiceguard] policy {engine.policy_version}; wrote {out / 'verdicts.jsonl'}")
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


def cmd_demo(args: argparse.Namespace) -> int:
    from voiceguard.evaluate import fmt, score
    from voiceguard.synth import write_dataset

    t0 = time.perf_counter()
    out = Path(args.out)
    engine = Engine()
    print(f"[voiceguard] policy {engine.policy_version}  ({len(engine.monitors)} rules)")

    print("\n== 1. Hand-written samples (valid + malformed) ==")
    for name in ("calls", "malformed"):
        s = audit_file(
            f"data/samples/{name}.jsonl", out / "samples" / f"{name}.verdicts.jsonl", engine
        )
        _print_summary(s)

    print(f"\n== 2. Generate labelled evaluation data (seed={args.seed}, scale={args.scale}) ==")
    write_dataset(out / "data", base_seed=args.seed, scale=args.scale, splits=list(TEST_SPLITS))

    print("\n== 3. Audit every test split (labels are NOT read here) ==")
    summaries = {}
    for split in TEST_SPLITS:
        s = audit_file(
            out / "data" / f"{split}.calls.jsonl", out / "verdicts" / f"{split}.jsonl", engine
        )
        summaries[split] = s
        _print_summary(s)

    print("\n== 4. Score against ground truth: recall / precision per rule ==")
    metrics = {
        split: score(out / "verdicts" / f"{split}.jsonl", out / "data" / f"{split}.labels.jsonl",
                     engine.pack.rule_ids)
        for split in TEST_SPLITS
    }  # fmt: skip
    head = "".join(f"{s.replace('test_', ''):>16s}" for s in TEST_SPLITS)
    print(f"{'rule':28s}{head}")

    def cell(m: dict) -> str:
        return f"  {fmt(m['recall'])}/{fmt(m['precision'])}"

    for rule in engine.pack.rule_ids:
        print(f"{rule:28s}" + "".join(cell(metrics[s]["per_rule"][rule]) for s in TEST_SPLITS))
    print(
        f"{'CALL LEVEL (FAIL vs any)':28s}"
        + "".join(cell(metrics[s]["call_level"]) for s in TEST_SPLITS)
    )
    (out / "metrics.json").write_text(
        json.dumps({"policy_version": engine.policy_version, "splits": metrics}, indent=2),
        encoding="utf-8",
    )
    print(f"\n[voiceguard] done in {time.perf_counter() - t0:.1f}s; outputs in {out}/")
    return 0


def cmd_schema(_: argparse.Namespace) -> int:
    print(json.dumps(Call.model_json_schema(), indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="voiceguard", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="audit one call file")
    run.add_argument("--input", default="data/samples/calls.jsonl")
    run.add_argument("--out", default="out")
    run.set_defaults(func=cmd_run)

    gen = sub.add_parser("generate", help="generate labelled synthetic evaluation splits")
    gen.add_argument("--out", default="out/data")
    gen.add_argument("--seed", type=int, default=7)
    gen.add_argument("--scale", type=float, default=1.0, help="multiply default split sizes")
    gen.add_argument("--splits", nargs="*", default=None, help="subset of splits (default: all)")
    gen.set_defaults(func=cmd_generate)

    demo = sub.add_parser("demo", help="end-to-end: samples + generated splits + scoring")
    demo.add_argument("--out", default="out")
    demo.add_argument("--seed", type=int, default=7)
    demo.add_argument("--scale", type=float, default=1.0)
    demo.set_defaults(func=cmd_demo)

    schema = sub.add_parser("schema", help="print the input JSON Schema")
    schema.set_defaults(func=cmd_schema)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
