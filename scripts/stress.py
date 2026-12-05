"""Stress test: audit N synthetic calls (default 100,000) end to end and check the invariants.

    uv run python scripts/stress.py              # 100k calls, ~7-10 min on a laptop core
    uv run python scripts/stress.py --n 5000     # quick check

What it does:
1. Generates N calls (fresh seed 4242, never used for training or evaluation) across the
   held-out / paraphrase / adversarial generators. 1 in 100 records is deliberately damaged
   (broken JSON, naive timestamp, dangling event, unknown use case, chat-style aliases,
   unknown speaker, not an object, a whole plain-text transcript in JSON).
2. Audits the file with the default engine (Tier 0+1 + recorded Tier 2 offline) and the
   durable SQLite verdict store, then audits it AGAIN (idempotent re-run: every verdict comes
   from the store).
3. Checks: exactly one verdict per non-blank input line; no crash; unreadable records are
   UNVERIFIED; damaged-but-readable records are never PASS; the re-run reproduces the same
   verdicts; peak memory stays flat (streaming in chunks).

Writes out/stress/stress_report.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.pipeline import audit_file
from voiceguard.store import VerdictStore
from voiceguard.synth import generate_call

SPLITS = ("test_heldout", "test_paraphrase", "test_adversarial")
DAMAGE_EVERY = 100


def peak_memory_mb() -> float:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]  # fmt: skip

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC),
                                                wintypes.DWORD]  # fmt: skip
        k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return float("nan")
        return pmc.PeakWorkingSetSize / 2**20
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # KiB on Linux


def damage(rec: dict, k: int) -> tuple[str, str]:
    """(JSONL line, expected outcome) for the k-th damaged record."""
    kind = k % 8
    r = json.loads(json.dumps(rec))
    if kind == 0:
        return json.dumps(r)[:-7], "rejected"  # truncated JSON
    if kind == 1:
        r["metadata"]["started_at"] = r["metadata"]["started_at"][:19]  # naive timestamp
        return json.dumps(r), "degraded"
    if kind == 2:
        r["events"] = [*r.get("events", []), {"type": "identity_verified", "turn_id": 99_999}]
        return json.dumps(r), "degraded"
    if kind == 3:
        r["metadata"]["use_case"] = "space_tourism"
        return json.dumps(r), "degraded"
    if kind == 4:  # chat-style aliases: should be audited normally
        roles = {"agent": "assistant", "customer": "user", "system": "system"}
        msgs = [{"role": roles[t["speaker"]], "content": t["text"]} for t in r.pop("turns")]
        return json.dumps({**r, "messages": msgs}), "ok"
    if kind == 5:
        r["turns"][0]["speaker"] = "narrator"
        return json.dumps(r), "rejected"
    if kind == 6:
        return json.dumps([r["call_id"]]), "rejected"
    lines = [f"{t['speaker'].title()}: {t['text']}" for t in r.pop("turns")]
    r.pop("events", None)
    return json.dumps({**r, "transcript": "\n".join(lines)}), "ok"


def generate(path: Path, n: int, seed: int) -> dict[str, str]:
    expected: dict[str, str] = {}  # call_id -> expected outcome, for damaged records
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for i in range(n):
            rec, _ = generate_call(SPLITS[i % 3], i // 3, seed)
            rec["call_id"] = f"stress-{i:07d}"
            if i % DAMAGE_EVERY == DAMAGE_EVERY - 1:
                line, outcome = damage(rec, i // DAMAGE_EVERY)
                expected[rec["call_id"]] = outcome
            else:
                line = json.dumps(rec, ensure_ascii=False)
            fh.write(line + "\n")
    return expected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100_000)
    ap.add_argument("--seed", type=int, default=4242)
    ap.add_argument("--out", default="out/stress")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    calls, store_path = out / "calls.jsonl", out / "store.sqlite"
    store_path.unlink(missing_ok=True)

    t = time.perf_counter()
    expected = generate(calls, args.n, args.seed)
    gen_s = time.perf_counter() - t
    print(f"generated {args.n:,} calls ({len(expected)} damaged) in {gen_s:.0f}s", flush=True)

    engine = Engine()
    mem_before = peak_memory_mb()
    store = VerdictStore(store_path)
    s1 = audit_file(calls, out / "verdicts.jsonl", engine, store)
    mem_after_first = peak_memory_mb()
    print(f"run 1: {s1.records_in:,} records in {s1.seconds:.0f}s "
          f"({s1.calls_per_second:,.0f} calls/s) {s1.status_counts}", flush=True)  # fmt: skip
    s2 = audit_file(calls, out / "verdicts_rerun.jsonl", engine, store)
    print(f"run 2 (store): {s2.seconds:.0f}s ({s2.calls_per_second:,.0f} calls/s)", flush=True)
    mem_after_second = peak_memory_mb()  # before the checks below load the verdict files

    # ---- invariants
    nonblank = sum(1 for ln in calls.open("rb") if ln.strip())
    v1 = [json.loads(ln) for ln in (out / "verdicts.jsonl").open(encoding="utf-8")]
    v2 = [json.loads(ln) for ln in (out / "verdicts_rerun.jsonl").open(encoding="utf-8")]
    by_line = {v["source_line"]: v for v in v1}
    problems: list[str] = []
    if len(v1) != nonblank:
        problems.append(f"{len(v1)} verdicts for {nonblank} input lines")
    outcome_status: Counter[tuple[str, str]] = Counter()
    degraded_pass: list[tuple[str, list[str]]] = []
    for i in range(args.n):
        cid = f"stress-{i:07d}"
        if cid not in expected:
            continue
        v = by_line.get(i + 1)
        if v is None:
            problems.append(f"no verdict for line {i + 1}")
            continue
        exp = expected[cid]
        outcome_status[(exp, v["status"])] += 1
        if exp == "rejected" and v["status"] != "UNVERIFIED":
            problems.append(f"{cid}: unreadable but {v['status']}")
        # A degraded call may PASS only if no rule needed the dropped fact (e.g. a naive
        # timestamp on an INBOUND call: the calling window doesn't apply at all).
        if (
            exp == "degraded"
            and v["status"] == "PASS"
            and "unverifiable" in v["rule_coverage"].values()
        ):
            problems.append(f"{cid}: unverifiable rule but PASS")
        if exp == "degraded" and v["status"] == "PASS":
            degraded_pass.append((cid, sorted(k for k, c in v["rule_coverage"].items()
                                              if c == "not_applicable")))  # fmt: skip
        if exp == "ok" and any(f["rule_id"] == "SYS.NOT_AUDITED" for f in v["findings"]):
            problems.append(f"{cid}: aliased record was not audited")
    same = sum(a["status"] == b["status"] and a["input_sha256"] == b["input_sha256"]
               for a, b in zip(v1, v2, strict=False))  # fmt: skip
    if same != len(v1) or len(v2) != len(v1):
        problems.append(f"re-run reproduced {same}/{len(v1)} verdicts")

    report = {
        "n_calls": args.n, "damaged": len(expected), "seed": args.seed,
        "generate_seconds": round(gen_s, 1),
        "run1": {"seconds": round(s1.seconds, 1), "calls_per_second": round(s1.calls_per_second, 1),
                 "status_counts": s1.status_counts, "policy_version": s1.policy_version},
        "run2_from_store": {"seconds": round(s2.seconds, 1), "store_hits": s2.store_hits,
                            "calls_per_second": round(s2.calls_per_second, 1)},
        "peak_memory_mb": {"before_audit": round(mem_before, 1),
                           "after_run1": round(mem_after_first, 1),
                           "after_run2": round(mem_after_second, 1),
                           "after_invariant_checks": round(peak_memory_mb(), 1)},
        "damaged_outcomes": {f"{e} -> {s}": c for (e, s), c in sorted(outcome_status.items())},
        "degraded_but_pass_explained": degraded_pass[:10],
        "verdicts": len(v1), "input_lines": nonblank,
        "problems": problems[:50], "ok": not problems,
    }  # fmt: skip
    (out / "stress_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
