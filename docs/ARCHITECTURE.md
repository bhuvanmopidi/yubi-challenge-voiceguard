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
| `cli.py` | `voiceguard run` / `voiceguard schema` | ingest, schemas |

Dependencies point one way: `cli → engine → ingest → schemas`. The schemas import nothing
from the project.

## 4. Verdict semantics

| Status | Meaning | Who acts |
|---|---|---|
| `PASS` | every applicable rule ran and found nothing | nobody |
| `FAIL` | at least one violation, with evidence (turn, span, rule) | compliance team |
| `NEEDS_REVIEW` | a model was unsure (inside its uncertainty band) | human reviewer |
| `UNVERIFIED` | we could not check the call (bad input, crash, timeout) | platform team |

Every finding carries a `source`: `rule`, `classifier`, `llm_live`, `llm_cache`, `llm_mock`
or `system`. A reader can always tell a proof (`rule`) from an estimate (models).

## 5. Guarantees so far (P0)

1. **Total ingest:** each non-blank input record produces exactly one result (`IngestOk` or
   `IngestError`). This is checked by a property-based test on random bytes.
2. **Never crash on content:** malformed JSON, oversized numbers, deep nesting, non-UTF-8,
   wrong types and missing files all become errors, not exceptions.
3. **Stable content hash:** the same logical record (in any key order) gets the same
   `input_sha256`. This will back idempotency and caching later.
4. **Schema/doc parity:** the published JSON Schema always matches the code (enforced by a test).
