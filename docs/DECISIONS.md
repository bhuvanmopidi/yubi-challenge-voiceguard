# Design Decisions (ADR log)

Short records of the important choices: the context, the decision, the alternatives we
rejected, and the consequences. New entries go at the bottom.

---

## ADR-001: Python 3.12 + uv lockfile

- **Context:** About 2.5 days to build. We need ML/stats libraries and strict reproducibility.
- **Decision:** Python 3.12. Exact `==` pins in `pyproject.toml`, and `uv.lock` with hashes for
  the full dependency tree. Docker builds install the hash-locked export of it (ADR-043).
- **Rejected:** Rust or Go would be faster per call, but our workload (about 1.2 calls/s on
  average) is nowhere near CPU-bound in Python, and they would cost days. pip +
  requirements.txt has no lockfile hashes by default and resolves more slowly.
- **Consequence:** If the throughput target grows by 100×, Tier 0 is a pure function and can be
  ported later without changing the contracts.

## ADR-002: Transcripts in, not audio

- **Context:** The graders must run everything in under 3 minutes in a container. ASR models
  are large and slow on CPU.
- **Decision:** The input is a transcript plus platform events. Audio is a documented adapter
  that would produce the same `Call` object.
- **Consequence:** We still model voice-specific problems (spoken digits, ASR noise,
  `asr_confidence`) in the text layer.

## ADR-003: Strict where rules depend on it, tolerant elsewhere

- **Context:** The graders will send data we have never seen.
- **Decision:** Reject what would make a verdict *wrong*: naive timestamps, unknown timezones,
  turns out of order, events pointing to turns that don't exist. Allow unknown extra fields.
  The event `type` is an open string.
- **Rejected:** `extra="forbid"` would reject a whole call because a vendor added one field.
  Fully lenient parsing would let us evaluate rules on corrupted ordering and report a
  confident but wrong verdict.

## ADR-004: Fail-closed: bad input → `UNVERIFIED`, never dropped, never `PASS`

- **Context:** In compliance work, a silent miss is worse than a loud "could not check".
- **Decision:** Every input record maps to exactly one output verdict. Records we can't parse
  get `UNVERIFIED` with reasons, `source=system`, and the input line number.
- **Consequence:** The counts always reconcile: `valid + rejected == non-blank input records`.
  This is tested on random bytes.

## ADR-005: Content hash for idempotency (canonical JSON, SHA-256)

- **Decision:** `input_sha256` is the SHA-256 of JSON with keys sorted and no whitespace. The
  same call re-sent in a different key order hashes the same.
- **Use later:** the idempotency key is `(call_id, policy_version)`. The hash detects a
  *changed* re-submission under the same `call_id`. It is also the cache key for recorded LLM
  verdicts.

## ADR-006: Separate `started_at` (instant) and `customer_timezone` (wall clock)

- **Context:** RBI recovery norms are about the customer's local time (08:00–19:00).
- **Decision:** `started_at` must include an offset. The window is checked in
  `customer_timezone` (IANA, default `Asia/Kolkata`). We bundle the `tzdata` package because
  Windows and slim containers don't ship a timezone database.

## ADR-007: Rules are data, grouped into a small set of *kinds*

- **Context:** The brief disqualifies hardcoded logic. Policies change more often than code.
- **Decision:** A YAML policy pack lists the rules. Each rule has a `kind` (`calling_window`,
  `opening_disclosure`, `precedence`, `pii_exposure`, `response_obligation`, `semantic`) and
  `params`. The engine implements one monitor per *kind*, not one per rule.
  `effective_version = version + sha256[:8]` of the file, so an edited pack can never reuse an
  old version, which matters for idempotency keys.
- **Rejected:** one Python function per rule (doesn't scale, every policy change needs a code
  change); a full temporal-logic language (too much to build and defend in 2.5 days; our six
  kinds are the patterns that actually appear in this domain's regulations).
- **Consequence:** `extra="forbid"` on rules: a typo in the policy file fails loudly at load.

## ADR-008: Synthetic data with labels known by construction

- **Context:** No public labelled corpus exists. Labelling with an LLM would make the
  evaluation circular if we also use an LLM judge.
- **Decision:** Scripted scenarios decide the ground truth first, then render text. Labels
  are written to separate files the engine never reads.
- **Trade-off:** Scripted conversations are cleaner than real ones, so scores are an upper
  bound. That's why we add held-out families, LLM paraphrases and adversarial mutators, and
  report the gap.

## ADR-009: Three template families with automated leakage guards

- **Decision:** `train` is the only family used to build detectors. `heldout` (written
  separately in different styles) and `paraphrase_llm` (LLM rewordings) are only used for
  evaluation. Tests enforce exact disjointness and a Jaccard ceiling of 0.5.
- **Why both held-out kinds:** `heldout` tests new *phrasing styles* (Hinglish, indirect
  threats). `paraphrase_llm` tests *the same meaning in new words*, which isolates how much
  we depend on the exact wording.

## ADR-010: PII detection anchored on checksums

- **Decision:** An identifier is PII only if it passes its checksum or format check (Verhoeff
  for Aadhaar, Luhn for cards, PAN structure). Generator and detector share `checksums.py`.
- **Why:** A random 12-digit number passes Verhoeff only 1 time in 10, so ticket and reference
  numbers stop causing false alarms. Verhoeff also catches every single-digit error and every
  adjacent swap (property-tested), so a mistyped or misheard Aadhaar isn't a real one.
- **Shared-code concern:** If the checksum code were wrong, generator and detector would agree
  on the same wrong answer. That's why the checksums are tested against published reference
  values and mathematical properties, not just against the generator.

## ADR-011: Calling window is half-open `[08:00, 19:00)` in customer local time, outbound only

- See docs/POLICIES.md ("Interpretation decisions"). The window is set in `params`, so it's a
  one-line change.

## ADR-012: The container runs as root

- **Why:** On Linux, `docker run -v "$(pwd)/out:/app/out"` creates a missing `out/` owned by
  root, and a fixed non-root user (e.g. UID 10001) can't write to it. The one-command run
  would fail with "permission denied" (AI_AUDIT_LOG #5).
- **Alternative (for hardened deployments):** run as the host user with
  `docker run --user "$(id -u):$(id -g)" -v "$(pwd)/out:/app/out" voiceguard`, or write to a
  named volume instead of a bind mount.

## ADR-013: Verdict precedence FAIL > UNVERIFIED > NEEDS_REVIEW > PASS, with per-rule coverage

- **Decision:** A confirmed violation always surfaces as `FAIL`. A rule error makes `PASS`
  impossible. Each verdict carries `rule_coverage` (`checked` / `not_applicable` / `error`).
- **Rejected:** "UNVERIFIED wins over FAIL" would hide a proven violation behind an unrelated
  crash. A single boolean "passed" can't show *what* was checked.

## ADR-014: Detection is precise; redaction is greedy

- **Context:** The two have opposite costs. A false *violation* wastes reviewer time; a
  missed *redaction* leaks personal data permanently.
- **Decision:** Violations need a checksum-valid identifier (Verhoeff / Luhn + card-network
  prefix and length). Redaction masks the whole token run around any identifier, plus any
  run of ≥ 8 digits or PAN-shaped text, valid or not.
- **Found by:** the privacy invariant test (AI_AUDIT_LOG #10).

## ADR-015: Stutter-repaired PII matches are *uncertain* (NEEDS_REVIEW), not FAIL

- **Why:** Each repair candidate is another roughly 1-in-10 chance that a random number passes
  a checksum. Evidence that needed repair is weaker, so a human confirms it
  (AI_AUDIT_LOG #9).

## ADR-016: Lexicon frozen before held-out evaluation; lexical baseline kept for comparison

- **Decision:** `lexicons/v1.yaml` was written from the train family only and committed
  (`005039c`) before any held-out run. Semantic rules use a *lexical baseline* in P2. P3
  adds a calibrated classifier, and the baseline stays as the comparison point.
- **Disclosure:** The same author (AI-assisted) wrote the held-out templates, so complete
  "blindness" can't be claimed. The safeguards are the frozen commit, the leakage tests,
  and reporting a fresh, never-inspected seed in final benchmarks (ADR-017).

## ADR-017: Development seed vs reporting seed

- **Context:** P2 error analysis looked at individual adversarial calls from seed 7 to find
  bugs (#9, #10). The fixes were general (checksum logic, redaction policy), but seed 7's
  adversarial numbers are now slightly optimistic.
- **Decision:** Seed 7 is the *development* seed. Final benchmarks (P6) use a fresh seed
  that was never inspected, and report both.

## ADR-018: Tier 1 = static embeddings + char n-grams + logistic regression

- **Chosen by** leave-one-family-out validation on train-side families only (docs/TIER1.md
  §1): 0.948 mean AP, the same as contextual bge-small (0.950) and about 500× faster. No torch.
- **Rejected:** bge-small via ONNX (about 190 sentences/s → breaks the 3-minute run);
  potion-multilingual-128M (512 MB); TF-IDF alone (0.903; no notion of meaning).
- **Model supply chain:** vendored in `models/`, pinned revision, sha256 manifest checked at
  every load. No network at build or run time for the model.

## ADR-019: ~~Train Tier 1 during the Docker build~~ (SUPERSEDED by ADR-023 in P4)

- P3 decision: `RUN voiceguard train` in the Dockerfile (+22 s build).
- **Correction (P4, AI_AUDIT_LOG #16):** P3 stated that Windows and Linux pickles "differ
  byte-for-byte but predictions are identical", implying that was the only source of hash
  differences. In fact retraining changed the hash **even on the same machine**: wall-clock
  training time was stored inside the pickle, and the lexicon vocabulary was pickled as a
  hash-ordered `frozenset`. Both are fixed. Same-machine retraining is now byte-identical.
  Across OSes the bytes still differ (float last-bit differences, ≤ 1.1e-16 in thresholds),
  with identical probe scores.

## ADR-020: Cross-family conformal calibration with three explicit policy knobs (α, β, ρ)

- See docs/TIER1.md §3 and AI_AUDIT_LOG #12/#13. Knobs are per turn and set a priori:
  β = 0.0005 (auto-FAIL false alarms), α = 0.05 (miss target), ρ = 0.005 (review budget;
  binding wins over α, and the achieved recall is reported).

## ADR-021: Tier 1 is required, not optional, once configured

- If the artifact is missing or tampered with, dependent rules report `error` and calls are
  `UNVERIFIED`. The engine never silently falls back to the weaker lexicon. The lexical-only
  mode exists only when explicitly requested (`tier1_dir=None`), for baselines and Tier 0
  tests.
- The model hash is part of `policy_version`, so a model change invalidates idempotency keys.

## ADR-022: Tier 2 (LLM judge) deferred to P4

- P3 ended with the evidence that Tier 2 is needed: veiled and Hinglish threats are beyond
  a bag-of-token model. Tier 2 will consume only review-band calls (about 1–2% of calls),
  with recorded real verdicts shipped as a cache and every finding tagged live / cache / mock.

## ADR-023: Commit the trained Tier 1 model, pinned by sha256 in code

- **Why:** Training inside the Docker build cost about 22 s of a 3-minute budget, and made
  the model depend on the build host. Clean build + run went 128 s → **56.7 s** after
  removing it (together with batch scoring, ADR-024).
- **How:** `models/tier1/{model.pkl,manifest.json}` are committed.
  `voiceguard.tier1.PINNED_MODEL_SHA256` must equal the file's sha256, or the engine fails
  closed. Changing the model therefore always shows up as a code diff. `make train`
  (or `make train-docker`) reproduces it.
- **Reproducibility contract (tested):** same platform and library versions → byte-identical
  sha. Different OS → identical probe scores (|Δ| ≤ 1e-6; measured 0.0) and thresholds.
- **pickle risk:** acceptable only because the file is self-produced, committed, reviewed by
  hash pin, and verified before every load.

## ADR-024: Batch Tier 1 scoring per 256-call chunk

- One TF-IDF transform + one embedding batch + one matrix product per head per chunk,
  instead of per call. Throughput about 120 → **about 550 calls/s** per core. Verdicts are
  unchanged (records are still audited one by one, in order).

## ADR-025: Tier 2 = Claude Haiku judge on review-band findings, fail-closed

- Model pinned (`claude-haiku-5-5`). Structured output; verbatim-quote verification; the
  transcript passed as escaped JSON data; greedy redaction before sending (docs/TIER2.md).
- Applied **per finding**: review-band semantic findings are judged even on calls already
  FAIL for other rules (rule attribution, threat recall).
- Errors, timeouts, refusals, truncation, missing decisions and the budget cap → rule
  `error` → UNVERIFIED (or FAIL if something else is confirmed, ADR-013). Never PASS.

## ADR-026: Offline mock ABSTAINS; it never decides

- With no recorded judgement and no key, the mock leaves the finding at NEEDS_REVIEW and is
  labelled `llm_mock`. A mock that confirmed or cleared would make offline runs look better
  than they are.

## ADR-027: Secrets

- `.env` ignored in git and Docker before any API code existed; `.env.example` committed;
  key loaded only in live mode via python-dotenv; never logged; never baked into the image;
  live mode is opt-in with `docker run --env-file .env -e VOICEGUARD_TIER2=live`.

## ADR-028: Two thresholds: an LLM screening band below the human review band

- **Bands per semantic turn:** confirm (auto-FAIL) ≥ t_confirm > **review** ≥ t_low >
  **screen** ≥ t_screen > clean. Screen and review go to the LLM judge. If the judge
  abstains or its quote is rejected, review items go to humans and **screen-only items are
  dropped**. With Tier 2 off, behaviour is identical to Tier 0+1.
- **t_screen** is chosen on **out-of-family calibration** scores to keep 95% of positives
  (split-conformal lower quantile). No test data is used.
- **Finding:** at 95% the screen falls to p ≈ 0.001 and routes **about 97% of calls**: on
  unseen wording Tier 1 ranks threats too weakly (out-of-family AP about 0.63) to filter at
  that recall. The trade-off curve (calibration only, `scripts/screening_curve.py`):
  80% → 46% of calls ($15/day at 100k) · 85% → 76% ($25) · 90% → 88% ($29) ·
  95% → 97% ($32/day ≈ $970/month at the measured $0.00033 per judged call).
- **Trade-off accepted:** with a Haiku-class judge, judging nearly every call costs about
  $32/day at the brief's 100k calls/day. In this design Tier 1's job shifts from *filtering*
  to *pre-sorting*: auto-FAIL the obvious, give the judge a hint, and decide what humans see.

## ADR-029: Training-stability study and a model-selection rule fixed in advance

- 5 seeds (7, 11, 23, 42, 101) of the full training pipeline; violation templates expanded to
  25–27 per family from the RBI banned-recovery-practices list (plus SEBI assured-return
  claims) and contrastive hard negatives.
- **Rule (committed in `ef46395` before any seed ran):** ship the seed with the **median
  out-of-family calibration AP** for THREAT_COERCION. Result: seed 42 (APs 0.557, 0.570,
  **0.635**, 0.651, 0.697).
- Test scores are reported as mean ± std only; they are never used to choose.

## ADR-030: Parallel recording with reserved worst-case cost

- `llm-record` runs 8 parallel calls. Each call atomically **reserves** its worst-case cost
  (estimated input + max_tokens output) before sending and releases it afterwards, so
  concurrent calls can't jointly cross the cap (tested with 10 threads against a budget for 3).
  The first BudgetExceeded stops all further sends.

## ADR-031: Risk-based Tier 2 routing per use case (config, not code)

- `tier2_screening.by_use_case` in the policy pack: collections 0.95, KYC / wealth / other
  0.80 calibration recall. Each threshold comes from the same out-of-family calibration
  scores (`screen_thresholds` in the manifest).
- Result: 69% of calls routed (measured), $0.20 per 1k calls, about $20/day at 100k,
  vs 97% and about $32/day for 95% everywhere.

## ADR-032: Labels stay frozen; ambiguous cases reported both ways

- The "persistent contact after opt-out" pattern is reported under strict and
  harassment-inclusive precision. Relabelling after seeing results would be fitting the
  evaluation to the model.

## ADR-033: Streaming mode = same engine, flushed per call, no broker

- `voiceguard stream` (stdin or `--follow`) reuses `parse_line` and `pipeline._Run`, so
  streaming and batch produce byte-identical verdicts (tested). It does single-call scoring
  for latency. A broker consumer would call `audit_stream` with its message iterator.

## ADR-034: Provider-agnostic judge backend

- `JudgeBackend` protocol (`complete(system, user) -> BackendReply`). All safety logic stays in
  the judge. `model_id` is in the cache key, so providers never share judgements.

## ADR-035: PASS sampling audit, content-seeded

- `sha256(seed:content-hash) < rate`: deterministic and reproducible, yet unpredictable
  without the seed. Only PASS verdicts are sampled. The false-negative rate is estimated
  with a Wilson CI, and the estimator was validated against known truth at a 25% sample.

## ADR-036: Regulation reference on every rule and finding

- `source:` is required by the policy schema and copied into `Finding.regulation_ref`.
  "Internal policy" is stated explicitly where no regulation mandates the rule.

## ADR-037: Word-list (lexicon) hits go to the LLM judge when it's available

- **Motivated by AI_AUDIT_LOG #21:** the frozen pattern `call … manager` auto-FAILed the benign
  "I am forwarding your call to the duty manager", and the judge could never correct it.
- **Change (general, not tuning):** semantic lexicon findings carry `band="lexicon"`. With Tier
  2: confirmed → FAIL with the LLM's verified quote; cleared → dropped; abstained or rejected
  quote → still FAIL. Offline (no Tier 2): FAIL exactly as before. The lexicon itself is
  untouched.
- **Measured (seed 2026, with recorded Tier 2, strict):** threat precision on familiar wording
  0.913 → **1.000** (fp 2 → 0); held-out / paraphrase / adversarial unchanged (no lexicon
  false positives there); recall unchanged on all four sets. Ablation switch:
  `Engine(lexicon_to_judge=False)`.

## ADR-038: Durable verdict store keyed on (content sha256, policy_version)

- SQLite (WAL), PRIMARY KEY on both columns, `INSERT OR IGNORE`. A content edit or any policy,
  model or prompt change → a new key → a re-audit. The same content under the same policy
  → reuse (tested across "processes", and with 12 concurrent writers → exactly 1 row).
- At 10×: Postgres or ClickHouse with the same composite key, partitioned by content hash.

## ADR-039: Confidence intervals grouped by template, made conservative

- Calls generated from the same template aren't independent evidence. Benchmark CIs come from
  a cluster bootstrap over templates, widened to a Wilson interval on the template count when
  that is wider. A plain bootstrap collapses to [1, 1] when all 4 held-out threat templates are
  caught (AI_AUDIT_LOG #22). Headline held-out threat recall with Tier 2: 1.00 [0.51, 1.00],
  replacing the call-level [0.80, 1.00] reported in P4b/P5.

## ADR-040: Submission freeze = commit A (code) + commit B (SHA only)

- A commit can't contain its own hash (the hash depends on the content). So: freeze all
  code, data and docs in **commit A**; then **commit B** changes only one line of
  SUBMISSION.md, writing A's SHA into "Target Commit Hash". B is what gets submitted and
  checked out by the graders. It's identical to A except for that line, which the word-count
  and template tests still validate.

## ADR-041: The LLM confirms human-escalation triggers (the #21 pattern applied to triggers)

- **Motivated by the study-pack finding (pre-defense review):** HUMAN_ESCALATION precision was
  0.62 on LLM paraphrases. All 28 false positives came from one template, "Is this a real
  human I'm speaking to?": a *question* about the agent that the trigger detector (lexicon OR
  Tier 1 confirm band) read as a *request* for a human. Triggers never reached the LLM, so
  nothing could correct them.
- **Change:** rules with `llm_confirm_trigger: true` (HUMAN_ESCALATION) tag their obligation
  findings `band="trigger"`. With Tier 2 available, a separate **trigger-confirmation task**
  asks only "did the CUSTOMER really ask for a human at this turn?" (structured output, verbatim
  quote that must come from that **customer** turn). Cleared → the violation is dropped;
  confirmed / abstained / rejected quote → it stands, exactly as offline; error → rule
  `error` (never PASS). Whether the agent complied is still decided deterministically from
  platform events.
- **Why a separate prompt:** adding HUMAN_ESCALATION to the existing judge prompt would change
  the system prompt, and so every cache key: all 5,225 recorded judgements would be invalidated and
  re-recording would exceed the $2 cap. The trigger task has its own system prompt, prompt version
  (`trigger-v1`) and cache namespace; existing judgements are untouched (tested).
- **Measured (seed 2026 ×1, with recorded Tier 2):** HUMAN_ESCALATION precision paraphrase
  0.616 → **1.000** (28 → 0 false positives), adversarial 0.780 → **1.000** (11 → 0); familiar and
  held-out unchanged at 1.000; **recall unchanged on all four sets**. Offline (Tier 0+1) is
  identical to before. The LLM confirmed 150 real requests and cleared 43 false ones. 393
  recordings, $0.074 (ledger $1.566). Ablation: `Engine(trigger_to_judge=False)`.
- **Remaining limit:** the 4 held-out misses are Hinglish requests the trigger never detects,
  so they never reach the LLM. That's a recall problem for the multilingual roadmap item.
- **Versioning:** `trigger-v1` is part of `policy_version` when trigger confirmation is on
  (`…+judge-v1+trigger-v1`), so a prompt edit can never replay stale stored verdicts
  (AI_AUDIT_LOG #25).
- **Throughput:** the regenerated report shows about 250 calls/s per core vs about 450 in P6. The
  committed P6 code measured the same (294 / 247 / 92) on the same laptop the same day,
  so this is machine variance, not P7. Trigger confirmation reads from the cache and only
  runs on calls that already have an escalation finding.

## ADR-042: Hardening round: per-rule degradation, config-only rules, stress test

- **Per-rule degradation instead of rejection** (`adapt.py`): a missing or invalid metadata fact
  makes only the rules that need it `unverifiable`, and the call can't PASS. Rejecting the whole
  call threw away evidence: a threat in a call with a naive timestamp became `UNVERIFIED`
  instead of `FAIL`. Values are never guessed: no default timezone for a naive timestamp, and
  an unknown speaker label still rejects.
- **Aliases are by name only**, mapped before strict validation, so the strict schema still
  guards everything the rules read.
- **Use case is an open slug declared in the pack** instead of a Python enum, so a new use case
  is config-only. An undeclared one screens at the most cautious Tier 2 recall.
- **Config-only rules:** word-list fallback for names with no Tier 1 head (a known head with a
  broken model still fails closed); statements as obligation satisfiers; YAML identifier
  types; every monitor validates its params at startup. Verified by applying five recipes
  on a throwaway branch with YAML edits only (notes kept with the defence prep).
- **Training expansion not adopted** (TIER1.md §8): 3× data from the same families lowered
  calibration AP (0.635 → 0.613). The limit is template diversity, not volume.
- **100k stress test** (ARCHITECTURE.md): 202 calls/s, 270 MB peak, 100,000 verdicts for 100,000
  lines, no crash, idempotent re-run from the store.

## ADR-043: The image installs a hash-locked pip export of uv.lock

- **Context:** the clean-room build was 103.6 s against a 90 s target, bandwidth-bound
  (AI_AUDIT_LOG #28). A separate uv base image costs 22 MB of download per clean build.
- **Decision:** `uv.lock` stays the source of truth (local dev, `make lock`). The image installs
  `requirements.lock` (its export, every wheel sha256-pinned) with
  `pip install --no-deps --no-compile --require-hashes`, without `ruff` (lint only) and `hf_xet`
  (download accelerator; the embedding model is vendored). Python compiles bytecode lazily
  (about 1.5 s more per run, about 15 s less per clean build).
- **Guard:** `tests/test_lockfile.py` fails if the two lockfiles disagree on any version or
  if a locked package is missing outside the two documented exclusions.
