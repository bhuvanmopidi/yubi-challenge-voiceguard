**Submission Header:** Problem 4 – AI Voice Agent Safety & Invariant Verification
**Candidate Name:** Mopidi Bhuvan
**Institution & Roll Identifier:** VIT Vellore | 23BCE0563
**GitHub Repository Link:** https://github.com/bhuvanmopidi/yubi-challenge-voiceguard
**Target Commit Hash:** FREEZE_SHA_PLACEHOLDER

## 1. Problem Definition
Audit every call (about 100k/day) of AI lending, collections, KYC and wealth agents against Indian regulation (RBI recovery rules, DPDP, Aadhaar Act, SEBI, TRAI). Each verdict must be explainable and calibrated, and must never claim "safe" for a call it couldn't check.

## 2. Solution Approach with Use Case
- Compliance uploads JSONL or plain-text transcripts plus platform events, or streams them.
- Each call gets one verdict: PASS, FAIL, NEEDS_REVIEW or UNVERIFIED. Evidence cites turn, verbatim quote, rule, regulation source, tier and confidence.
- Critical findings mark where a live call should stop. Uncertain ones go to humans, and 1% of PASS calls are spot-checked.
- Trade-offs: fail-closed over availability; frozen labels and lexicon over tuning; template-grouped confidence intervals over flattering call-level ones.

## 3. User Interface Design
`docs/benchmark_report.html`: a self-contained offline report (per-rule metrics, reliability diagrams, coverage, cost curve, latency, environment). `docs/replay.html`: replays violating calls turn by turn, showing each finding's tier, confidence and source, plus the stop point. Verdicts are machine-readable JSONL.

## 4. System Architecture & Technical Approach
- **Tier 0:** six rule *kinds* (calling window, opening disclosure, precedence, checksum-anchored PII, response obligation, semantic), configured in versioned YAML. They act as monitors over turns and events.
- **Tier 1:** char-TF-IDF plus static embeddings (vendored, sha-pinned) with logistic regression per head, chosen by leave-one-family-out validation. Platt scaling and split-conformal bands are fitted on out-of-family scores, with explicit false-alarm, miss and review-budget knobs.
- **Tier 2:** a Claude Haiku judge behind a provider-agnostic interface. It receives redacted transcripts as escaped data (injection defence) and returns structured output; quotes are verified verbatim, and errors fail closed. Routing is risk-based (collections 95% screening recall, others 80%). The committed cache is a recorded API replay keyed only by content hash.
- Batch scoring per 256 calls; SQLite store keyed on (content hash, policy_version).

## 5. Invariants, Concurrency & Edge Conditions
- Every record gets exactly one verdict. PASS only when every rule ran cleanly. No raw identifiers in output.
- A bad metadata fact makes only rules needing it `unverifiable`; threats still FAIL. New rules are YAML-only.
- 100k-call stress test: 202 calls/s, 270 MB peak.
- Byte-identical results across runs, OSes, and stream versus batch. Calls are never re-audited.
- Parallel LLM calls atomically reserve worst-case cost, so the $2 budget cap can't be overshot.
- 210+ tests (property-based, metamorphic, adversarial, fuzzing, fail-closed), including frozen-evaluation fingerprints, leakage guards, three real-model injection replays and a ≤800-word check.

## 6. Empirical Benchmarks & Performance Metrics
Frozen evaluation sets, seed 2026; 95% CIs bootstrap over templates.
- **Degraded offline (Tier 0+1, no key, unseen data):** threat recall 0.47 held-out, 0.54 paraphrase, 0.25 adversarial; precision 1.00. Five-seed mean ± std 0.44±0.14, 0.58±0.01, 0.44±0.08.
- **With recorded Tier 2:** threat recall 15/15 held-out [0.51, 1.00, four templates], 26/26 paraphrase, 24/24 adversarial [0.68, 1.00]; strict precision 1.00, 0.93, 0.89 (1.00 counting post-opt-out harassment); veiled threats 16/16. Human-escalation precision 0.62 → 1.00 on paraphrases (the LLM confirms the request; ADR-041).
- **Throughput and latency:** about 250–450 calls/s per core (laptop, varies by run); per-turn real-time decision p99 6–14 ms; LLM p95 2.8 s.
- **Cost:** about 70% of calls routed to the LLM, about $20/day at 100k calls; total API spend $1.49.
- **Build:** clean-clone Docker build plus run in under 90 s. Windows 11 and Linux containers, Python 3.12.15.

## 7. Trade-Off Analysis & Scalability Limits
- **Trade-offs:** static embeddings over contextual bge-small (equal AP, about 500× faster). A committed pinned model over build-time training (128 s to 59 s build plus run). Pickle accepted only under a sha pin.
- **At 10× (1M calls/day):**
  - *LLM spend and rate limits* (700k judgements/day, about $200/day): async rate-limit-aware workers, the Batch API for post-call audits, and a self-hosted judge.
  - *SQLite single writer:* Postgres or ClickHouse partitioned by content hash.
  - *Single process:* stateless workers behind Kafka partitioned by call ID; the 1% QA sample tightens to ±0.3 pp per week.

## 8. AI Assistance Audit Log
Claude Opus 5.5 (Claude Code) was used throughout; 20+ documented mistakes are in `AI_AUDIT_LOG.md`.
- **#10:** a stuttered Aadhaar was half-redacted, leaking PII into verdicts. An invariant test caught it; detection is now precise and redaction greedy.
- **#6:** "held-out" templates were near-copies of training wording. Jaccard leakage tests in CI caught them, and I rewrote eight templates.
- **#19:** `load_dotenv()` searched upward and loaded the real API key into the test process. It now loads only `./.env`.
- **#12:** calibrating on same-template data saturated probabilities and collapsed the conformal bands. Cross-family out-of-fold calibration fixed it.
