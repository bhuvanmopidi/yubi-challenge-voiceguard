# Architecture

> Living document, updated at the end of every phase. Sections marked *(planned)* are not
> built yet.

## 1. Problem in one paragraph

An AI voice agent makes about 100,000 calls a day (collections, lending, KYC, wealth advice).
Each call must follow regulation and company policy: calling hours, identity checks before
sharing account data, no threats, no "guaranteed returns", disclosing that the caller is an AI,
honouring "stop calling" and "let me talk to a human", and not leaking Aadhaar, PAN or card
numbers. We must check **every** call, explain **why** it failed, say **how sure** we are, and
never claim a call is safe when we didn't actually check it.

## 2. Components and data flow

```
            ┌──────────────────────────────────────────────────────────────────┐
 input ───► │ 1. Ingest & validate  (ingest.py, schemas.py)          [P0 ✅]   │
 .jsonl     │    bytes → JSON → Call   |  any failure → IngestError            │
            └───────────────┬──────────────────────────────┬───────────────────┘
                            │ IngestOk(call, sha256)       │ IngestError(reasons)
                            ▼                              ▼
            ┌───────────────────────────────┐   UNVERIFIED verdict (fail-closed)
            │ 2. Normalize        (planned) │
            │    spoken digits, Hinglish,   │
            │    ASR filler                 │
            └───────────────┬───────────────┘
                            ▼
            ┌───────────────────────────────────────────────┐
            │ 3. Policy engine                  (planned)   │
            │    Tier 0  deterministic monitors (exact)     │
            │    Tier 1  calibrated classifier              │
            │    Tier 2  LLM judge (live / cache / mock)    │
            │    cascade router: who escalates to Tier 2    │
            └───────────────┬───────────────────────────────┘
                            ▼
            ┌───────────────────────────────────────────────┐
            │ 4. Verdict aggregator + idempotent store      │
            │    UNIQUE(call_id, policy_version)  (planned) │
            └───────────────┬───────────────────────────────┘
                            ▼
                 verdicts.jsonl · metrics.json · report.html
```

## 3. Module map (current)

| Module | Responsibility | Depends on |
|---|---|---|
| `schemas.py` | Pydantic models for input (`Call`, `Turn`, `Event`, `CallMetadata`) and output (`CallVerdict`, `Finding`, `Evidence`) | pydantic, zoneinfo |
| `ingest.py` | Read `.jsonl` or `.json`, parse, validate, hash; **never raises** on content | schemas |
| `checksums.py` | Verhoeff (Aadhaar), Luhn (cards), PAN format; identifier generators | stdlib |
| `policy/` | Typed, versioned policy pack loaded from YAML (`packs/v1.yaml`); `effective_version` = version + content hash | schemas, pyyaml |
| `synth/` | **Evaluation only.** Synthetic call generator with ground-truth labels, three template families, adversarial mutators | checksums, (policy ids) |
| `detect/normalize.py` | NFKC, zero-width removal, lowercase, punctuation → space, repair of ASR-split words against lexicon vocabulary | stdlib |
| `detect/pii.py` | Identifier runs from written / grouped / spoken digits; checksum + IIN validation; stutter repair (→ uncertain); **greedy** redaction | checksums |
| `detect/lexicon.py` | Compiles `lexicons/v1.yaml` (statements, triggers, semantic baseline) | normalize |
| `engine/monitors.py` | One monitor per rule kind; returns findings with redacted evidence | detect, policy |
| `engine/engine.py` | Runs applicable monitors, isolates monitor errors, aggregates the verdict | monitors |
| `pipeline.py` | File → one verdict per record; duplicate handling; run summary | engine, ingest |
| `evaluate.py` | Scores verdicts against label files (evaluation only) | – |
| `tier1/embed.py` | Vendored static embedding model (potion-base-8M); sha256-verified at load | tokenizers, safetensors |
| `tier1/classifier.py` | char-TF-IDF ‖ embedding → logistic regression per head; Platt; cross-family conformal bands | scikit-learn |
| `tier1/scorer.py` | Per-call scoring shared by monitors; raises (fail-closed) if the model is unavailable | classifier |
| `tier1/train.py` | `voiceguard train`: seeded training at Docker build time | synth, classifier |
| `cli.py` | `voiceguard run` / `demo` / `train` / `generate` / `schema` | all |

Dependencies point one way: `cli → pipeline → engine → detect/policy → schemas`. `synth` is a separate branch
that the audit engine **never imports**, so production code cannot see labels.

```
schemas ◄── ingest ◄── (engine, P2) ◄── cli
   ▲                        │               │
   └────── policy ◄─────────┘               │
checksums ◄── synth (evaluation only) ◄─────┘
```

## 4. Verdict semantics

| Status | Meaning | Who acts |
|---|---|---|
| `PASS` | every applicable rule ran and found nothing | nobody |
| `FAIL` | at least one violation, with evidence (turn, span, rule) | compliance team |
| `NEEDS_REVIEW` | a model was unsure (inside its uncertainty band) | human reviewer |
| `UNVERIFIED` | we could not check the call (bad input, crash, timeout) | platform team |

Every finding carries a `source`: `rule`, `classifier`, `llm_live`, `llm_cache`, `llm_mock`
or `system`. A reader can always tell a proof (`rule`) from an estimate (models).

## 5. Guarantees so far (P0–P2)

1. **Total ingest:** each non-blank input record produces exactly one result (`IngestOk` or
   `IngestError`). This is checked by a property-based test on random bytes.
2. **Never crash on content:** malformed JSON, oversized numbers, deep nesting, non-UTF-8,
   wrong types and missing files all become errors, not exceptions.
3. **Stable content hash:** the same logical record (in any key order) gets the same
   `input_sha256`. This will back idempotency and caching later.
4. **Schema/doc parity:** the published JSON Schema always matches the code (enforced by a test).
5. **Labels can't leak into the audit:** labels are written to separate files, and the
   engine never imports `synth`.
6. **Ground-truth integrity (P1):** every generated call passes the input contract. Label
   evidence points at real turns of the right speaker. The calling-window label is
   recomputed independently in tests. Every agent turn with a checksum-valid identifier is
   labelled (label completeness).
7. **No template leakage (P1):** families are disjoint, with a word-overlap ceiling of 0.5
   (Jaccard) between held-out and train templates.
8. **Verdict for every record (P2):** `records_in == verdicts_out + duplicates_skipped`,
   property-tested on fuzzed bytes. Duplicates with the same content are skipped
   idempotently; same `call_id` with different content → `UNVERIFIED`.
9. **Fail-closed aggregation (P2):** `PASS` ⇔ no findings and no rule errored
   (property-tested). A crashing monitor → that rule is `error` in `rule_coverage`, and the
   call is `UNVERIFIED` (or `FAIL` if another rule found a real violation).
10. **No raw identifiers in output (P2):** evidence excerpts are redacted *before* they are
    cut; no 8+ digit run survives (tested on in-distribution, held-out and adversarial data).
11. **Determinism (P2):** the same input gives byte-identical verdict files, across runs and
    across OSes (Windows host = Linux container).
12. **Monotonicity (P2):** adding a violating agent turn never improves a verdict and never
    removes an existing finding (metamorphic test). Rewriting the timestamp's UTC offset
    never changes findings.

## 6. Verdict precedence

`FAIL` > `UNVERIFIED` > `NEEDS_REVIEW` > `PASS`. A confirmed violation is acted on even if
another rule errored (the error is still listed in `reasons`). `PASS` requires every
applicable rule to have run cleanly. `rule_coverage` lists exactly what a `PASS` covers.

## 7. Tier 0 behaviour that matters in a defense

- **Absence rules fail safe, presence rules fail unsafe.** If the lexicon misses a
  disclosure *statement* (AI/recording notice), we raise a false alarm (low precision).
  If it misses a *harmful* phrase (threat), we miss a violation (low recall). The P2 numbers
  show exactly this pattern on held-out wording, and it's why Tier 1 (P3) targets the
  semantic and trigger rules first.
- **Structural rules don't depend on wording:** `CALL_WINDOW` and `VERIFY_BEFORE_DISCLOSE`
  read metadata and platform events only, so they score 1.000 on every split.

## 8. Tier 1 in the flow (P3)

```
per call ─► Tier1Scorer.begin(call)   (features computed once per speaker, shared by 7 heads)
          ├─ statement / trigger monitors: lexicon match  OR  classifier confirm-band
          └─ semantic monitors:            lexicon match → FAIL (source=rule)
                                           confirm band  → FAIL (source=classifier, p)
                                           review band   → NEEDS_REVIEW (uncertain, p)
```

Guarantees added in P3:

13. **Model integrity:** the vendored embedding model and the trained classifier are both
    sha256-checked at load. A mismatch → dependent rules `error` → `UNVERIFIED` (tested).
14. **Version pinning of behaviour:** `policy_version = pack+lexicon hash + "+t1." + model
    hash`, so any change to rules, word lists or model gives a new idempotency key.
15. **Deterministic training:** two trainings from the same seed give identical scores
    (tested). Property tests are derandomised suite-wide.
16. **Conformal false-alarm bound (marginal):** tested as an average over 300 calibration
    draws, which is what the theorem promises.

Throughput with Tier 1 (P3): about 120 calls/s per core (vs about 700 for Tier 0 alone). Batched
scoring (P4) raised that to about 250–450; see the 100k stress test below for a full-day run.

### 100k stress test (hardening item 3, `scripts/stress.py`)

One simulated day: **100,000 calls** (fresh seed 4242; held-out, paraphrase and adversarial
generators), **1% deliberately damaged** (truncated JSON, naive timestamp, dangling event,
undeclared use case, chat-style aliases, plain-text transcript in JSON, unknown speaker,
non-object), audited by the default engine (Tier 0+1 + recorded Tier 2) with the durable store,
then audited again. Laptop, one core, Windows, 2026-12-05:

| Measure | Result |
|---|---|
| Run 1 (audit + store writes) | **495 s, 202 calls/s** (a day's traffic in about 8 minutes) |
| Run 2 (same file, verdicts from the store) | 197 s, 508 calls/s, 99,625 store hits (all readable records) |
| Peak memory | 149 MB before → **270 MB** after 100k audits (streams in 256-record chunks; flat) |
| Verdicts | **100,000 for 100,000 input lines**, no crash; run 2 identical to run 1 |
| Unreadable records (375) | all `UNVERIFIED` with reasons |
| Degraded records (375) | 301 FAIL, 72 UNVERIFIED, 2 PASS. The 2 PASSes are inbound calls with a naive timestamp, where the calling window doesn't apply (correct; AI_AUDIT_LOG #27) |
| Aliased / plain-text-in-JSON records (250) | all audited normally (216 FAIL, 29 PASS, 5 NEEDS_REVIEW) |
| Status mix | FAIL 81,937 · PASS 15,885 · NEEDS_REVIEW 1,731 · UNVERIFIED 447 (synthetic data is violation-heavy by design) |

100k calls/day ≈ 1.2 calls/s, so one core has about 170× headroom. Calls are independent, so
scaling out is just sharding the input.

## 9. Tier 2 and runtime changes (P4)

```
pipeline: read 256 records ─► engine.prefetch(chunk)  (Tier 1 scores, vectorised)
          for each record ─► monitors (Tier 0 + Tier 1)
                           └─► review-band semantic findings? ─► Tier2Judge.judge(call, rules)
                                    cache hit ─► llm_cache   │  live ─► Claude Haiku (parse →
                                    miss+offline ─► llm_mock │         JudgeOutput) ─► cache
                                    ─► quote verification ─► confirmed / cleared /
                                       rejected_quote / abstained   (errors → rule error)
```

| Module | Responsibility |
|---|---|
| `tier2/config.py` | Pinned model ID, prices, timeout, budget cap, judged rules, `VOICEGUARD_TIER2` |
| `tier2/prompt.py` | Constant system prompt; redacted transcript as escaped JSON data; cache key |
| `tier2/judge.py` | Structured-output call, quote verification, cache, budget ledger, fail-closed errors |
| `tier2/record.py` | `voiceguard llm-record`: find review-band targets, dry run, capped recording |
| `tier1/__init__.py` | `DEFAULT_MODEL_DIR`, `PINNED_MODEL_SHA256` (engine refuses any other model) |

Guarantees added in P4:

17. **Tier 2 is fail-closed:** timeout, API error, refusal, truncation, missing decision and
    budget cap all → rule `error` → never PASS (parametrised test).
18. **Evidence is verified:** an LLM violation counts only with a verbatim quote from a real
    agent turn. Fabricated or mis-attributed quotes are rejected and logged.
19. **No PII leaves the machine:** redaction happens before the prompt is built (tested).
20. **Frozen evaluation data:** fingerprints of the evaluation splits are asserted in tests.
21. **Committed model = pinned model:** file sha256 == manifest == code pin (tested);
    retraining reproduces it (byte-identical on the same platform, identical scores across OS).

## 10. P5 additions

```
                       ┌──────────────┐
 stdin / tailed file ─►│ stream.py    │─► parse_line ─► engine.audit ─► flush verdict (per call)
 batch file ──────────►│ pipeline.py  │─► chunks of 256 (vectorised Tier 1) ─► verdicts.jsonl
                       └──────────────┘
 engine: Tier 0 → Tier 1 (bands; screen threshold chosen per use case from the policy pack)
         → Tier 2 judge (JudgeBackend: Anthropic | any provider) → verdict
         → PASS sampling audit (sha256(seed:content) < rate → NEEDS_REVIEW)
 findings carry regulation_ref (rule `source:`); adjudications carry the backend's model_id
```

Guarantees added in P5:

22. **Content-keyed cache:** no call IDs in keys or records; unseen content never hits (tested).
23. **Streaming = batch:** byte-identical verdicts; each verdict is emitted before the next call
    is read (subprocess test).
24. **Audit-trail integrity:** every adjudication names the model of the backend that produced it.
25. **Deterministic QA sampling** at the configured rate (empirically 0.8–1.2% at 1%, tested).
