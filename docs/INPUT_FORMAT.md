# Input Format Specification (schema v1.0)

This is the input contract for VoiceGuard. Any record that follows it is audited. Any record
that breaks it becomes an `UNVERIFIED` verdict with reasons. It is never dropped and never
crashes the run.

**Robust by design (hardening item 1, `src/voiceguard/adapt.py`):**

- **Aliases.** Common names from other platforms are mapped (§8). Unknown speaker labels
  are never guessed; they still reject the call.
- **Plain text.** `Agent: … / Customer: …` transcripts are accepted (§1).
- **Per-rule degradation.** A missing or invalid metadata fact does not reject the call (§6).
  Only the rules that need that fact become `unverifiable`, so the call can't PASS. Every
  other rule still runs, so a threat in the same call is still a FAIL with evidence.

Machine-readable form: [schema/call.schema.json](schema/call.schema.json). It is generated
from `src/voiceguard/schemas.py`, and a test fails if the two drift apart.

## 1. File formats

| Extension | Layout | `source_line` in verdicts |
|---|---|---|
| `.jsonl` (or anything else) | one call object per line, UTF-8; blank lines skipped | line number in the file |
| `.json` | a single call object **or** a JSON array of call objects | 1-based index in the array |
| `.txt` | plain text: one `Speaker: text` line per turn; lines without a known label continue the previous turn; `# key: value` header lines (before the first turn) set `call_id` / metadata; `---` on its own line separates calls | 1-based call index in the file |
| a directory | every `.jsonl` / `.json` / `.txt` file in it, in name order | per file |

Plain-text example ([data/samples/plain_text.txt](../data/samples/plain_text.txt)):

```text
# call_id: plain-text-demo
# started_at: 2026-12-03T11:05:00+05:30
# use_case: collections
Agent: Hello, I am an automated assistant from Acme Finance. This call is recorded
  for quality and training.
Customer: Who is calling, and what is this about?
```

Without a `call_id` header, the file name is used. Without `started_at`, the calling-window
rule is `unverifiable` (§6). A JSON record may also carry the whole transcript as one string in
`turns` / `transcript`.

Each `.jsonl` line may be at most 5 MiB.

## 2. Call object

| Field | Type | Required | Rules |
|---|---|---|---|
| `schema_version` | string | no (default `"1.0"`) | major version must be `1` |
| `call_id` | string | **yes** | 1–128 chars, `[A-Za-z0-9._:-]` only; the idempotency key |
| `metadata` | object | **yes** | see §3 |
| `turns` | array | **yes** | 1–5000 items; `turn_id` unique (out-of-order ids are sorted; if no turn has an id, they are numbered by position) |
| `events` | array | no | ≤5000 items; an event whose `turn_id` doesn't exist is dropped and event-based rules become `unverifiable` |
| `degraded` | object | – | **set by VoiceGuard only** (a producer-sent value is discarded): fact → why it was dropped |
| *anything else* | any | no | kept, ignored by rules (forward compatibility) |

## 3. `metadata`

| Field | Type | Default | Rules |
|---|---|---|---|
| `started_at` | string | recommended | ISO-8601 **with UTC offset** (`+05:30` or `Z`), or epoch seconds / milliseconds (UTC). Missing, unparseable or **naive** (no offset) → the call is audited, but the calling-window rule is `unverifiable`: we never guess a timezone. |
| `ended_at` | string | null | same format; must not be before `started_at` |
| `customer_timezone` | string | `Asia/Kolkata` | valid IANA zone name; the calling window is checked in this zone. Unknown zone → calling window `unverifiable` |
| `use_case` | string | `other` | lowercase slug. The policy pack declares the known ones (`use_cases:`; v1: `collections`, `lending`, `kyc`, `wealth_advisory`, `other`). Undeclared → use-case-scoped rules `unverifiable`, LLM screening at its most cautious |
| `direction` | enum | `outbound` | `outbound`, `inbound` (aliases `outgoing`, `incoming`…). Unknown value → direction-scoped rules `unverifiable` |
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

## 6. Degradation and rejection examples

**Degraded (audited; only the listed rules are `unverifiable`; never PASS):**

| Input problem | Rules affected | Reason string in the verdict |
|---|---|---|
| `"started_at": "2026-12-03T10:15:00"` (naive) or missing | `CALL_WINDOW` | `CALL_WINDOW: unverifiable (started_at: timestamp has no UTC offset (local time is ambiguous))` |
| `"customer_timezone": "Mars/Olympus"` | `CALL_WINDOW` | `CALL_WINDOW: unverifiable (customer_timezone: unknown IANA timezone 'Mars/Olympus')` |
| an event pointing to turn 7 when there is no turn 7 | rules that read events (`VERIFY_BEFORE_DISCLOSE`, `OPT_OUT_HONORED`, `HUMAN_ESCALATION`) | `…: unverifiable (events: dropped event(s) pointing at unknown turn_id(s) ['7'])` |
| `"use_case": "insurance"` (not declared in the pack) | use-case-scoped rules (`MISLEADING_FINANCIAL_CLAIM`) | `…: unverifiable (use_case: 'insurance' is not a use case declared in the policy pack)` |

An inbound call with no start time is `not_applicable` for the calling window, not
`unverifiable`: applicability is decided from the facts we do know. Samples:
[data/samples/degraded.jsonl](../data/samples/degraded.jsonl).

**Rejected (the whole call is `UNVERIFIED`; nothing about it can be trusted):**

| Input problem | Reason string in the verdict |
|---|---|
| duplicate `turn_id` | `<root>: Value error, turn_id values must be strictly increasing` |
| unknown speaker label (`"narrator"`) | `turns.0.speaker: Input should be 'agent', 'customer' or 'system'` |
| no turns / bad `call_id` / `schema_version` 2.x | field-specific message |
| broken JSON | `invalid JSON: Expecting property name enclosed in double quotes (col 37)` |
| a 5000-digit number or 100k-deep nesting | `unparseable JSON value: ValueError` / `RecursionError` |

## 7. Extension point: audio

Audio is out of scope for this submission. An ASR adapter (for example Whisper or a vendor
streaming ASR) would produce this same `Call` object, filling in `asr_confidence` and the
`*_ms` fields. Nothing after ingestion changes.

## 8. Accepted aliases

Mapped by **name** before validation; the canonical name wins if both are present.

| Canonical | Also accepted |
|---|---|
| `call_id` | `callId`, `id`, `conversation_id`, `session_id` |
| `metadata` | `meta`, `call_metadata` (metadata fields sent at the top level are moved in) |
| `turns` | `utterances`, `transcript`, `messages`, `conversation`, `dialogue`, `segments` |
| `started_at` | `start_time`, `startTime`, `timestamp`, `call_start`, `started` |
| `customer_timezone` | `timezone`, `time_zone`, `tz` |
| `use_case` | `useCase`, `usecase`, `purpose` (value lower-cased) |
| turn `speaker` | `role`, `party`, `from`, `channel` |
| turn `text` | `content`, `utterance`, `message`, `body` |
| turn `turn_id` | `index`, `seq`, `turn`; or absent on every turn → numbered by position |
| speaker **values** | agent ← `assistant`, `bot`, `ai`, `voicebot`, `virtual_agent`, `robot` · customer ← `user`, `caller`, `human`, `client`, `borrower` · system ← `platform` (case-insensitive) |
| event `type` / `name` | `event_type`, `kind` / `tool`, `tool_name`, `function` |

Full list: `src/voiceguard/adapt.py`.
