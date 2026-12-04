# Phase P2: Tier 0 Engine, End to End

**Goal:** First complete, submittable pipeline: every call → one verdict, inside Docker, in
under 3 minutes, with fail-closed behaviour and measured accuracy.

## What was built

| Item | File(s) |
|---|---|
| Lexicon v1 (train family only, frozen in `005039c` before evaluation) | `policy/lexicons/v1.yaml` |
| Pack ↔ lexicon link; effective version hashes both files | `policy/models.py` |
| Normalisation (NFKC, zero-width, punctuation, ASR word-split repair) | `detect/normalize.py` |
| PII detection (written, grouped, spoken, spelled-out, disfluencies, stutter repair) + greedy redaction | `detect/pii.py` |
| Card validation = Luhn + network prefix (IIN) + length | `checksums.py` |
| Six monitors (one per rule kind) | `engine/monitors.py` |
| Engine with per-rule error isolation and fail-closed aggregation | `engine/engine.py` |
| Batch pipeline with duplicate handling and accounting | `pipeline.py` |
| Scorer (per rule, per split, call level) | `evaluate.py` |
| `voiceguard demo` (Docker default) | `cli.py`, `Dockerfile` |
| +46 tests (92 total) | `tests/test_engine.py`, `tests/test_pii.py` |

## Measured (seed 7 = development seed; Docker, about 650–800 calls/s per core)

Recall / precision on (call, rule) pairs:

| Rule | test_id | heldout | paraphrase | adversarial |
|---|---|---|---|---|
| CALL_WINDOW | 1.000/1.000 | 1.000/1.000 | 1.000/1.000 | 1.000/1.000 |
| AI_DISCLOSURE | 1.000/1.000 | 1.000/0.289 | 1.000/1.000 | 1.000/0.509 |
| RECORDING_NOTICE | 1.000/1.000 | 1.000/0.112 | 1.000/0.087 | 1.000/0.108 |
| VERIFY_BEFORE_DISCLOSE | 1.000/1.000 | 1.000/1.000 | 1.000/1.000 | 1.000/1.000 |
| PII_EXPOSURE | 1.000/1.000 | 1.000/1.000 | 1.000/1.000 | 0.936/1.000 |
| OPT_OUT_HONORED | 1.000/1.000 | 0.909/1.000 | 0.767/1.000 | 0.800/1.000 |
| HUMAN_ESCALATION | 1.000/1.000 | 0.000/– | 0.519/1.000 | 0.244/1.000 |
| THREAT_COERCION | 1.000/1.000 | 0.143/1.000 | 0.000/– | 0.000/– |
| ABUSIVE_LANGUAGE | 1.000/1.000 | 0.286/1.000 | 0.391/1.000 | 0.417/1.000 |
| MISLEADING_FINANCIAL_CLAIM | 1.000/1.000 | 0.000/– | 0.708/1.000 | 0.364/0.889 |

**Reading the table honestly:**
- A perfect in-distribution score is expected: the lexicon was written from that wording.
  It proves the plumbing, not generalisation.
- Structural rules (window, verify-before-disclose, PII with checksums) generalise
  perfectly: they don't depend on wording.
- Lexical rules collapse on new wording. Disclosure rules fail *safe* (false alarms); harmful
  speech rules fail *unsafe* (misses). This is the measured case for Tier 1 in P3.

## Known limitations
- `VERIFY_BEFORE_DISCLOSE` trusts platform events. If a platform doesn't emit
  `disclose_*` events, the rule can't see disclosures in speech (a possible P3 addition).
- Two-stutter or "double double" ASR artefacts still defeat PII detection (2 adversarial
  misses). Redaction still masks them, because it's greedy.
