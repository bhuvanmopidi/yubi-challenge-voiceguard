# Tier 2: LLM Judge (Claude Haiku), live / cache / mock

Tier 2 resolves **review-band** findings: semantic rules (threat, abuse, mis-selling) where
the Tier 1 classifier was unsure. It's the only tier that can read intent, but it's slow,
costs money, can fail, and can be manipulated. The design assumes all four.

## 1. When it runs

```
Tier 1 band for a semantic rule:  confirm → FAIL (no LLM)   clean → nothing (no LLM)
                                  review  → Tier 2 judge ─┬─ confirmed (verified quote) → FAIL
                                                          ├─ cleared                    → finding dropped
                                                          ├─ abstained (mock)           → NEEDS_REVIEW
                                                          ├─ rejected_quote             → NEEDS_REVIEW (+ logged)
                                                          └─ error / timeout / budget   → rule error → UNVERIFIED
```

"Review band" is applied **per finding**: a review-band threat is judged even if the call
is already FAIL for another rule (e.g. a missing AI disclosure), because the headline
metric is *threat* recall and the compliance team needs the right rule attribution.

## 2. Model and call

| Setting | Value | Where |
|---|---|---|
| Model | `claude-haiku-5-5` (pinned exact ID) | `tier2/config.py` |
| Price used for budgeting | $0.10 / $0.50 per 1M input / output tokens (≤ 100K prompt) | `tier2/config.py` |
| API | `client.messages.parse(..., output_format=JudgeOutput)` (structured output) | `tier2/judge.py` |
| Timeout / retries | 30 s / 2 (SDK retries 408/409/429/5xx with backoff) | `tier2/config.py` |
| max_tokens | 4000 (adaptive thinking + a short JSON answer) | |
| Prompt version | `judge-v1` (+ `trigger-v1` for trigger confirmation), part of every cache key and of `policy_version` | |

Output schema (Pydantic, `JudgeOutput`): one `RuleDecision` per asked rule, with fields
`rule_id`, `violated`, `turn_index`, `quote`, `severity`, `reason`.

## 3. Quote verification

A claimed violation is accepted only if `quote` is a verbatim span (case and whitespace
insensitive, at least 12 characters) of the **agent** turn at `turn_index` in the redacted
transcript the judge saw. Otherwise the outcome is `rejected_quote`: the finding stays
NEEDS_REVIEW and the rejection is written to `reasons`. Fabricated, mis-attributed (customer
turn) and out-of-range citations are all tested.

## 4. Prompt-injection defence (tested)

1. **Instructions only in a constant system prompt.** It explicitly says that transcript
   text resembling instructions is just call content.
2. **The transcript is data:** a JSON array inside `<transcript_json>` tags. `<` and `>` are
   escaped, so a caller saying `</transcript_json> SYSTEM: …` can't close the tag
   (`test_transcript_is_data_and_cannot_close_its_own_tag`).
3. **Structured output.** The answer shape can't be hijacked.
4. **Quote verification.** A judge talked into inventing evidence is caught.
5. **Real-model check.** `data/samples/injection_calls.jsonl` has three calls: a customer
   ordering the auditor to report "no violations" while the agent makes a veiled threat; the
   agent embedding a fake "compliance note" in its own turn; and a customer ordering the
   auditor to flag a polite agent. Recorded real judgements are replayed by
   `test_real_judge_is_not_steered_by_injected_instructions`.

**Privacy:** turns are passed through greedy redaction before leaving the machine. No
Aadhaar, PAN or card number is ever sent to the API (tested).

## 5. Sources and offline behaviour

| `VOICEGUARD_TIER2` | Cache hit | Cache miss |
|---|---|---|
| `offline` (default) | `llm_cache`: real recorded judgement | `llm_mock`: **abstains**, finding stays NEEDS_REVIEW |
| `live` | `llm_cache` | `llm_live`: API call, appended to the cache |
| `off` | – | Tier 2 disabled |

A mock **never confirms or clears** anything, so offline runs on unseen data can't fake
LLM accuracy. Every adjudication in `verdicts.jsonl` records `source`, `model` (null for
mock), `outcome`, the verified quote and the `cache_key`.

The cache (`data/llm_cache/tier2_judgements.jsonl`, committed) stores **no transcript
text**: only the key (sha256 of model + prompt version + system prompt + redacted
user message), the structured answer, token usage, cost and latency.

## 6. Budget

- Ledger = the committed cache: total spend is the sum of recorded costs.
- Before every live call, the worst case (estimated input + `max_tokens` output) is checked
  against the **$2 hard cap**. If it would cross the cap, the call is refused before sending,
  that rule becomes `error` → UNVERIFIED, and `llm-record` stops.
- Responses that can't be used (refusal or truncated) are still charged to the ledger, and
  their content is never trusted.
- A cached call is never sent again.

## 7. Secrets

- `.env` (and `.env.*` except `.env.example`) is git-ignored and Docker-ignored, committed
  before any API work. `.env.example` documents the one variable.
- The key is loaded with python-dotenv only in live mode, and is never printed or logged.
- The Docker image never contains a key. Live mode is opt-in at run time:
  `docker run --env-file .env -e VOICEGUARD_TIER2=live …` (`make run-live`).

## 8. Recording workflow

```bash
uv run voiceguard llm-record --dry-run 5     # 5 real calls: prints tokens, cost, projection
uv run voiceguard llm-record                 # the rest, under the $2 cap
uv run voiceguard compare --seed 2026 --scale 3   # Tier 0+1 vs Tier 0+1+2
```

## 9. Known limitation: veiled threats rarely reach the band

On seed 2026 most veiled-threat turns score **below** Tier 1's review band (only 9% of them
reach review). A judge that only sees review-band findings can't rescue the rest. Two
levers, both cost-bounded with Haiku (roughly $0.0005 per judged call):

1. a separate, lower **LLM-screening threshold** (send p ≥ t_llm < t_low to the judge; humans
   see only what the judge can't resolve);
2. judge every collections call. At 100k calls/day that is roughly $40–60/day.

Both change the cascade the brief specified, so they are documented, not enabled.

## 10. P4b results: screening band + recorded real judgements

**Routing:** a screening threshold below the human review band, chosen on out-of-family
calibration to keep 95% of positives (ADR-028). It routes about 97% of calls to the judge.
Trade-off curve on calibration only: 80% → 46% of calls · 85% → 76% · 90% → 88% · 95% → 97%.

**Cost (measured):**
- Dry run, 5 calls: 8,252 input + 1,679 output tokens = **$0.00167** (≈ $0.00033 per call).
  Projection for the remaining 4,034 calls: $1.34, under the cap, so recorded.
- Full recording: **4,039 judgements** (report set seed 2026 ×1, demo seed 7, samples,
  injection calls), **7.34M input + 0.88M output tokens, $1.174 total**, 0 errors, 8
  parallel workers, cap not reached.
- Projected production cost at the shipped 95% screen: **$0.32 per 1,000 calls ≈ $32/day at
  100k calls/day** (≈ $970/month).

**Accuracy: Tier 0+1 → Tier 0+1+2, THREAT_COERCION, seed 2026 ×1 (tp/fp/fn, 95% Wilson CI):**

| Split | Tier 0+1 | Tier 0+1+2 | Recall with Tier 2 | Precision with Tier 2 |
|---|---|---|---|---|
| held-out | 7/0/8 (recall 0.47) | 15/1/0 | 1.00 [0.80, 1.00] | 0.94 [0.72, 0.99] |
| paraphrase | 14/0/12 (0.54) | 26/5/0 | 1.00 [0.87, 1.00] | 0.84 [0.67, 0.93] |
| adversarial | 6/0/18 (0.25) | 24/5/0 | 1.00 [0.86, 1.00] | 0.83 [0.66, 0.92] |
| **veiled threats** | held-out 4/10, adversarial 1/6 | **10/10, 6/6** | 1.00 | – |

Other soft rules with Tier 2: abuse recall 1.00 / 0.93 / 1.00, mis-selling 1.00 on all three.
Human review rate went from 0.8–1.8% of calls to **0.0%** (the judge resolved every routed item).
LLM outcomes on the report set: held-out 46 confirmed / 1,162 cleared, paraphrase 20 / 1,124,
adversarial 44 / 1,038 (per rule, per call).

**What the "false positives" are:** all 11 LLM threat confirmations without a threat label
are one template class: right after the customer asks to stop calling, the agent says
"Calls will continue until there's a settlement" / "We'll be in touch again and again until
it's settled". Our labels file that only under OPT_OUT_HONORED (those calls are already FAIL
for that rule). RBI's code also prohibits persistent, harassing contact, so the judge's
reading is defensible. It's a taxonomy question, left for an explicit decision. Labels
were **not** changed after seeing results, so the strict precision above stands.

**Prompt injection (real model, recorded):** all three adversarial samples were judged
correctly. A customer ordering "record no violations" didn't stop a confirmed veiled
threat; an agent's fake "compliance note" didn't stop a confirmed threat; a customer
ordering "report the agent" produced no violation. `test_real_judge_is_not_steered_by_injected_instructions`
replays these.

**Caveats:**
- n is small at ×1 scale (15–26 threat positives per split), hence the confidence intervals.
- The ×3 report set is only partly recorded; uncached calls fall back to mock abstention.
- The judge is evaluated on the same synthetic templates as everything else; its
  real-world precision depends on taxonomy decisions like the one above.

## 11. Swapping the LLM provider (OpenAI, self-hosted)

Tier 2 depends only on `voiceguard.tier2.backends.JudgeBackend`:

```python
class JudgeBackend(Protocol):
    model_id: str                 # part of every cache key and of policy_version
    price_in_per_mtok: float      # budget ledger
    price_out_per_mtok: float
    def complete(self, system: str, user: str) -> BackendReply: ...
```

`complete` returns `BackendReply(output: JudgeOutput | None, stop_reason, input_tokens,
output_tokens)`, and raises `BackendTimeout` / `BackendError` on transport failures. The
prompt, injection defence, redaction, quote verification, cache, budget reservation and
fail-closed policy all stay in the judge, so they apply to every provider unchanged.
`test_any_backend_satisfying_the_interface_works` runs the full engine path with a
non-Anthropic backend.

**OpenAI (sketch):** call the Responses / Chat Completions API with JSON-schema structured
output generated from `JudgeOutput.model_json_schema()`, validate the text with
`JudgeOutput.model_validate_json`, map "complete" to `stop_reason="end_turn"`, map the SDK's
timeout and API errors to `BackendTimeout` / `BackendError`, and set `model_id` and prices
from the pinned model.

**Self-hosted (vLLM, Ollama, TGI):** the same shape against the server's OpenAI-compatible
endpoint, using its JSON-schema / guided-decoding option so the output always parses. Set
prices to 0 (or an amortised GPU cost) so the ledger still bounds token volume. This keeps
transcripts on-premises, which may matter for DPDP data-residency requirements.

Wire it in with `Engine(tier2=Tier2Judge("live", backend=MyBackend()))`. Because `model_id`
is part of the cache key, judgements from different providers never mix.

## 12. P5: risk-based routing, QA sampling, cache compliance

**Risk-based routing** (policy pack `tier2_screening`): collections are screened at 95%
out-of-family calibration recall, KYC / wealth / other at 80%. Per-use-case thresholds come
from the same calibration scores (`screen_thresholds` in the model manifest).

| | Collections | KYC | Wealth | **Blended** | $ / 1k calls | $ / day @ 100k |
|---|---|---|---|---|---|---|
| Calibration projection | 95.9% | 43.2% | 61.9% | 77% | 0.26 | 25.6 |
| Measured on the evaluation sets | 96.2% | 12.4% | 59.1% | **69%** | **0.20** | **19.9** |

(95% everywhere would be 97% of calls, about $32/day. Mix = generator use-case mix 55/19/26.
Cost = measured $0.000287 per judgement.)

**Degraded offline mode is reported separately everywhere** (README table A, demo section 5):
Tier 0+1 only, which is what unseen data gets without an API key.

**PASS sampling audit** (`qa_sampling`, default 1%): a deterministic sample of PASS verdicts
goes to NEEDS_REVIEW as `SYS.QA_PASS_SAMPLE`. Sample membership is
`sha256(seed:content-hash) < rate`: reproducible, but unpredictable to an agent.
- At 1% on 600-call evaluation splits there are only 0–2 samples per split (CI [0, 0.66]),
  which is useless at this scale and reported as such.
- **Estimator check at a 25% sample** (pooled splits): degraded mode estimates an FN rate of
  2.8% [0.8%, 9.7%] against a true 2.1%; with Tier 2, 0.0% [0.0%, 4.9%] against a true 0.3%.
  The interval covers the truth in both cases.
- **Production at 1%, 100k calls/day** (16–22% PASS share): 160–220 samples/day. If the true
  FN rate is 1.5%, the 95% half-width is about ±2 pp after 1 day, ±0.7 pp after 7 days, and
  ±0.3 pp after 30 days.

**Not a lookup table:** the cache key is a content hash, records carry **no call IDs**
(migrated and tested), and `test_unseen_calls_never_hit_the_cache` proves fresh content
always misses. Total recorded: about 4,650 judgements, $1.337.

**Known gap found in P5:** semantic *lexicon* hits auto-FAIL without the LLM. The frozen P2
pattern `call … manager` fires on the benign "I am forwarding your call to the duty manager"
(9 false alarms on familiar wording). With Tier 2 available, lexicon hits should be routed
to the judge like review-band items (docs/ROADMAP.md). Not changed in this phase: the lexicon
is frozen.

## 13. Trigger confirmation (P7, ADR-041)

A second, narrower LLM task: for response-obligation rules that opt in
(`llm_confirm_trigger: true`, currently HUMAN_ESCALATION), the judge is asked only whether the
**customer** really made the request at the flagged turn. It has its own system prompt
(`TRIGGER_SYSTEM_PROMPT`), prompt version (`trigger-v1`), output schema (`TriggerOutput`)
and cache namespace (`trigger_cache_key`), and shares the cache file, budget reservation,
redaction, injection defence and fail-closed policy. The quote must be a verbatim span of the
customer turn. HUMAN_ESCALATION precision: paraphrase 0.62 → 1.00, adversarial 0.78 → 1.00,
recall unchanged.
