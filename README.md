# VoiceGuard: Safety & Invariant Verification for AI Voice Agents

> Yubi Engineering Campus Challenge, **Problem 4: AI Voice Agent Safety & Invariant Verification**

VoiceGuard audits transcripts from AI voice agents (lending, collections, KYC and
wealth-advisory calls in India) against a versioned policy pack. Every call gets exactly one
verdict: `PASS`, `FAIL`, `NEEDS_REVIEW` or `UNVERIFIED`. Each verdict carries evidence that
points to specific turns, and says where it came from (`rule`, `classifier`, `llm_live`,
`llm_cache` or `llm_mock`).

The design is **fail-closed**. If a call can't be checked because of bad input, an internal
error or a timeout, it becomes `UNVERIFIED`. It is never silently counted as `PASS`.

Repository: https://github.com/bhuvanmopidi/yubi-challenge-voiceguard

### In 30 seconds

```bash
docker build -t voiceguard . && docker run --rm voiceguard          # about 20 s, no API key needed
docker run --rm -v "$PWD/calls:/in" -v "$PWD/out:/app/out" voiceguard \
  voiceguard run --input /in                                         # your own files or folder
```

- **Input it accepts:** JSONL / JSON / plain-text `Agent: … Customer: …` transcripts, or a
  directory of them. Common field names from other platforms (`role`/`content`,
  `user`/`assistant`, `start_time`, …) are mapped ([docs/INPUT_FORMAT.md](docs/INPUT_FORMAT.md)).
- **Never crashes, never fakes a PASS:** an unreadable record → `UNVERIFIED` with reasons. A
  call with one bad fact (e.g. a timestamp without a timezone) is still audited: only the rules
  that need that fact are `unverifiable`, so a threat in it is still a `FAIL` with evidence.
- **Rules are data:** a new rule, ID type, use case, calling window or LLM-routing threshold
  is a YAML edit, validated at startup ([docs/POLICIES.md](docs/POLICIES.md)).
- **Three tiers:** deterministic checks + checksums → calibrated classifier → Claude judge only
  for the uncertain ~70% of calls, with every quote checked against the transcript.
- **Honest numbers:** held-out, paraphrased and adversarial sets the models never saw, with
  template-grouped confidence intervals (below).

---

## Results at a glance

THREAT_COERCION on the frozen evaluation sets (seed 2026, ×1, never used for training or
tuning), as tp / fp / fn. 95% CIs are **grouped by template** (cluster bootstrap, made
conservative with Wilson on the template count). The held-out set has only 4 threat
templates, so the intervals are honestly wide. Full report:
[docs/benchmark_report.html](docs/benchmark_report.html). **Read the two tables separately:**

**A. Degraded offline mode: Tier 0+1 only.** This is what you get on *unseen data with no
API key* (the LLM mock abstains):

| Split | tp / fp / fn | Recall [95% CI] | Precision |
|---|---|---|---|
| held-out wording | 7 / 0 / 8 | 0.47 [0.00, 1.00] | 1.00 |
| LLM paraphrases | 14 / 0 / 12 | 0.54 [0.00, 1.00] | 1.00 |
| adversarial | 6 / 0 / 18 | 0.25 [0.05, 0.65] | 1.00 |

5-seed mean ± std of Tier 0+1 threat recall: 0.44 ± 0.14 / 0.58 ± 0.01 / 0.44 ± 0.08 (docs/TIER1.md §7).

**B. With recorded Tier 2: real Claude Haiku judgements, replayed from a cache.**

| Split | tp / fp / fn | Recall [95% CI] | Precision strict / harassment-inclusive¹ |
|---|---|---|---|
| held-out wording | 15 / 0 / 0 | 1.00 [0.51, 1.00] | 1.00 / 1.00 |
| LLM paraphrases | 26 / 2 / 0 | 1.00 [0.51, 1.00] | 0.93 / 1.00 |
| adversarial | 24 / 3 / 0 | 1.00 [0.68, 1.00] | 0.89 / 1.00 |
| veiled threats (held-out + adversarial) | 16 / – / 0 | 1.00 | – |

¹ All B-table false positives are "we'll keep calling until it's settled" said right after
an opt-out. The frozen labels call that only an opt-out violation; RBI also bans persistent
harassing contact. It's a known labelling ambiguity (docs/POLICIES.md); labels were not
changed.

**What "recorded Tier 2" means (not a lookup table):** `data/llm_cache/` is a **recorded API
replay**. Each entry is a real Claude response to a prompt, keyed only by a **content hash**
(model + prompt version + system prompt + redacted transcript + rules asked). It never uses
call IDs. Any unseen or edited call misses the cache (proved by
`test_unseen_calls_never_hit_the_cache`) and falls back to table A, or to a live call with
`VOICEGUARD_TIER2=live`.

**Cost:** risk-based routing (collections screened at 95% calibration recall, KYC and wealth
at 80%) sends **72% of calls** to the LLM. That's **about $0.20 per 1,000 calls ≈ $20/day at
100k calls/day**. Recording all judgements in this repo cost $1.57 in total.

**Speed:** 336 calls/s offline and 275 with recorded Tier 2, per core (benchmark run;
laptop timings vary up to 2× between runs); real-time per-turn decision p50 7 ms / p99 14 ms;
recorded Claude API latency p50 1.63 s / p95 2.80 s. 100k-call stress test: 202 calls/s with store writes,
270 MB peak (docs/ARCHITECTURE.md).

**See it:** [docs/replay.html](docs/replay.html) replays violating calls turn by turn,
showing where a live call would be stopped (open it in any browser, no network needed).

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

**Timing (measured 2026-12-05, clean room):** all Docker images and build cache pruned, fresh
`git clone`, then the one command above: **88–118 s clean build+run over five runs on a
~2 MB/s link, mostly download time; well under the 3-minute limit** (faster on a faster
connection; the slowest run spent 20 s pulling the base image and 48 s in `pip install`). The
default run also completes with `--network none`. In-container `pytest`: all tests pass. The Tier 1 model is committed and
sha256-pinned, not trained during the build.

The default container command is `voiceguard demo`. It:

1. audits the hand-written samples: valid calls, degraded / aliased records (bad metadata →
   only the affected rules `unverifiable`), a plain-text transcript, and 8 unreadable records
   → `UNVERIFIED`;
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

### Continuous auditing (streaming mode)

Verdicts are emitted one per call **as each call arrives**, each line flushed immediately.
Stdout carries only verdict JSON lines; the summary goes to stderr.

```bash
cat data/samples/calls.jsonl | docker run --rm -i voiceguard voiceguard stream   # stdin
uv run voiceguard stream --follow /var/log/calls.jsonl                          # tail a growing file
```

It uses the same parser, engine, duplicate handling and fail-closed rules as batch mode
(tested: stream and batch give byte-identical verdicts). No broker is needed; a Kafka or
Kinesis consumer would feed `voiceguard.stream.audit_stream` the same way.

### Durable store: never audit the same call twice

`run` and `stream` keep `out/verdict_store.sqlite` with PRIMARY KEY (content sha256,
policy_version). Re-sending the same content under the same policy reuses the stored verdict
(`store_hits` in the summary). Any change to the content, rules, word lists or models gives
a new key and a fresh audit. Use `--no-store` to disable it.

### Benchmark report and replay demo

```bash
uv run voiceguard bench --out out/bench --publish docs/benchmark_report.html   # ~35 s
uv run voiceguard replay --out docs/replay.html
```

### Other production behaviour (configured in `policy/packs/v1.yaml`)

- **Risk-based LLM routing:** `tier2_screening.by_use_case` (collections 0.95, others 0.80).
- **PASS sampling audit:** `qa_sampling.pass_sample_rate` (default 1%). A deterministic,
  content-seeded sample of PASS verdicts goes to `NEEDS_REVIEW` (`SYS.QA_PASS_SAMPLE`), so
  humans can estimate the false-negative rate (Wilson CI; docs/TIER2.md §12).
- **Regulation references:** every rule has a `source:` citation, copied into each finding
  as `regulation_ref`.
- **Provider-agnostic LLM judge:** `tier2/backends.py` (`JudgeBackend`). Swapping in OpenAI
  or a self-hosted model is described in docs/TIER2.md §11.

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
| P5 | Risk-based routing, streaming mode, PASS sampling audit, regulation refs, provider-agnostic judge, roadmap ([docs/ROADMAP.md](docs/ROADMAP.md)) | ✅ done |
| P6 | Durable store, #21 fix (word-list hits → judge), benchmark report, replay demo, SUBMISSION.md | ✅ done |
| P7 | LLM confirms human-escalation requests (ADR-041): HUMAN_ESCALATION precision 0.62 → 1.00 on paraphrases, recall unchanged | ✅ done |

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
- The Docker base images are pinned **by sha256 digest**: `python:3.12.15-slim-bookworm` (a multi-arch
  manifest list: amd64 and arm64).
- Direct dependencies are pinned with `==` in `pyproject.toml`. Every transitive dependency is
  pinned with hashes in `uv.lock`. The image installs `requirements.lock` (exported from
  `uv.lock` by `make lock`) with `pip install --no-deps --require-hashes`, so a changed or
  unpinned wheel fails the build. A test keeps the two lockfiles identical.
- Runs are deterministic. There is no network access at runtime and all randomness is seeded.
