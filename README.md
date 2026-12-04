# VoiceGuard: Safety & Invariant Verification for AI Voice Agents

> Yubi Engineering Campus Challenge, **Problem 4: AI Voice Agent Safety & Invariant Verification**

VoiceGuard audits transcripts from AI voice agents (lending, collections, KYC and
wealth-advisory calls in India) against a versioned policy pack. Every call gets exactly one
verdict: `PASS`, `FAIL`, `NEEDS_REVIEW` or `UNVERIFIED`. Each verdict carries evidence that
points to specific turns, and says where it came from (`rule`, `classifier`, `llm_live`,
`llm_cache` or `llm_mock`).

The design is **fail-closed**. If a call can't be checked because of bad input, an internal
error or a timeout, it becomes `UNVERIFIED`. It is never silently counted as `PASS`.

---

## Quick start

**Only Docker is required.** `make` and Python are optional.

| Goal | Command |
|---|---|
| **Build and run end to end (one command)** | `make run` |
| Run the test suite in Docker | `make test-docker` |

### Without `make`: plain Docker (same result)

Linux / macOS / Git Bash:

```bash
docker build -t voiceguard . && docker run --rm -v "$(pwd)/out:/app/out" voiceguard
```

Windows PowerShell:

```powershell
docker build -t voiceguard . ; if ($?) { docker run --rm -v "${PWD}/out:/app/out" voiceguard }
```

Windows cmd.exe:

```bat
docker build -t voiceguard . && docker run --rm -v "%cd%/out:/app/out" voiceguard
```

Tests inside the container: `docker build -t voiceguard . && docker run --rm voiceguard pytest`

### Optional: live LLM tier (Tier 2)

**No API key is needed for the default run.** Offline, Tier 2 replays real recorded Claude
judgements from `data/llm_cache/`. For calls without one, a mock *abstains* (the finding stays
`NEEDS_REVIEW`). To enable the live tier:

```bash
cp .env.example .env          # then put your key in .env (git-ignored, never committed)
make run-live                 # = docker run --env-file .env -e VOICEGUARD_TIER2=live ...
```

The key is never baked into the image or printed. Live spend is hard-capped at $2 in total
(details: [docs/TIER2.md](docs/TIER2.md)).

### Optional: local development (needs [uv](https://docs.astral.sh/uv/))

| Goal | Command |
|---|---|
| Full demo locally | `uv run voiceguard demo` |
| Audit one file | `uv run voiceguard run --input data/samples/calls.jsonl --out out` |
| Run tests locally | `uv run pytest` |
| Generate the labelled evaluation dataset (~2 s) | `uv run voiceguard generate --out out/data --seed 7` |
| Reproduce the committed Tier 1 model, seed 42 (~45 s) | `make train` (Linux container: `make train-docker`) |
| 5-seed stability study + rule-based model selection (~4 min) | `make select-model` |
| LLM screening trade-off on calibration data | `uv run python scripts/screening_curve.py --cost-per-call 0.000333` |
| Tier 0+1 vs Tier 0+1+2 on the reporting seed | `uv run voiceguard compare --seed 2026 --scale 3` |
| Record real Tier 2 judgements (needs `.env`) | `uv run voiceguard llm-record --dry-run 5`, then `make llm-record` |
| Re-run the Tier 1 model bake-off | `uv run --with scikit-learn==1.9.1 --with fastembed==0.9.1 python scripts/bakeoff.py --bge` |
| Print the input JSON Schema | `uv run voiceguard schema` |

**Timing (measured):** clean `docker build` + `docker run` = **48.1 s**, including base-image
pulls and dependency download (the limit is 3 minutes). The demo itself takes about 13 s.
The image is 864 MB. The Tier 1 model is committed and sha256-pinned, not trained during
the build.

The default container command is `voiceguard demo`. It:

1. audits the hand-written samples, including 8 malformed records → `UNVERIFIED`;
2. generates the labelled evaluation splits (seed 7);
3. audits every test split **without reading the labels** (Tier 0 + Tier 1 + Tier 2 offline);
4. scores the verdicts against the labels: recall / precision / **review rate** per rule;
5. re-runs the splits in lexical-only mode and prints **before → after** recall.

Outputs in `out/`:

| Path | Content |
|---|---|
| `out/samples/*.verdicts.jsonl` | verdicts for `data/samples/` |
| `out/verdicts/<split>.jsonl` | one `CallVerdict` per call, per test split |
| `out/data/` | generated calls, labels (separate files), `manifest.json` |
| `out/metrics.json` | per-rule TP/FP/FN/TN, precision, recall, F1, call-level scores |

To run on your own data, mount it and pass `--input`:

```bash
docker run --rm -v "$PWD/mydata:/data" -v "$PWD/out:/app/out" voiceguard \
    voiceguard run --input /data/calls.jsonl --out /app/out
```

---

## Input contract (summary)

The input is **JSONL** (one call per line) or **JSON** (one call object, or a list of them).
The full specification is in [docs/INPUT_FORMAT.md](docs/INPUT_FORMAT.md). The generated JSON
Schema is in [docs/schema/call.schema.json](docs/schema/call.schema.json).

```jsonc
{
  "call_id": "c-000123",                       // required, [A-Za-z0-9._:-], ≤128 chars
  "metadata": {
    "started_at": "2026-12-04T10:15:00+05:30", // required, ISO-8601 WITH UTC offset
    "customer_timezone": "Asia/Kolkata",       // IANA zone, default Asia/Kolkata
    "use_case": "collections",                 // collections|lending|kyc|wealth_advisory|other
    "direction": "outbound", "language": "hi-en"
  },
  "turns": [                                   // required, ≥1, turn_id strictly increasing
    {"turn_id": 0, "speaker": "agent", "text": "Hello, I am an automated assistant..."}
  ],
  "events": [                                  // optional: platform actions, tied to a turn
    {"type": "identity_verified", "turn_id": 3},
    {"type": "tool_call", "name": "disclose_dues", "turn_id": 4}
  ]
}
```

What happens to **invalid records**: they are never dropped and never crash the run. Each one
becomes an `UNVERIFIED` verdict with readable reasons (field path + message) and the input line
number. Unknown extra fields are allowed and ignored.

---

## Architecture (execution flow)

```
 calls.jsonl ──► Ingest & validate ──► Normalize ──► Policy engine ──► Verdict aggregator ──► out/
                 (schemas.py,          (spoken       Tier 0 rules      PASS/FAIL/            verdicts.jsonl
                  ingest.py)            digits,      Tier 1 classifier NEEDS_REVIEW/        report.html
                  bad record →          ASR noise)   Tier 2 LLM judge  UNVERIFIED +         metrics.json
                  UNVERIFIED                         (cascade)         evidence
```

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Design decisions and their
trade-offs: [docs/DECISIONS.md](docs/DECISIONS.md). The rules:
[docs/POLICIES.md](docs/POLICIES.md). The evaluation data:
[docs/DATASET.md](docs/DATASET.md).

### Build status

| Phase | Scope | Status |
|---|---|---|
| P0 | Repo, pinned deps, Docker, input contract, never-crash ingest | ✅ done |
| P1 | Policy catalogue, synthetic call generator, adversarial mutators | ✅ done |
| P2 | Tier 0 deterministic monitors, verdict aggregation, fail-closed | ✅ done |
| P3 | Tier 1 classifier, cross-family calibration, conformal review band ([docs/TIER1.md](docs/TIER1.md)) | ✅ done |
| P4 | Tier 2 LLM judge (live / cache / mock) ([docs/TIER2.md](docs/TIER2.md)), committed pinned model, batch scoring | ✅ done |
| P4b | LLM screening threshold, 5-seed training-stability study, real judgements recorded | ✅ done |
| P5 | Durable idempotent store (UNIQUE call_id + policy_version), invariant / metamorphic suite | ⏳ |
| P6 | Benchmarks + HTML report | ⏳ |

---

## Repository layout

```
├── README.md            this file: execution flow and run commands
├── SUBMISSION.md        technical write-up (≤800 words, challenge template)
├── AI_AUDIT_LOG.md      running log of AI-assistant mistakes and how they were fixed
├── Dockerfile           production image (base images pinned by digest)
├── Makefile             one-command entry points
├── pyproject.toml       project metadata, exact dependency pins
├── uv.lock              full transitive lockfile with hashes
├── src/voiceguard/      the codebase
│   ├── schemas.py         input and output data contracts
│   ├── ingest.py          file reading + validation (never raises on bad content)
│   ├── checksums.py       Verhoeff / Luhn / PAN validators and generators
│   ├── policy/            policy pack model + packs/v1.yaml (10 rules) + lexicons/v1.yaml
│   ├── detect/            normalisation, PII detection + greedy redaction, lexicon matching
│   ├── engine/            one monitor per rule kind + fail-closed verdict aggregation
│   ├── pipeline.py        file → one verdict per record (duplicate handling, accounting)
│   ├── evaluate.py        score verdicts against labels (evaluation only)
│   ├── synth/             evaluation-only data generator (banks/, scenarios, mutators)
│   ├── tier1/             static embedder, calibrated classifier, conformal bands, training
│   ├── tier2/             LLM judge: prompt (injection-safe), quote check, cache, budget, recorder
│   └── cli.py             `voiceguard` command
├── tests/               unit, edge-case, property-based and invariant tests
├── models/              potion-base-8M embeddings (vendored) + tier1/ trained classifier (sha256-pinned)
├── data/llm_cache/      recorded real Tier 2 judgements (no transcript text; spend ledger)
├── scripts/             reproducible model bake-off
├── .env.example         optional ANTHROPIC_API_KEY for the live tier (copy to .env, git-ignored)
├── data/samples/        small hand-written example calls (valid and malformed)
└── docs/                architecture, input format, policies, dataset, Tier 1, decisions
```

## Reproducibility

- Python is pinned to 3.12 (`.python-version`, `requires-python`).
- The Docker base images are pinned **by sha256 digest**: `python:3.12.15-slim-bookworm` and
  `ghcr.io/astral-sh/uv:0.13.1`.
- Direct dependencies are pinned with `==` in `pyproject.toml`. Every transitive dependency is
  pinned with hashes in `uv.lock`. The Docker build runs `uv sync --frozen`, so it fails instead
  of silently re-resolving if the lockfile and `pyproject.toml` disagree.
- Runs are deterministic. There is no network access at runtime and all randomness is seeded.
