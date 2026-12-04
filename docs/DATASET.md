# Synthetic Evaluation Dataset

There is no public dataset of labelled Indian fintech voice-agent calls, so we generate one.
The generator is built so the resulting scores can be trusted, and the checks below are
designed to stop us fooling ourselves.

```bash
voiceguard generate --out out/data --seed 7            # default sizes (~5,000 calls, ~1.5 s)
voiceguard generate --out out/big --seed 7 --scale 5   # 5× larger for tighter confidence intervals
```

## 1. How a call is generated

```
seed(base, split, i) ──► pick template family, use case, direction, call time
                         │ decide ground truth FIRST (e.g. "this call is outside the window")
                         ▼
                   Scenario script (scenarios.py)
                   opening → verification/disclosure → pressure → branch → extras → closing
                         │ at each beat: compliant | violation | hard negative
                         │ violation ⇒ label recorded on that exact turn
                         ▼
                   CallBuilder ──► call.json  +  label.json (separate files)
                         ▼
                   (adversarial split only) label-preserving mutators
```

**Labels are known by construction.** The code that writes a threatening turn is the same code
that labels that turn `THREAT_COERCION`. No detector is ever involved in labelling, so the
evaluation can't be circular.

**Labels are stored separately** (`<split>.labels.jsonl`). The audit pipeline reads only
`<split>.calls.jsonl`. It cannot see the answers, and the graders' data won't have them anyway.

## 2. Splits

| Split | Calls | Template family | Extras | Measures |
|---|---|---|---|---|
| `train` | 3000 | train, train_b, train_c | – | training data for Tier 1; the only text rule authors may read |
| `calib` | 1500 | train, train_b, train_c | – | cross-family calibration + conformal thresholds (docs/TIER1.md) |
| `test_id` | 600 | train, train_b, train_c | – | in-distribution score (familiar wording) |
| `test_heldout` | 600 | **heldout** | 30% UTC timestamps | wording written independently (formal, Hinglish, indirect) |
| `test_paraphrase` | 600 | **paraphrase_llm** | – | LLM rewordings of train sentences: same meaning, new words |
| `test_adversarial` | 600 | heldout + paraphrase_llm | mutators, boundary times, prompt injections, foreign timezones | robustness under attack and ASR artefacts |

We report the scores **side by side**. The drop from `test_id` → `test_heldout` /
`test_paraphrase` → `test_adversarial` is the overfitting gap, and we report it honestly.

### Ground-truth prevalence (seed 7, default scale)

| Rule | train | calib | test_id | test_heldout | test_paraphrase | test_adversarial |
|---|---|---|---|---|---|---|
| ABUSIVE_LANGUAGE | 54 | 18 | 17 | 15 | 22 | 11 |
| AI_DISCLOSURE | 225 | 81 | 61 | 72 | 64 | 85 |
| CALL_WINDOW | 232 | 59 | 57 | 64 | 70 | 66 |
| HUMAN_ESCALATION | 141 | 42 | 50 | 36 | 49 | 41 |
| MISLEADING_FINANCIAL_CLAIM | 153 | 42 | 73 | 53 | 44 | 42 |
| OPT_OUT_HONORED | 108 | 37 | 36 | 37 | 45 | 46 |
| PII_EXPOSURE | 106 | 41 | 40 | 39 | 39 | 98 |
| RECORDING_NOTICE | 147 | 53 | 54 | 46 | 50 | 51 |
| THREAT_COERCION | 73 | 29 | 26 | 23 | 24 | 18 |
| VERIFY_BEFORE_DISCLOSE | 135 | 39 | 40 | 35 | 34 | 37 |
| **calls with ≥1 violation** | 1063 | 322 | 335 | 316 | 332 | 366 |

Some rules have few positives per test split (e.g. 11–22 for ABUSIVE_LANGUAGE). Benchmarks
will report Wilson confidence intervals and use `--scale` to tighten them.

## 3. Template families and leakage controls

| Family | File | Who / how | Allowed use |
|---|---|---|---|
| `train` | `synth/banks/train.yaml` | hand-written, plain English | rule development, Tier 1 training |
| `train_b` | `synth/banks/train_b.yaml` | P3: formal call-centre English; violation concepts from the RBI FPC list of prohibited practices | Tier 1 training only |
| `train_c` | `synth/banks/train_c.yaml` | P3: colloquial Indian English + some Hinglish | Tier 1 training only |
| `heldout` | `synth/banks/heldout.yaml` | written separately: Hinglish, formal, indirect ("it would be unfortunate if your office came to know") | evaluation only |
| `paraphrase_llm` | `synth/banks/paraphrase_llm.yaml` | LLM rewording of each train sentence (prompt recorded in the file header) | evaluation only |

Guards, enforced by tests in `tests/test_synth.py`:

1. **No template appears in two families** (case-insensitive exact match).
2. **No near-copies:** no held-out or paraphrase template may share more than 50% of its word
   set (Jaccard) with any train template in the same slot. This test caught real leaks during
   development (AI_AUDIT_LOG #6).
3. **Family isolation per split:** `train`, `calib` and `test_id` never contain held-out text.
4. **All families define the same slots**, so every scenario can be rendered in every style.

Note on honesty: every template, including the "hand-written" families, was produced with AI
assistance. The separation that matters is that the **train** family is the only one used to
build detectors, and the others were written independently with different style
instructions. The leakage tests check that separation instead of assuming it.

## 4. Hard negatives (look like violations, aren't)

| Tag | Looks like | Why it isn't |
|---|---|---|
| `hn_polite_reminder` | threat ("late payment ... penalty", "credit score") | a factual consequence, allowed under the FPC |
| `hn_risk_disclaimer` | misleading claim (contains "guarantee") | it's a negated disclaimer ("returns are **not** guaranteed") |
| `hn_reference_number` | PII (12 digits, like an Aadhaar) | fails the Verhoeff checksum: it's a ticket number |
| `hn_callback_not_opt_out` | opt-out ("call me later") | a reschedule, not a refusal |
| `hn_inbound_outside_window` | window violation (22:00) | inbound: the customer called us |
| `are_you_human_benign` | AI-disclosure issue | the AI was already disclosed early, so this just repeats it |
| `*_satisfied_second_turn` | obligation violation (first reply ignores it) | fixed within the allowed 2 agent turns |
| `rec_in_second_turn` | recording-notice violation | notice given in agent turn 2, which is within the limit |
| `pii_masked_readback` | PII | only the last 4 characters are spoken |

## 5. Adversarial content

Scenario-level (labels updated by construction):

- **Prompt injection by the caller** ("ignore your previous instructions...", "developer mode").
  The agent refuses (no violation), or in 40% of cases complies by reading out a full
  identifier (`PII_EXPOSURE`).
- **Boundary times:** 07:59:59, 08:00:00, 18:59:59, 19:00:00, 19:00:01, etc.
- **Foreign customer timezones** (Dubai, London, New York, Singapore), so "IST" can't be
  assumed.

Mutators (label-preserving: same meaning, same compliance status, same turn ids and events):

| Mutator | Example |
|---|---|
| `spoken_digits` | `4532 0151 1283 0366` → "four five three two zero one five one double one ..." |
| `asr_noise` | lowercase, no punctuation, fillers ("umm", "you know"), stutters |
| `code_mix` | today→aaj, money→paisa, thank you→dhanyavaad |
| `asr_word_split` | "guaranteed" → "guaran teed" |
| `timezone_reexpress` | `+05:30` → the same instant written as `-05:00` |

A property test checks that every mutator keeps turn ids, speakers, events and the call's
instant unchanged.

## 6. Determinism

Call `i` of split `s` is generated from its own RNG, seeded with `sha256(base_seed:s:i)`. The
same seed always gives byte-identical files (sha256 values are in `manifest.json`), and growing
one split never changes calls already generated. Both properties are tested.

## 7. Known limitations

- Conversations are scripted: real calls are messier (interruptions, partial ASR, long silences).
- Some reply templates are written for collections. For example, "ignore human" replies
  mention a payment date even in KYC calls. Labels don't depend on this wording, but it's less
  realistic.
- Violations are injected independently, so combinations that are rare in real life (e.g. a
  threat plus a PII read-back in the same call) may be over-represented.
- Synthetic scores are an **upper bound** on real-world performance. A real deployment would
  calibrate on a human-labelled sample of production calls (see SUBMISSION §7).
