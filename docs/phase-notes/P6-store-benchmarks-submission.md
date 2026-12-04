# Phase P6: Durable Store, #21 Fix, Benchmarks, Replay, Submission

| # | Item | Where |
|---|---|---|
| 1 | Durable store, PRIMARY KEY (content sha256, policy_version); `run` / `stream` use it by default | `store.py`, `pipeline.py`, `tests/test_store.py` |
| 2 | Word-list hits → Tier 2 judge when available; still FAIL offline (ADR-037) | `engine/engine.py`, `engine/monitors.py` |
| 3 | Benchmark harness + self-contained HTML report | `bench.py`, `docs/benchmark_report.html` |
| 4 | Live replay demo (static, vanilla JS) with stop point | `replay.py`, `docs/replay.html` |
| 5 | SUBMISSION.md (748 words, 8 sections) + template / word-count tests | `SUBMISSION.md`, `tests/test_submission.py` |
| 6 | Clean-clone check: fresh `git clone` → `docker build` (empty cache) → `docker run` = **53.3 s**; in-container pytest 174 passed (after fixing #24) | release procedure |

## Key numbers

- #21 fix: threat precision on familiar wording 0.913 → 1.000; other sets and all recall
  unchanged.
- Template-grouped CIs: held-out threat recall with Tier 2 = 1.00 [0.51, 1.00] (4 templates).
- Batch about 450 calls/s; stream 182 calls/s (p50 5.4 ms); per-turn decision p99 6.4 ms;
  LLM p95 2.81 s.
- ECE (Tier 1, turn level) 0.001–0.014. Most turns are easy negatives, so the reliability
  diagram is the more informative view.
- Additional judgements: 562 calls, $0.154. Ledger total $1.492. Tests: 174.
