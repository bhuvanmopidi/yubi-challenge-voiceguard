# Phase P1: Policy Catalogue & Synthetic Evaluation Data

**Goal:** Define *what* we check (10 rules as data) and build a labelled, leakage-controlled
dataset to measure detectors against, before writing any detectors.

## What was built

| Item | File(s) | Purpose |
|---|---|---|
| Policy pack | `policy/packs/v1.yaml`, `policy/models.py` | 10 rules in 6 kinds; typed, strict loading; content-hashed version |
| Checksums | `checksums.py` | Verhoeff/Luhn/PAN validators + generators (shared with the P2 detector) |
| Template banks | `synth/banks/{train,heldout,paraphrase_llm}.yaml` | 36 conversation slots × 3 independent phrasing families |
| Generator | `synth/{context,builder,scenarios,dataset}.py` | Scripted scenarios for collections, KYC and wealth; labels by construction |
| Mutators | `synth/mutators.py` | 5 label-preserving voice/ASR-realistic attacks |
| CLI | `voiceguard generate` | 6 splits, about 5,000 calls in about 1.5 s, manifest with sha256 |
| Tests | `tests/test_synth.py`, `tests/test_checksums.py` | +24 tests (46 total) |
| Docs | `docs/POLICIES.md`, `docs/DATASET.md`, ADR-007…011 | |

## Invariants proven by tests

- Every generated call passes the input contract (all 6 splits).
- Label evidence points at real turns of the correct speaker.
- The calling-window label matches an independent recomputation from metadata.
- **Label completeness:** every agent turn containing a checksum-valid identifier is labelled.
- No template is shared across families; held-out vs train word overlap is at most 0.5.
- Same seed gives identical output; growing a split doesn't change earlier calls.
- Mutators keep turn ids, speakers, events and the call instant unchanged.
- Verhoeff catches every single-digit error and every adjacent swap.

## Known limitations

See docs/DATASET.md §7. Scripted calls are cleaner than real ones, so synthetic scores are an
upper bound. Some rules have few positives per test split, so confidence intervals will be
wide unless `--scale` is raised.
