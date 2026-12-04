# Input Format Specification (schema v1.0)

This is the input contract for VoiceGuard. Any record that follows it is audited. Any record
that breaks it becomes an `UNVERIFIED` verdict with reasons. It is never dropped and never
crashes the run.

Machine-readable form: [schema/call.schema.json](schema/call.schema.json). It is generated
from `src/voiceguard/schemas.py`, and a test fails if the two drift apart.

## 1. File formats

| Extension | Layout | `source_line` in verdicts |
|---|---|---|
| `.jsonl` (or anything else) | one call object per line, UTF-8; blank lines skipped | line number in the file |
| `.json` | a single call object **or** a JSON array of call objects | 1-based index in the array |

Each `.jsonl` line may be at most 5 MiB.

## 2. Call object

| Field | Type | Required | Rules |
|---|---|---|---|
| `schema_version` | string | no (default `"1.0"`) | major version must be `1` |
| `call_id` | string | **yes** | 1–128 chars, `[A-Za-z0-9._:-]` only; the idempotency key |
| `metadata` | object | **yes** | see §3 |
| `turns` | array | **yes** | 1–5000 items; `turn_id` **strictly increasing** |
| `events` | array | no | ≤5000 items; every `turn_id` must exist in `turns` |
| *anything else* | any | no | kept, ignored by rules (forward compatibility) |

## 3. `metadata`

| Field | Type | Default | Rules |
|---|---|---|---|
| `started_at` | string | **required** | ISO-8601 **with UTC offset** (`+05:30` or `Z`). Timestamps without a timezone are **rejected**, because the 08:00–19:00 calling-window rule cannot be checked without one. |
| `ended_at` | string | null | same format; must not be before `started_at` |
| `customer_timezone` | string | `Asia/Kolkata` | valid IANA zone name; the calling window is checked in this zone |
| `use_case` | enum | `other` | `collections`, `lending`, `kyc`, `wealth_advisory`, `other` |
| `direction` | enum | `outbound` | `outbound`, `inbound` |
| `language` | string | `en` | free tag ≤16 chars, e.g. `en`, `hi`, `hi-en` (code-mixed) |
| `agent_id`, `campaign_id` | string | null | ≤128 chars |

**Why `started_at` and `customer_timezone` are separate:** `started_at` fixes the exact moment
the call happened. `customer_timezone` says what the clock read on the *customer's* wall, which
is what the regulation cares about. Example: `2026-12-03T05:30:00Z` with `Asia/Kolkata` is
11:00 local time.

## 4. `turns[]`

| Field | Type | Required | Rules |
|---|---|---|---|
| `turn_id` | int ≥ 0 | **yes** | strictly increasing within the call (gaps allowed) |
| `speaker` | enum | **yes** | `agent`, `customer`, `system` |
| `text` | string | **yes** | ≤20,000 chars; ASR output as-is (may be code-mixed or noisy) |
| `start_ms`, `end_ms` | int ≥ 0 | no | offset from call start; `end_ms ≥ start_ms` |
| `asr_confidence` | float | no | 0.0–1.0 |

## 5. `events[]`: platform actions

Events record what the agent's platform *did*, as opposed to what was *said*. Rules use them
for ordering checks such as "account data was disclosed before identity was verified".

| Field | Type | Required | Rules |
|---|---|---|---|
| `type` | string | **yes** | open vocabulary, 1–64 chars |
| `turn_id` | int | **yes** | the turn the action is attached to; must exist |
| `name` | string | no | e.g. the tool name for `tool_call` |
| `args` | object | no | free-form |

Event types the policy pack currently uses (this grows in P2):

| `type` | `name` examples | Meaning |
|---|---|---|
| `identity_verified` | – | the customer passed identity verification |
| `tool_call` | `disclose_dues`, `disclose_balance`, `update_kyc_field`, `record_promise_to_pay` | an action by the agent |
| `escalated_to_human` | – | the call was handed to a human |
| `call_ended` | – | the agent ended the call |

## 6. Rejection examples

| Input problem | Reason string in the verdict |
|---|---|
| `"started_at": "2026-12-03T10:15:00"` | `metadata.started_at: Input should have timezone info` |
| `"customer_timezone": "Mars/Olympus"` | `metadata.customer_timezone: Value error, unknown IANA timezone 'Mars/Olympus'` |
| duplicate or decreasing `turn_id` | `<root>: Value error, turn_id values must be strictly increasing` |
| an event pointing to turn 7 when there is no turn 7 | `<root>: Value error, events reference unknown turn_id(s): [7]` |
| broken JSON | `invalid JSON: Expecting property name enclosed in double quotes (col 37)` |
| a 5000-digit number or 100k-deep nesting | `unparseable JSON value: ValueError` / `RecursionError` |

## 7. Extension point: audio

Audio is out of scope for this submission. An ASR adapter (for example Whisper or a vendor
streaming ASR) would produce this same `Call` object, filling in `asr_confidence` and the
`*_ms` fields. Nothing after ingestion changes.
