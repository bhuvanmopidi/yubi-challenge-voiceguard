# Production Roadmap

What's needed to take VoiceGuard from this challenge build to a production auditor for
about 100k calls/day, ordered by expected risk reduction per unit of effort.

## 1. Reviewer feedback loop (highest value)
- Every NEEDS_REVIEW and QA-sampled verdict becomes a labelled example: reviewer decision,
  corrected rule and evidence span, stored with the call's content hash and `policy_version`.
- **Uses:** (a) recalibrate Tier 1 bands and Tier 2 screening thresholds on *real* traffic
  instead of synthetic out-of-family proxies; (b) measure the LLM judge's precision and
  recall per rule; (c) retrain Tier 1 monthly under the same frozen-selection-rule discipline.
- Track the PASS-sample false-negative rate weekly (±0.7 pp at 1% sampling) and alert when it
  crosses a threshold.

## 2. Multilingual coverage
- The current static embedding is English. Hindi (Devanagari), romanised Hinglish, Tamil,
  Telugu, Bengali and Marathi need a multilingual sentence encoder (a distilled multilingual
  static model or a small multilingual transformer served on GPU) and per-language lexicons.
- Tier 2 already handles code-mixed text. Language detection would route non-English calls
  straight to the judge until Tier 1 covers them.
- Evaluation needs held-out families written by native speakers; the leakage guards apply
  unchanged.

## 3. Audio signals
- Add an ASR adapter producing the existing `Call` contract (word timings, `asr_confidence`).
- Use prosody for what text can't show: shouting / raised volume (coercion), long silences
  after a refusal, talk-over (the agent interrupting the customer), and stress markers.
- Low ASR confidence on a turn should widen its review band rather than be trusted.

## 4. Real-time, mid-call intervention
- Streaming mode already emits per-call verdicts. Next: per-**turn** evaluation over an
  ASR stream, with Tier 0 monitors as incremental automata (they're already O(1) per turn)
  and Tier 1 per turn (about 2 ms).
- Actions: inject a corrective prompt into the voice agent, force the AI disclosure, cut
  the call on a confirmed threat, or hand off to a human on an unmet escalation obligation.
- Latency budget: under 300 ms from end-of-utterance to decision, so Tier 2 is used
  asynchronously (post-turn) and never blocks the conversation.

## 5. Self-hosted LLM judge
- Implement a `JudgeBackend` for vLLM / TGI (docs/TIER2.md §11) to keep transcripts
  on-premises (DPDP data residency) and fix cost per GPU-hour.
- Before switching, re-run the recorded evaluation set against the new backend: the cache key
  includes `model_id`, so the comparison is clean.

## 6. Root-cause reporting per agent script
- Aggregate violations by `agent_id`, `campaign_id`, script version and the template or slot
  that produced them (dashboards over `verdicts.jsonl`).
- Weekly report: top violating prompts, the rules whose rates are drifting, and a Wilson CI
  per rate so small campaigns aren't over-read.
- Close the loop with the voice-agent team: a script change that produced violations
  should be visible within a day.

## 7. Engineering hardening (from findings in this build)
- **Lexicon hits → Tier 2:** semantic lexicon matches currently auto-FAIL. Route them to the
  judge when it's available (P5 finding: a benign "forwarding your call to the duty manager"
  is a lexicon false positive).
- Durable idempotent store (UNIQUE call_id + policy_version) and horizontal workers
  partitioned by call ID; async Tier 2 with rate-limit aware concurrency.
- Calibration monitoring: re-check conformal coverage on reviewer-labelled traffic
  monthly; the guarantees only hold for exchangeable data.
