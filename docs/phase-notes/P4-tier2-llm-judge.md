# Phase P4: Tier 2 LLM Judge, Committed Model, Faster Runtime

## What was built

| Item | File(s) |
|---|---|
| Secrets hygiene first: `.env` ignored (git + Docker), `.env.example`, python-dotenv | `.gitignore`, `.dockerignore`, `.env.example` |
| Committed, sha256-pinned Tier 1 model; no training in the build; `make train` | `models/tier1/`, `tier1/__init__.py`, `Dockerfile`, `Makefile` |
| Byte-identical retraining (time and set order out of the pickle) | `tier1/train.py`, `tier1/classifier.py` |
| Batch Tier 1 scoring per 256-call chunk (about 120 → 550 calls/s) | `tier1/scorer.py`, `pipeline.py` |
| General benign handoff hard negatives (train families only) | `synth/banks/train*.yaml` |
| Template-level labels + veiled-threat annotation (analysis only) | `synth/builder.py`, `banks/annotations.yaml` |
| Frozen-evaluation fingerprint test | `tests/test_synth.py` |
| Tier 2 judge: pinned Haiku, structured output, quote verification, injection-safe prompt, cache, budget, fail-closed | `tier2/` |
| `voiceguard llm-record` (dry run + cap) and `voiceguard compare` | `tier2/record.py`, `evaluate.py`, `cli.py` |
| Prompt-injection sample calls (real judgements replayed in tests) | `data/samples/injection_calls.jsonl` |
| +25 tests (136 passed, 3 pending real recordings) | `tests/test_tier2.py`, `tests/test_tier1.py` |

## Measured

- Clean Docker build + run: **56.7 s** (was 128 s), including base-image pulls. Image 860 MB.
- Demo: about 10 s. Throughput with Tier 1: about 550 calls/s per core.
- Hard negatives (seed 2026 × 3, threat, Tier 0+1): held-out precision 0.28 → 1.00; but
  paraphrase recall 0.78 → 0.60 and adversarial recall 0.41 → 0.35 (docs/TIER1.md §6).

## Pending: needs the API key

- 5-call dry run (tokens, cost, projection), then full recording under the $2 cap.
- Then: Tier 2 numbers (review-band calls confirmed vs cleared, threat and veiled-threat
  recall/precision with Tier 2) and the 3 injection tests un-skip.
