**Submission Header:** Problem 4 – AI Voice Agent Safety & Invariant Verification
**Candidate Name:** Mopidi Bhuvan
**Institution & Roll Identifier:** VIT Vellore | 23BCE0563
**GitHub Repository Link:** https://github.com/bhuvanmopidi/yubi-challenge-voiceguard
**Target Commit Hash:** 4170413f80494088d7b49a67258f3864d00020b9

## 1. Problem Definition
Audit every call (about 100k/day) of AI lending, collections, KYC and wealth agents against Indian regulation (RBI recovery rules, DPDP, Aadhaar Act, SEBI, TRAI). Each verdict must be explainable, calibrated, and never claim "safe" for a call it couldn't check.

## 2. Solution Approach with Use Case
1. A compliance analyst drops transcripts (JSONL, JSON or plain text) and platform events into a folder, or streams them.
2. Each call gets one verdict (PASS, FAIL, NEEDS_REVIEW, UNVERIFIED) with evidence: turn, verbatim quote, rule, regulation source, tier, confidence.
3. FAILs are actioned; critical ones mark where a live call should have stopped. NEEDS_REVIEW goes to a human queue, plus a 1% PASS spot-check.
4. The policy team changes rules, hours, ID types or LLM routing in YAML, validated at startup.

Trade-offs: fail-closed over availability; frozen labels over tuning; template-grouped intervals over flattering call-level ones.

## 3. User Interface Design
`docs/benchmark_report.html`: offline report (per-rule metrics, reliability diagrams, cost curve, latency, environment). `docs/replay.html`: replays violating calls turn by turn with each finding's tier and confidence, plus the stop point. Verdicts are JSONL.

## 4. System Architecture & Technical Approach
- **Formulation:** each rule is a predicate over (turns, events, metadata): a deterministic monitor, or per-turn calibrated classification with split-conformal false-alarm control (≤ β). Verdict precedence: FAIL > UNVERIFIED > NEEDS_REVIEW > PASS.
- **Tier 0:** six rule kinds (calling window, opening disclosure, precedence, checksum-anchored PII, response obligation, semantic) in versioned YAML.
- **Tier 1:** char-TF-IDF plus static embeddings (vendored, sha-pinned), logistic regression per head, chosen by leave-one-family-out validation; Platt scaling and conformal bands fitted out-of-family.
- **Tier 2:** a provider-agnostic Claude Haiku judge gets redacted transcripts as escaped data, returns structured output; quotes are verified verbatim; errors fail closed. Risk-based routing (collections 95% screening recall, others 80%). The committed cache replays recorded API responses by content hash.
- Batch scoring per 256 calls; SQLite store keyed on (content hash, policy_version).

## 5. Invariants, Concurrency & Edge Conditions
- Every record gets exactly one verdict. PASS only when every rule ran cleanly. No raw identifiers in output.
- A bad metadata fact makes only the rules needing it `unverifiable`; threats still FAIL.
- Byte-identical results across runs, OSes, and stream versus batch. Calls are never re-audited.
- Parallel LLM calls atomically reserve worst-case cost, so the $2 budget cap can't be overshot.
- 230+ tests: property-based, metamorphic, adversarial (injection, ASR stutter, spoken digits, timezones), fuzzing, leakage guards, and a check that every number here matches the committed benchmark.

## 6. Empirical Benchmarks & Performance Metrics
Frozen synthetic sets (labels by construction, 600 calls each, seed 2026, unseen in training); 95% CIs bootstrap over templates.
- **Degraded offline (Tier 0+1, no key):** threat recall 0.47 held-out, 0.54 paraphrase, 0.25 adversarial; precision 1.00. Five-seed mean ± std 0.44±0.14, 0.58±0.01, 0.44±0.08.
- **With recorded Tier 2:** threat recall 15/15 held-out [0.51, 1.00], 26/26 paraphrase, 24/24 adversarial [0.68, 1.00]; strict precision 1.00, 0.93, 0.89; veiled threats 16/16. Human-escalation precision 0.62 → 1.00 on paraphrases.
- **Speed:** 336 calls/s offline, 275 with Tier 2 (one core); per-turn decision p99 14 ms; LLM p95 2.80 s. 100k-call stress test: 202 calls/s with store writes, 270 MB peak.
- **Cost:** 72% of calls routed to the LLM, $20/day at 100k calls; total API spend $1.57.
- **Environment:** Intel Raptor Lake (20 threads), 15.6 GB RAM, Windows 11, Linux containers (amd64; arm64 under QEMU), Python 3.12.15. 88–118 s clean build+run over five runs on a ~2 MB/s link, mostly download time; well under the 3-minute limit.

## 7. Trade-Off Analysis & Scalability Limits
- **Trade-offs:** static embeddings over contextual bge-small (equal AP, about 500× faster); a committed, sha-pinned model over build-time training.
- **At 10× (1M calls/day):**
  - *LLM spend and rate limits* (about $200/day): rate-limit-aware async workers, the Batch API for post-call audits, a self-hosted judge.
  - *SQLite single writer:* Postgres or ClickHouse partitioned by content hash.
  - *Single process:* stateless workers behind Kafka partitioned by call ID; the 1% QA sample tightens to ±0.3 pp per week.

## 8. AI Assistance Audit Log
Claude Opus 5.5 (Claude Code) was used throughout; 31 documented mistakes are in `AI_AUDIT_LOG.md`.
- **#10:** a stuttered Aadhaar was half-redacted, leaking PII; an invariant test caught it, and redaction is now greedy.
- **#6:** "held-out" templates were near-copies of training wording; Jaccard leakage tests caught them.
- **#19:** `load_dotenv()` searched upward and loaded the real API key into tests; it now reads only `./.env`.
- **#28:** the documented 53 s clean build was stale (actually 104 s); one base image and hash-locked pip install cut 14 s.
