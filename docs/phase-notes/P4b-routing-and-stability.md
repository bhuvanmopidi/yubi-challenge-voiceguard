# Phase P4b: LLM Screening, Training Stability, Real Judgements

## What was built

| Item | File(s) |
|---|---|
| 25–27 threat / abuse / mis-selling templates per train family (RBI/SEBI-derived) + hard negatives | `synth/banks/train*.yaml` |
| Screening threshold `t_screen` (95% out-of-family calibration recall), `screen` band | `tier1/classifier.py`, `engine/monitors.py`, `engine/engine.py` |
| Projected LLM routing rate in the model manifest; calibration-only trade-off curve | `tier1/classifier.py`, `scripts/screening_curve.py` |
| Selection rule committed before training (`ef46395`); 5-seed study; median-AP seed shipped | `tier1/seeds.py`, `voiceguard train-seeds`, `make select-model` |
| Shipped model: seed 42, sha256 `3f656b89…` pinned | `models/tier1/`, `tier1/__init__.py` |
| Parallel recording with atomic worst-case budget reservation | `tier2/judge.py`, `tier2/record.py` |
| Explicit `.env` path (security fix) | `tier2/judge.py` |
| 4,039 real Claude Haiku judgements, $1.17 | `data/llm_cache/tier2_judgements.jsonl` |
| +12 tests (148 pass, 0 skipped) | `tests/test_tier1.py`, `tests/test_tier2.py` |

## Key numbers

- 5-seed Tier 0+1 threat (held-out / paraphrase / adversarial): recall 0.44±0.14 /
  0.58±0.01 / 0.44±0.08; precision 1.00±0.00 / 0.86±0.30 / 0.87±0.23.
- Screening at 95% calibration recall routes about 97% of calls; $0.32 per 1k calls ≈ $32/day at 100k.
- Tier 0+1+2 threat recall 1.00 on all three splits (CI lower bounds 0.80 / 0.87 / 0.86);
  precision 0.94 / 0.84 / 0.83; veiled threats 16/16; human review 0%.
- Clean Docker build + run: **48.1 s**.

## Open decisions for the owner

1. Does "persistent contact after an opt-out" also count as THREAT_COERCION? (All 11 LLM
   "false positives" are this.)
2. Screening target: 95% (≈ $32/day) vs 80% (≈ $15/day, about 46% of calls).
