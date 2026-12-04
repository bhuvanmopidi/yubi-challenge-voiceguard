# Phase P5: Risk-Based Routing, Streaming, Compliance & Production Readiness

| # | Item | Where |
|---|---|---|
| 1 | Strict vs harassment-inclusive threat precision; labels frozen; ambiguity documented | `evaluate.py`, `docs/POLICIES.md` |
| 2 | Risk-based Tier 2 routing per use case (collections 95%, others 80%), config-driven | `policy/packs/v1.yaml`, `tier1/classifier.py`, `engine/monitors.py` |
| 3 | Degraded offline mode reported separately (README table A, demo section 5) | `README.md`, `cli.py` |
| 4 | Repo renamed; remote and links updated | git remote, `README.md`, `SUBMISSION.md` |
| 5 | Cache keyed by content hash only, no call IDs; unseen calls never hit it (tested) | `tier2/judge.py`, `tier2/prompt.py`, `tests/test_tier2.py` |
| 6 | Streaming mode (stdin / `--follow`), per-call flush, live subprocess test | `stream.py`, `tests/test_stream.py` |
| 7 | `source:` regulation reference on every rule and finding | `policy/packs/v1.yaml`, `schemas.py` |
| 8 | Provider-agnostic `JudgeBackend`; swap guide | `tier2/backends.py`, `docs/TIER2.md` §11 |
| 9 | PASS sampling audit (1%, content-seeded), FN estimate with Wilson CI | `engine/engine.py`, `evaluate.py` |
| 10 | Production roadmap | `docs/ROADMAP.md` |

Model re-pinned (seed 42 retrained with per-recall screening thresholds; same scores):
`6e575d07…`. Additional judgements recorded for the new routing: 614 calls, $0.161 (ledger
total $1.337). Tests: 160 passing.
