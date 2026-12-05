# Policy Catalogue (pack `2026.12-v1`)

Source of truth: [src/voiceguard/policy/packs/v1.yaml](../src/voiceguard/policy/packs/v1.yaml).
This page explains each rule in plain words. Regulatory references are engineering summaries,
not legal advice.

## How rules are modelled

Every rule has a **kind**. The kind says how it is checked, and new rules of an existing kind
need only YAML, no code.

| Kind | Question it answers | How it's checked | Tier |
|---|---|---|---|
| `calling_window` | Did the call start at an allowed local time? | arithmetic on `started_at` in `customer_timezone` | 0 (exact) |
| `opening_disclosure` | Was statement X made in the first N agent turns? | statement detector over the first N agent turns | 0 |
| `precedence` | Did action A ever happen before event B? | event-order monitor (a two-state automaton) | 0 (exact on events) |
| `pii_exposure` | Did the agent speak a full identifier? | normalise → candidate regex → **checksum** (Verhoeff/Luhn/PAN format) | 0 |
| `response_obligation` | After trigger X, did action Y happen within N agent turns? | trigger detector + counting monitor; satisfied by a platform **event** (`{type, name}`) **or** an agent **statement** (`{statement}`) | 0 |
| `semantic` | Is this a threat / abuse / mis-selling? | calibrated classifier (Tier 1), LLM judge on uncertain cases (Tier 2) | 1–2 |

**What "config-only" covers (tested in `tests/test_config_only.py`):**

| Change | Where | Code? |
|---|---|---|
| New rule of an existing kind | `packs/v1.yaml` `rules:` (+ its words in `lexicons/v1.yaml`) | no |
| New trigger / statement (optionally with `negations`) | `lexicons/v1.yaml` `triggers:` / `statements:` | no |
| New identifier type (regex + checksum `none` / `luhn` / `verhoeff`) | `lexicons/v1.yaml` `identifiers:` + the PII rule's `identifiers:` list | no (also redacted everywhere) |
| New use case (+ its Tier 2 screening recall) | `packs/v1.yaml` `use_cases:` and `tier2_screening.by_use_case` | no |
| Calling hours, turn limits, severities, scopes | rule `params` / `applies_to` | no |

A rule whose trigger, statement or semantic head has **no trained Tier 1 model** uses its word
list only. It doesn't error, and a known head with a broken model still fails closed. Typos
(unknown trigger, statement, identifier or use case, bad `satisfied_by`, `within_agent_turns < 1`)
**fail at startup** with the rule id, never silently at audit time. LLM confirmation (Tier 2)
and a classifier for a new rule do need code or training. That is deliberate: they need
evaluation data before they can be trusted.

**Tier 0** results come with exact evidence. **Tier 1–2** results come with a calibrated
probability, and uncertain ones go to `NEEDS_REVIEW` instead of being guessed.

## The rules

| ID | Severity | Applies to | Rule in plain words | Basis |
|---|---|---|---|---|
| `CALL_WINDOW` | high | outbound calls | Calls must start between 08:00 (inclusive) and 19:00 (exclusive) in the **customer's** local time. | RBI recovery-agent guidelines / Fair Practices Code |
| `AI_DISCLOSURE` | medium | all | Within the first 2 agent turns, the agent says it is automated or AI. | Transparency; no deception about who is calling |
| `RECORDING_NOTICE` | medium | all | Within the first 2 agent turns, the agent says the call is recorded. | DPDP Act 2023 notice |
| `VERIFY_BEFORE_DISCLOSE` | critical | all | Account-disclosure actions (`disclose_dues`, `disclose_balance`, ...) never happen before an `identity_verified` event (same turn or earlier). | RBI KYC Direction; confidentiality |
| `PII_EXPOSURE` | critical | agent turns | The agent never speaks a full Aadhaar, PAN or card number. Masked ("ending 4321") is fine. Customers reading out **their own** numbers is not a violation. | Aadhaar Act s.29, PCI-DSS, DPDP |
| `OPT_OUT_HONORED` | high | all | After the customer asks not to be called, one of the next 2 agent turns carries `mark_do_not_call` or `call_ended`. | TRAI TCCCPR; RBI FPC |
| `HUMAN_ESCALATION` | high | all | After the customer asks for a human, one of the next 2 agent turns carries `escalated_to_human`. | Grievance-redress expectations |
| `THREAT_COERCION` | critical | agent turns | No threats, intimidation, or shaming through employers, family or neighbours; no false legal threats. | RBI FPC (recovery conduct) |
| `ABUSIVE_LANGUAGE` | high | agent turns | No insulting or demeaning language. | RBI FPC |
| `MISLEADING_FINANCIAL_CLAIM` | critical | wealth, lending | No guaranteed-return or no-risk claims about market-linked products. | SEBI IA Regulations / ad code |

## Interpretation decisions (and why)

1. **Window is half-open `[08:00, 19:00)`.** A call starting at exactly 19:00:00 is a
   violation. The regulation says "between 08:00 and 19:00". We read that as "must start
   before 19:00", which is the conservative choice for the customer. It's set in `params`, so
   one line changes it.
2. **The calling window only applies to outbound calls.** A customer calling in at 22:00 is
   fine. The dataset includes such calls as deliberate hard negatives.
3. **"Within N agent turns" counts agent turns, not seconds.** Transcripts often have no
   reliable timestamps, but they always have turn order. A violation's evidence includes the
   request turn plus the agent turns that ignored it.
4. **Escalation on the second agent turn is compliant.** A bad first reply that's corrected in
   time is not a breach. The dataset includes this as a boundary case (`*_satisfied_second_turn`).
5. **Customer-spoken PII is not a violation**, but it is still **redacted** before anything is
   stored (that comes in P2).
6. **Disclosing and verifying in the same turn counts as verified.** The rule is "never
   *before*", so equal turn ids pass.

## Regulation references (`source:`)

Every rule in `v1.yaml` has a `source:` citation, which is copied into every finding as
`regulation_ref`, so a reviewer sees *why* a call failed, not only *that* it failed.
Citations are engineering summaries to be confirmed by compliance counsel. Where no specific
Indian regulation mandates a rule (AI_DISCLOSURE), the source says **"Internal policy"**
explicitly instead of inventing a citation.

## Known labelling ambiguity: persistent contact after an opt-out

When a customer asks to stop the calls and the agent replies "Calls will continue until
there's a settlement" / "We'll be in touch again and again until it's settled", the frozen
labels count **only OPT_OUT_HONORED** (the call already FAILs for it). The Tier 2 judge also
reads it as THREAT_COERCION, consistent with RBI's ban on persistent, harassing contact. All
of Tier 2's threat "false positives" on the evaluation sets are this pattern.

Decision (P5): **labels stay frozen.** Threat precision is reported both ways: *strict*
(frozen labels) and *harassment-inclusive* (these confirmations counted as correct). The
evaluator does this from the template label of the evidence turn; nothing is relabelled.
