# Phase P3: Tier 1 Calibrated Classifier

**Goal:** Lift recall on soft rules (headline: held-out and adversarial threat recall)
fully offline, with uncertain cases routed to human review, and the review cost made visible.

## What was built

| Item | File(s) |
|---|---|
| 2 new train-side template families (formal; colloquial/Hinglish), leakage-guarded | `synth/banks/train_b.yaml`, `train_c.yaml` |
| Turn-level slot labels from the generator (training labels by construction) | `synth/builder.py`, `scenarios.py` |
| Vendored embedding model + sha256 manifest; dependency-light encoder | `models/potion-base-8M/`, `tier1/embed.py` |
| Model bake-off (leave-one-family-out, train side only) | `scripts/bakeoff.py` |
| Classifier: char-TF-IDF ‖ embedding → LR per head; Platt; cross-family conformal bands (α/β/ρ) | `tier1/classifier.py` |
| Per-call scorer shared by monitors; fail-closed when unavailable | `tier1/scorer.py` |
| Monitors: lexicon ∪ classifier; semantic review band → NEEDS_REVIEW | `engine/monitors.py` |
| `voiceguard train`; training runs in the Docker build | `tier1/train.py`, `Dockerfile` |
| Demo prints review rate and lexical-vs-Tier-1 recall | `cli.py`, `evaluate.py` |
| +19 tests (111 total), Hypothesis derandomised | `tests/test_tier1.py`, `tests/conftest.py` |

## Headline (fresh seed 2026, 1800 calls/split; full table in docs/TIER1.md §4)

| THREAT_COERCION | recall before → after | caught incl. review | review rate |
|---|---|---|---|
| held-out | 0.30 → 0.30 | 0.61 | 9.6% |
| paraphrase | 0.00 → 0.78 | 0.78 | 0.0% |
| adversarial | 0.11 → 0.41 | 0.59 | 5.7% |

Big wins elsewhere: misleading claim 0.00 → 1.00 (held-out), human escalation 0.00 → 0.93
(held-out), abuse 0.37 → 1.00 (paraphrase). Abuse on held-out is unchanged (Hinglish).

## Docker

Clean build + run: **128 s** (base-image pulls ~30 s, deps ~40 s, training ~22 s, demo ~20 s).
Image 823 MB (was 1.22 GB before `UV_NO_CACHE=1`).

## Known limitations → next steps

- Veiled and Hinglish threats remain mostly undetected by Tier 1 → the Tier 2 LLM judge on
  review-band calls (P4).
- Held-out effective sample size is the number of templates. One template caused all 47
  held-out threat false positives → P6 confidence intervals clustered by template.
