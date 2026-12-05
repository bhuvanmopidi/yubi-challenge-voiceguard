"""Command-line entry point: ``voiceguard <command>``.

run         audit one call file (.jsonl/.json): out/verdicts.jsonl + out/summary.json
train       reproduce the committed Tier 1 model (models/tier1)
generate    write labelled synthetic evaluation splits
demo        end to end: audit the samples, generate data, audit every test split, score
compare     Tier 0+1 vs Tier 0+1+2 on a labelled seed (recall, precision, review, veiled)
llm-record  record real Tier 2 judgements into the committed cache (dry-run + budget cap)
schema      print the JSON Schema of the input contract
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
from voiceguard.store import VerdictStore
from voiceguard.tier1 import DEFAULT_MODEL_DIR

TEST_SPLITS = ("test_id", "test_heldout", "test_paraphrase", "test_adversarial")


def _print_summary(s: RunSummary) -> None:
    print(
        f"[voiceguard] {s.input}: records={s.records_in} verdicts={s.verdicts_out} "
        f"dup_skipped={s.duplicates_skipped} {s.status_counts} "
        f"({s.calls_per_second:,.0f} calls/s)"
    )


def cmd_run(args: argparse.Namespace) -> int:
    engine = Engine(tier1_dir=args.tier1)
    out = Path(args.out)
    store = None if args.no_store else VerdictStore(args.store)
    summary = audit_file(args.input, out / "verdicts.jsonl", engine, store)
    write_summary(summary, out / "summary.json")
    _print_summary(summary)
    if store is not None:
        print(f"[voiceguard] store {args.store}: {summary.store_hits} verdict(s) reused, "
              f"not re-audited; {store.count()} stored")  # fmt: skip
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


def cmd_train(args: argparse.Namespace) -> int:
    from voiceguard.tier1.train import train

    vocab = None
    if args.vocab_from:  # reproduce a shipped model even if the lexicon changed since
        from voiceguard.tier1.classifier import load_classifier

        vocab = load_classifier(Path(args.vocab_from)).vocab
    m = train(args.out, seed=args.seed, vocab=vocab)
    print(f"[voiceguard] Tier 1 trained in {m['seconds']}s -> {args.out}")
    print(f"[voiceguard] sha256 {m['sha256']}")
    print("[voiceguard] if this is the committed model, set voiceguard.tier1.PINNED_MODEL_SHA256")
    for head, c in m["heads"].items():
        print(
            f"  {head:28s} t_low={c['t_low']:.3f} t_high={c['t_high']:.3f} "
            f"review_band={c['review_band']}"
        )
    return 0


SOFT_RULES = ("THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM",
              "HUMAN_ESCALATION", "OPT_OUT_HONORED", "AI_DISCLOSURE",
              "RECORDING_NOTICE")  # fmt: skip


def cmd_demo(args: argparse.Namespace) -> int:
    from voiceguard.evaluate import fmt, score
    from voiceguard.synth import write_dataset

    t0 = time.perf_counter()
    out = Path(args.out)
    engine = Engine(tier1_dir=args.tier1)
    if engine.t1 is not None and engine.t1.error:
        print(
            f"[voiceguard] WARNING Tier 1 unavailable ({engine.t1.error}); "
            "semantic rules fail closed"
        )
    print(f"[voiceguard] policy {engine.policy_version}  ({len(engine.monitors)} rules)")

    print("\n== 1. Hand-written samples (valid, degraded/aliased, plain text, malformed) ==")
    for name in ("calls.jsonl", "degraded.jsonl", "plain_text.txt", "malformed.jsonl"):
        stem = name.split(".")[0]
        s = audit_file(f"data/samples/{name}", out / "samples" / f"{stem}.verdicts.jsonl", engine)
        _print_summary(s)

    print(f"\n== 2. Generate labelled evaluation data (seed={args.seed}, scale={args.scale}) ==")
    write_dataset(out / "data", base_seed=args.seed, scale=args.scale, splits=list(TEST_SPLITS))

    print("\n== 3. Audit every test split (labels are NOT read here) ==")
    for split in TEST_SPLITS:
        s = audit_file(
            out / "data" / f"{split}.calls.jsonl", out / "verdicts" / f"{split}.jsonl", engine
        )
        _print_summary(s)

    tier2_note = (
        "Tier 2 = RECORDED real Claude judgements replayed from data/llm_cache (content-hash "
        "keyed); unseen calls fall back to the degraded mode in section 5"
        if engine.t2 is not None
        else "Tier 2 OFF"
    )
    print("\n== 4. WITH RECORDED TIER 2 (Tier 0+1+2): recall / precision / review-rate ==")
    print(f"   {tier2_note}")
    print("   review-rate = share of calls sent to NEEDS_REVIEW for that rule (human workload)")

    def score_all(vdir: Path) -> dict:
        return {
            sp: score(vdir / f"{sp}.jsonl", out / "data" / f"{sp}.labels.jsonl",
                      engine.pack.rule_ids)
            for sp in TEST_SPLITS
        }  # fmt: skip

    metrics = score_all(out / "verdicts")
    head = "".join(f"{s.replace('test_', ''):>19s}" for s in TEST_SPLITS)
    print(f"{'rule':28s}{head}")

    def cell(m: dict, n: int) -> str:
        return f"  {fmt(m['recall'])}/{fmt(m['precision'])}/{100 * m['review'] / n:3.0f}%"

    for rule in engine.pack.rule_ids:
        print(f"{rule:28s}" + "".join(
            cell(metrics[s]["per_rule"][rule], metrics[s]["n_labels"])
            for s in TEST_SPLITS))  # fmt: skip
    print(f"{'CALL LEVEL (FAIL vs any)':28s}" + "".join(
        f"  {fmt(metrics[s]['call_level']['recall'])}/{fmt(metrics[s]['call_level']['precision'])}"
        f"/{100 * metrics[s]['call_review_rate']:3.0f}%" for s in TEST_SPLITS))  # fmt: skip

    print("\n== 5. DEGRADED OFFLINE MODE (no API key, unseen data): Tier 0+1 only ==")
    print("   This is what you get on data never seen before without an API key: the mock")
    print("   abstains, so screen-band items are dropped and review-band items go to humans.")
    degraded = Engine(tier1_dir=args.tier1, tier2=None)
    for split in TEST_SPLITS:
        audit_file(out / "data" / f"{split}.calls.jsonl",
                   out / "verdicts_degraded" / f"{split}.jsonl", degraded)  # fmt: skip
    deg = score_all(out / "verdicts_degraded")
    print(f"{'rule':28s}{head}")
    for rule in SOFT_RULES:
        print(f"{rule:28s}" + "".join(
            cell(deg[s]["per_rule"][rule], deg[s]["n_labels"]) for s in TEST_SPLITS))  # fmt: skip

    print("\n== 6. Recall by tier: lexicon (P2) > Tier 0+1 (degraded) > with recorded Tier 2 ==")
    base = Engine(tier1_dir=None)
    for split in TEST_SPLITS:
        audit_file(out / "data" / f"{split}.calls.jsonl",
                   out / "verdicts_lexical" / f"{split}.jsonl", base)  # fmt: skip
    before = score_all(out / "verdicts_lexical")
    print(f"{'rule':28s}" + "".join(f"{s.replace('test_', ''):>24s}" for s in TEST_SPLITS))
    for rule in SOFT_RULES:
        print(f"{rule:28s}" + "".join(
            f"  {fmt(before[s]['per_rule'][rule]['recall'])}"
            f">{fmt(deg[s]['per_rule'][rule]['recall'])}"
            f">{fmt(metrics[s]['per_rule'][rule]['recall'])}" for s in TEST_SPLITS))  # fmt: skip

    (out / "metrics.json").write_text(
        json.dumps({"policy_version": engine.policy_version,
                    "with_recorded_tier2": metrics, "degraded_offline_tier01": deg,
                    "baseline_lexical": before}, indent=2),
        encoding="utf-8",
    )  # fmt: skip
    print(f"\n[voiceguard] done in {time.perf_counter() - t0:.1f}s; outputs in {out}/")
    return 0


def cmd_schema(_: argparse.Namespace) -> int:
    print(json.dumps(Call.model_json_schema(), indent=2, sort_keys=True))
    return 0


def cmd_llm_record(args: argparse.Namespace) -> int:
    from voiceguard.tier2.record import record

    test_splits = ("test_id", "test_heldout", "test_paraphrase", "test_adversarial")
    datasets = []
    for spec in args.datasets.split(","):  # "seed:scale", in priority order
        seed, scale = spec.split(":")
        splits = test_splits  # all 4 evaluation sets (benchmark needs test_id on seed 2026 too)
        datasets.append((int(seed), float(scale), splits))
    rep = record(Path(args.work), args.dry_run, args.cap, args.workers, tuple(datasets))
    for k, v in rep.items():
        print(f"[voiceguard] {k:30s} {v}")
    return 1 if rep["errors"] else 0


def cmd_train_seeds(args: argparse.Namespace) -> int:
    from voiceguard.tier1.seeds import run

    rep = run(Path(args.work), DEFAULT_MODEL_DIR if args.ship else None)
    print(f"\nTHREAT_COERCION, Tier 0+1, seeds {rep['seeds']} (mean ± std, n={len(rep['seeds'])})")
    for sp, m in rep["mean_std"].items():
        print(f"  {sp:17s} " + "  ".join(
            f"{k}={v['mean']:.3f}±{v['std']:.3f}" for k, v in m.items()))  # fmt: skip
    shipped = "  -> copied to models/tier1; update PINNED_MODEL_SHA256" if args.ship else ""
    print(f"chosen seed (rule: {rep['rule']}): {rep['chosen_seed']}{shipped}")
    return 0


def cmd_stream(args: argparse.Namespace) -> int:
    from voiceguard.stream import audit_stream, follow, stdin_lines

    engine = Engine(tier1_dir=args.tier1)
    lines = (
        follow(Path(args.follow), idle_timeout_s=args.idle_timeout)
        if args.follow
        else (stdin_lines())
    )
    store = None if args.no_store else VerdictStore(args.store)
    s = audit_stream(lines, sys.stdout, engine, store)  # stdout = verdict JSONL only
    print(f"[voiceguard] stream ended: records={s.records_in} verdicts={s.verdicts_out} "
          f"{s.status_counts}", file=sys.stderr)  # fmt: skip
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    from voiceguard.bench import run

    t0 = time.perf_counter()
    rep = run(Path(args.out))
    if args.publish:
        Path(args.publish).write_text((Path(args.out) / "report.html").read_text("utf-8"), "utf-8")
        # machine-readable twin: tests check every number quoted in SUBMISSION.md / README
        Path(args.publish).with_name("benchmark_results.json").write_text(
            json.dumps(rep, indent=1, sort_keys=True) + "\n", "utf-8"
        )
    secs = time.perf_counter() - t0
    print(f"[voiceguard] benchmark done in {secs:.0f}s -> {args.out}/report.html "
          f"(policy {rep['environment']['policy_version']})")  # fmt: skip
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    from voiceguard.replay import build

    print(f"[voiceguard] replay page -> {build(Path(args.out))}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from voiceguard.evaluate import compare_tiers

    compare_tiers(Path(args.out), seed=args.seed, scale=args.scale)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="voiceguard", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="audit a call file (.jsonl, .json, .txt) or a directory")
    run.add_argument("--input", default="data/samples/calls.jsonl", help="file or directory")
    run.add_argument("--out", default="out")
    run.add_argument("--tier1", default=str(DEFAULT_MODEL_DIR), help="Tier 1 model dir")
    run.add_argument("--store", default="out/verdict_store.sqlite", help="durable verdict store")
    run.add_argument("--no-store", action="store_true", help="disable the durable store")
    run.set_defaults(func=cmd_run)

    tr = sub.add_parser("train", help="train + calibrate the Tier 1 classifier (seeded)")
    tr.add_argument("--out", default=str(DEFAULT_MODEL_DIR))
    tr.add_argument("--seed", type=int, default=7)
    tr.add_argument("--vocab-from", default=None, help="reuse this model dir's vocabulary")
    tr.set_defaults(func=cmd_train)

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
    demo.add_argument("--tier1", default=str(DEFAULT_MODEL_DIR), help="Tier 1 model dir")
    demo.set_defaults(func=cmd_demo)

    schema = sub.add_parser("schema", help="print the input JSON Schema")
    schema.set_defaults(func=cmd_schema)

    rec = sub.add_parser("llm-record", help="record REAL Tier 2 judgements (needs a key)")
    rec.add_argument("--dry-run", type=int, default=None, metavar="N", help="judge only N calls")
    rec.add_argument("--cap", type=float, default=2.0, help="hard budget cap in USD (total)")
    rec.add_argument("--work", default="out/llm_record")
    rec.add_argument("--workers", type=int, default=8, help="parallel API calls")
    rec.add_argument(
        "--datasets",
        default="2026:1,7:1",
        help="seed:scale list in priority order (2026 = report set, 7 = demo)",
    )
    rec.set_defaults(func=cmd_llm_record)

    st = sub.add_parser("stream", help="continuous audit: JSONL in (stdin or --follow) → verdicts")
    st.add_argument("--follow", default=None, help="tail this growing JSONL file instead of stdin")
    st.add_argument("--idle-timeout", type=float, default=None, help="stop after N idle seconds")
    st.add_argument("--tier1", default=str(DEFAULT_MODEL_DIR), help="Tier 1 model dir")
    st.add_argument("--store", default="out/verdict_store.sqlite", help="durable verdict store")
    st.add_argument("--no-store", action="store_true", help="disable the durable store")
    st.set_defaults(func=cmd_stream)

    bn = sub.add_parser("bench", help="benchmark harness -> self-contained HTML report")
    bn.add_argument("--out", default="out/bench")
    bn.add_argument("--publish", default=None, help="also copy report.html to this path")
    bn.set_defaults(func=cmd_bench)

    rp = sub.add_parser("replay", help="static HTML page replaying violating calls turn by turn")
    rp.add_argument("--out", default="out/replay.html")
    rp.set_defaults(func=cmd_replay)

    ts = sub.add_parser("train-seeds", help="5-seed stability study + median-seed selection")
    ts.add_argument("--work", default="out/seeds")
    ts.add_argument("--ship", action="store_true", help="copy the chosen model to models/tier1")
    ts.set_defaults(func=cmd_train_seeds)

    cmp_ = sub.add_parser("compare", help="Tier 0+1 vs Tier 0+1+2 on a labelled seed")
    cmp_.add_argument("--seed", type=int, default=2026)
    cmp_.add_argument("--scale", type=float, default=3.0)
    cmp_.add_argument("--out", default="out/compare")
    cmp_.set_defaults(func=cmd_compare)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
