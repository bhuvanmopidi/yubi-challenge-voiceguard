# Phase P0: Foundation

**Goal:** A reproducible, runnable skeleton with a strict input contract, so every later phase
plugs into a stable base and there is always a submittable commit.

## What was built

| Item | File(s) | Purpose |
|---|---|---|
| Pinned packaging | `pyproject.toml`, `uv.lock`, `.python-version` | Exact pins + hashed lockfile → reproducible installs |
| Container | `Dockerfile`, `.dockerignore` | Base images pinned by sha256; `uv sync --frozen`; non-root user |
| Entry points | `Makefile`, `voiceguard` CLI | `make run` = build + run end to end; `make test-docker` |
| Input contract | `src/voiceguard/schemas.py`, `docs/INPUT_FORMAT.md`, `docs/schema/call.schema.json` | What a call looks like; what gets rejected |
| Output contract | `schemas.py` (`CallVerdict`, `Finding`, `Evidence`, `VerdictSource`) | 4-state verdict + per-finding source (`rule`/`classifier`/`llm_live`/`llm_cache`/`llm_mock`/`system`) |
| Ingest | `src/voiceguard/ingest.py` | Read JSONL/JSON → `IngestOk` or `IngestError`; never raises on content |
| Samples | `data/samples/calls.jsonl`, `malformed.jsonl` | 4 realistic calls (incl. Hinglish, UTC timestamp, violations) + 8 broken records |
| Tests | `tests/test_ingest.py` | 22 tests: unit, edge-case, property-based (Hypothesis), schema-drift |

## Invariants proven by tests

1. Every non-blank input line gives exactly one result (property test on random bytes).
2. `validate_record` never raises for any JSON value (property test plus hostile-input tests).
3. The content hash doesn't depend on key order (property test).
4. The published JSON Schema equals the code's schema.

## Known limitations (to address later)

- Errors from cross-field validators show up at `<root>` rather than at the exact field.
- `make run` currently only validates. Verdicts for *valid* calls start in P2, once the
  policy engine exists. Until then, valid calls are counted but deliberately **not** marked
  `PASS`, because with no rules loaded we have checked nothing.
- The Docker build was not run on the development machine (Docker isn't installed there). It
  must be verified on a machine that has Docker before the freeze.
