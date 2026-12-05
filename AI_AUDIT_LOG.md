# AI Assistance Audit Log

**AI tools used:** Claude Code (Claude Opus 5.5) as a pair-programmer for scaffolding, code,
tests and documentation. Every architectural decision was reviewed and accepted or changed by
the candidate. Each change was verified by running the test suite and, where relevant, by a
manual adversarial probe.

This log records every time the AI produced flawed logic, a wrong assumption or a bug: what
was wrong, how we found it, and the fix. Entries are in chronological order. SUBMISSION.md §8
summarises the most significant ones.

| # | Phase | Severity | Summary |
|---|---|---|---|
| 1 | P0 | low | Build config pointed to a README that didn't exist yet |
| 2 | P0 | **high** | "Never-crash" ingest crashed on valid-but-hostile JSON |
| 3 | P0 | low | JSON error column was always reported as `col 1` |
| 4 | P0 | low | A shell `sed` edit produced a syntax error |
| 5 | P0 | **high** | Non-root container user could not write the `./out` bind mount on Linux |
| 6 | P1 | **high** | "Held-out" templates included near-copies of train templates (leakage) |
| 7 | P1 | medium | A ground-truth test checked the wrong thing (flagged customer-spoken PII) |
| 8 | P2 | low | Scripted edit wrote NUL bytes into Python source (repeat of #4) |
| 9 | P2 | **high** | "Stutter repair" claimed zero false positives; it multiplied them |
| 10 | P2 | **critical** | Privacy leak: a repeated identifier was only half-redacted in verdict output |
| 11 | P3 | **high** | New TRAIN templates leaked evaluation wording (the reverse of #6) |
| 12 | P3 | **high** | Calibrating on same-template data: scores saturated to 0/1, conformal bands collapsed |
| 13 | P3 | **high** | False-alarm budget set per turn while humans review per call (about 6× error) |
| 14 | P3 | low | Heredoc escaping broke `print("\n…")` strings again (third time) |
| 15 | P3 | medium | A statistical guarantee was tested as if it held on every single draw: flaky test |
| 16 | P4 | **high** | Model hash changed on every retrain (time + set order in pickle); P3 claim corrected |
| 17 | P4 | low | Unreadable `if True:` scaffolding in a refactor (rewritten) |
| 18 | P4b | medium | Helper inserted mid-class turned a method into a dead nested function |
| 19 | P4b | **high** | `load_dotenv()` searched upward and loaded the real key into the test process |
| 20 | P5 | medium | Audit trail hard-coded the Claude model ID for any judge backend |
| 21 | P5 | medium | Frozen lexicon misfires on a benign hard negative; lexicon hits bypass Tier 2 |
| 22 | P6 | **high** | Template-bootstrap CI degenerated to [1, 1] on 4 templates (and earlier call-level CIs were too narrow) |
| 23 | P6 | low | A test overwrote its own input file |
| 24 | P6 | **high** | Container test suite failed: test read a file the image didn't contain |

---

### #1: `pyproject.toml` referenced a missing README (P0)
- **What was wrong:** The AI wrote `readme = "README.md"` into `pyproject.toml` before
  README.md existed. `uv sync` then failed while building the editable package
  (`OSError: Readme file does not exist`).
- **How found:** The first `uv sync` failed.
- **Fix:** Wrote the README before building. Lesson: build metadata is validated eagerly by
  hatchling, so referenced files must exist.

### #2: "Never-crash" ingest crashed on hostile but valid JSON (P0), the significant one
- **What was wrong:** The first version of `ingest.py` caught only `json.JSONDecodeError` and
  `UnicodeDecodeError` around `json.loads`. The AI assumed these were the only ways parsing
  could fail. That's false:
  - a 5,000-digit integer is valid JSON, but since Python 3.11 `json.loads` raises
    `ValueError: Exceeds the limit (4300 digits)` (an anti-DoS limit on int parsing);
  - 100,000 nested `[` brackets raise `RecursionError`.
  Either one stopped the **whole batch**. That directly broke the contract we promised: "bad
  input becomes UNVERIFIED and never crashes". Graders running adversarial data could have
  taken down the run with a single line.
- **How found:** After the happy-path tests passed, we probed the system with deliberately
  hostile input instead of trusting the happy-path tests. The traceback confirmed the crash.
- **Fix (two layers):**
  1. Specific handling: catch `ValueError` and `RecursionError` at parse time, and report
     `unparseable JSON value: <ErrorType>`.
  2. Safety net: `validate_record` wraps all per-record work. Any unexpected exception becomes
     an `IngestError` for that record only.
  Regression tests: `test_hostile_json_values_do_not_crash` and
  `test_hostile_json_file_does_not_crash`.
- **Lesson:** "Never crash" is a claim about *all* inputs. The original property-based test
  used small random values, which can't produce 4,300-digit integers or deep nesting. Size
  limits need explicit edge-case tests alongside the fuzzing.

### #3: JSON error column always `col 1` (P0)
- **What was wrong:** Each JSONL line was parsed with its trailing `\n` still attached. For
  truncated JSON, the parser reached the newline and reported "line 2, column 1", so every
  error said `col 1`, which is useless for debugging the grader's data.
- **How found:** While checking that the rejection examples in `docs/INPUT_FORMAT.md` matched
  the real output.
- **Fix:** Strip `\r\n` before `json.loads`. Regression test
  `test_json_error_column_points_at_real_position`.

### #4: A shell edit corrupted a source file (P0)
- **What was wrong:** The AI applied fix #3 with `sed`. The `\r\n` escape was interpreted by
  the shell and turned into a literal newline in the middle of a string, which is a
  `SyntaxError`.
- **How found:** The next CLI run failed on import.
- **Fix:** Re-applied the change with an exact-match file edit. Process rule from now on:
  multi-character escapes are edited with the editor tool, not with `sed`.

### #5: Non-root container user broke the `./out` bind mount on Linux (P0, found at start of P1)
- **What was wrong:** The AI hardened the Dockerfile with `USER app` (UID 10001). On a Linux
  host, `docker run -v "$(pwd)/out:/app/out"` creates a missing `out/` owned by root, and UID
  10001 can't write to it. The pipeline would fail with "permission denied" exactly when the
  graders ran the one-command routine. Docker Desktop (Windows/macOS) hides this because it
  remaps file ownership, so it wouldn't show up when testing on the developer's machine.
- **How found:** Reviewing the documented `docker run` commands while adding the no-`make`
  fallback.
- **Fix:** Removed the custom user (the candidate's direction: keep the Dockerfile simple and
  standard). The trade-off is a small loss of container hardening, in exchange for the
  one-command run working on every host. In production we'd use a writable named volume or
  `--user $(id -u):$(id -g)` instead.

### #6: "Held-out" templates leaked train wording (P1), significant for the overfitting claim
- **What was wrong:** The AI wrote the `heldout` and `paraphrase_llm` banks, described them as
  independent of `train`, and they weren't entirely:
  - `paraphrase_llm.c_confirm_name: "That's me, yes."` is the train sentence
    `"Yes, that's me."` reordered (word-set overlap 1.0);
  - `heldout.c_give_id: "Here it is: {pii}."` vs train `"It is {pii}."` (overlap 0.67);
  - `"What's this about?"` appeared word for word in **both** held-out families;
  - five more pairs had overlap of 0.45–0.6 (e.g. `"Are you a machine?"` vs `"Are you a robot?"`).
  Left in place, these would have inflated held-out scores, the exact overfitting the brief
  penalises and the candidate had explicitly warned about.
- **How found:** We wrote leakage-guard tests *before* trusting the banks: no exact
  duplicates across families, and a word-set Jaccard ceiling against train templates in the
  same slot. Three tests failed on the first run.
- **Fix:** Rewrote all 8 offending templates (every pair above 0.45, not just the ones over
  the threshold), then **tightened** the ceiling from 0.6 to 0.5 so it keeps a safety margin.
- **Lesson:** "I wrote these separately" isn't evidence. The separation has to be measured,
  and the measurement has to run in CI.

### #7: A ground-truth test checked the wrong thing (P1)
- **What was wrong:** The AI's first test for the reference-number hard negative scanned
  *every* turn of a call for a checksum-valid 12-digit number. It failed on a call where the
  **customer** read out their own (valid) Aadhaar, which is legitimate and correctly unlabelled.
  The generator was right; the test's assumption was wrong.
- **How found:** The test failed. We inspected the failing number and traced it to a customer
  turn instead of loosening the assertion.
- **Fix:** Replaced it with two sharper tests: (a) reference numbers from the context
  generator never pass the Aadhaar checksum (500 seeds), and (b) a **label-completeness**
  test: every *agent* turn containing a checksum-valid identifier must be labelled
  `PII_EXPOSURE`. (b) is a stronger guarantee than the original test was meant to give.

### #8: Scripted edit wrote NUL bytes into a source file (P2), a repeat of #4
- **What was wrong:** The AI patched `policy/models.py` through a Python heredoc and wrote
  `b"\0lexicons\0"`. The escaping went through two layers of quoting and produced real NUL
  bytes in the source file. It broke its own process rule from #4.
- **How found:** The file was reported as binary when re-read for verification.
- **Fix:** Stripped the NULs and re-applied the change with the editor tool. The separator
  is now a printable `"\n--- lexicons ---\n"`. Process rule, restated and now followed:
  **any** text containing backslash escapes is edited with the editor tool, never through a
  shell or heredoc. (Even writing this log entry through a heredoc mangled the escapes once.)

### #9: Stutter repair "adds no false positives". It does (P2)
- **What was wrong:** To handle ASR stutters ("four four five"), the AI's PII detector
  retried each digit run with one repeated digit removed. Its docstring claimed that "the
  checksum still has to pass, so this adds recall without adding false positives". The
  maths says otherwise: each candidate is an independent ~1-in-10 chance of passing
  Verhoeff or Luhn, so a stuttered 12-digit *ticket number* with three repeated digits had
  roughly a 27% chance of becoming a confirmed "Aadhaar". Separately, the card check
  accepted any 13–19-digit Luhn-valid number starting 2–6, so a stuttered 14-digit
  reference number passed as a card.
- **How found:** Error analysis of the first end-to-end run. All 3 PII false positives on
  the adversarial split were stuttered reference numbers.
- **Fix:** (1) A repaired match is now **uncertain** (`NEEDS_REVIEW`, confidence 0.5),
  never a confirmed FAIL (ADR-015). (2) Repair works on repeated *words*, which is what an
  ASR stutter actually is, not repeated digits. (3) Cards need Luhn + a real network prefix
  (IIN) + that network's length; obsolete 13-digit Visa removed. The generator was updated
  to issue real-prefix cards. Adversarial PII precision went from 0.969 to 1.000.
- **Disclosure:** This analysis looked at test-split calls (seed 7). The fixes are general,
  but that's why final numbers will use a fresh seed (ADR-017).

### #10: Privacy leak: a repeated identifier was only half-redacted (P2), the most serious so far
- **What was wrong:** Evidence excerpts were redacted by masking exactly the detected
  identifier span. When ASR repeated a whole number ("529581967003 529581967003"), stutter
  repair matched **one** copy, so only one copy was masked. The other appeared in clear text
  in `verdicts.jsonl`: an audit tool leaking the PII it exists to protect.
- **How found:** The invariant test `test_invariant_no_raw_identifier_in_any_verdict`, run
  over the adversarial split, failed on the first run and printed the leaked excerpt.
- **Fix:** Redaction no longer depends on the precise detector. It masks the whole token run
  around any identifier, plus any run of ≥ 8 digits or PAN-shaped text, even if it fails
  checksums (ADR-014: precise detection, greedy redaction). Regression tests:
  `test_redaction_masks_stuttered_duplicate_identifiers`,
  `test_redaction_is_greedier_than_detection`.
- **Lesson:** Using one detector for two jobs with opposite error costs was the root
  cause. Privacy guarantees need their own, more conservative mechanism, and an invariant
  test over adversarial data, not just unit examples.

### #11: New TRAIN templates leaked evaluation wording (P3), the reverse of #6
- **What was wrong:** To diversify classifier training data, the AI wrote two new train-side
  families (`train_b`, `train_c`). Several templates were copies or near-copies of
  *evaluation* templates: `train_c "{dob} hai."` was identical to a held-out template,
  `"The number is {pii}."` appeared in both train_b and held-out, `"Yes yes, {first} here."`
  ≈ paraphrase `"Yes, {first} here."`, and so on (12 collisions over 3 test runs). The AI had
  written the held-out banks itself, so it had "seen the test set", and it reproduced test
  phrasing in training data without noticing.
- **How found:** The leakage-guard tests from P1, extended to compare **every** train-side
  family against **every** evaluation family.
- **Fix:** Rewrote only the *new train* templates (evaluation families stay frozen) until
  exact-disjointness and the 0.5 Jaccard ceiling passed. Violation concepts for the new
  families come from the RBI FPC list of prohibited practices, not from the held-out text.
- **Lesson:** An author who has seen the test set can't be trusted to write "independent"
  training data. The automated guard is what makes the claim checkable.

### #12: Calibrating on same-template data collapsed the conformal bands (P3)
- **What was wrong:** The AI's first calibration fitted Platt scaling and conformal thresholds
  on the `calib` split. That split comes from the same templates as `train`, so the
  classifier separated it perfectly: Platt saturated to 0/1, every head got `t_low = 1.0`,
  and no review band existed. The system would have reported total confidence in exactly
  the situations (new wording) where it should be least sure.
- **How found:** Printing the per-head thresholds after the first training run
  (`t_low = 1.000` for every head is impossible for a useful band).
- **Fix:** Cross-family out-of-fold calibration. For each train family, a fold model
  trained on the other families scores that family's calib calls, and calibration is fitted
  on those scores (`CalibratedClassifierCV(ensemble=False)` scheme, grouped by family).
- **Lesson:** Calibration data must look like deployment data. If they share templates,
  the calibration is measuring memorisation.

### #13: False-alarm budget per turn, but humans review per call (P3)
- **What was wrong:** The confirm threshold was set so that 0.2% of clean *turns* would be
  falsely flagged. A call has about 6 agent turns and threats occur in about 4% of calls,
  so per-call precision was capped near 0.7 even on familiar wording (`test_id`
  precision 0.70). The review band (α = 0.05) also reached down to p = 0.005, so routine
  turns ("Shall I arrange a transfer?") went to review.
- **How found:** Diagnosis on the **in-distribution** split: listing false-positive turns
  by generator slot.
- **Fix:** β = 0.0005, plus a review budget ρ = 0.5% of clean turns that caps how far the
  review band can reach. When the budget binds, the manifest records the recall actually
  achieved instead of claiming α. In-distribution threat precision went from 0.70 to 1.00
  and review from 9% to 2%.
- **Hygiene note:** Seed-7 held-out aggregates were viewed during this iteration. Final
  numbers therefore come from a fresh seed (2026), generated after freezing.

### #14: Heredoc escaping broke strings again (P3), the third time (see #4, #8)
- **What was wrong:** A CLI rewrite sent through a Python heredoc turned `"\n== 1. …"` into
  a real newline inside a string literal: a `SyntaxError` in six places.
- **Fix:** Each string repaired with the editor tool. The rule from #8 was violated again;
  from now on new files are written with the file-writing tool and existing files changed
  with exact-match edits. No more heredoc patches of code.

### #15: A statistical guarantee tested as if it held on every single draw (P3)
- **What was wrong:** The AI's property test asserted that, for every random calibration
  sample, the conformal threshold's false-alarm rate on fresh data was ≤ rate + 0.02. The
  split-conformal theorem is a **marginal** (average) guarantee, so a single unlucky draw can
  exceed it. The test passed locally and failed once in Docker (Hypothesis chose different
  random examples).
- **How found:** A container test run failed, then passed on rerun: a flaky test.
- **Fix:** Split into (a) a deterministic in-sample property and (b) the actual theorem:
  the average false-alarm rate over 300 fixed-seed draws is ≤ rate. Hypothesis is now
  derandomised suite-wide (`tests/conftest.py`), so every machine runs identical examples.
- **Lesson:** Test what the maths actually promises, and never let CI depend on random
  luck.

### #16: The "deterministic" model hash changed on every retrain (P4), and a wrong P3 claim
- **What was wrong:** In P3 the AI claimed training was deterministic (the test compared
  *scores*), and attributed the different Windows and Linux pickle hashes purely to the OS
  (ADR-019). Neither was the full story: the pickle contained (a) the wall-clock training
  time and (b) the lexicon vocabulary as a `frozenset`, whose order depends on per-process
  string-hash randomisation. Two trainings on the *same machine* produced different sha256s,
  so a sha256 pin, which P4 needed, could never have been reproduced.
- **How found:** Committing the model required "retraining reproduces the same hash".
  Training twice into temp folders and `cmp`-ing them failed at byte 77.
- **Fix:** Timing and host details moved out of the pickle into the manifest; sets pickled
  as sorted lists (`__getstate__`). Same-machine retraining is now byte-identical (tested).
  Windows vs Linux: probe scores identical (0.0 difference), thresholds within 1.1e-16, so
  the test allows a documented 1e-6 tolerance across platforms. ADR-019 corrected.
- **Lesson:** "Deterministic" must be tested at the level you'll rely on: bytes, not just
  outputs.

### #17: A refactor of the pipeline produced unreadable `if True:` scaffolding (P4)
- **What was wrong:** While adding batch scoring, the AI first spliced the new chunk loop into
  `pipeline.py` with `if True:` blocks to avoid re-indenting the old code. It was
  functionally fine but hard to explain in a review.
- **How found:** Read back before running.
- **Fix:** Rewrote `pipeline.py` cleanly (a small `_Run` class with `verdict_for`/`process`).
  The behaviour is covered by the existing accounting fuzz test.

### #18: A helper function inserted inside a class silently deleted a method (P4b)
- **What was wrong:** To add the LLM-routing projection, the AI inserted a module-level
  function `_llm_routing_rate` *between* two methods of `TurnClassifier`. Python then parsed
  the following, still-indented `def save(self, ...)` as a function nested inside the new
  helper (after its `return`). So `TurnClassifier.save` stopped existing, with no syntax
  error and no lint error.
- **How found:** The first 5-seed training run crashed with
  `AttributeError: 'TurnClassifier' object has no attribute 'save'` before writing anything.
- **Fix:** Moved the helper below the class. Lesson: indentation-sensitive insertions must be
  read back as a whole class, not as a diff hunk.

### #19: `load_dotenv()` found the repo's `.env` from anywhere, and leaked the key into tests (P4b)
- **What was wrong:** P4's judge called `load_dotenv()` with no path, assuming it reads `./.env`
  in the working directory. python-dotenv actually searches **upward from the calling module's
  file**, so it found the repository's real `.env` regardless of the working directory. Once
  the user created `.env`, the test "live mode without a key refuses to start" (which changes
  into an empty temp folder) started failing. Worse, that test had silently loaded the real
  API key into the test process's environment for the rest of the session. It was never
  printed or sent, but it shouldn't have been loaded at all.
- **How found:** The full test suite after `.env` appeared.
- **Fix:** `load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)`: only the working
  directory's `.env`, and an existing environment variable always wins. The test now passes
  for the right reason.
- **Lesson:** Secret loading must be explicit about *where* it reads from. Implicit search
  paths are a security bug waiting to happen.

### #20: The audit trail named the wrong model for non-Anthropic judges (P5)
- **What was wrong:** After moving Tier 2 behind a provider-agnostic `JudgeBackend`, the
  engine still wrote the constant `MODEL_ID` ("claude-haiku-5-5") into every `Adjudication`
  record. With any other backend, the verdicts would have claimed Claude made a judgement it
  didn't make. That's an audit-trail integrity bug in a compliance system.
- **How found:** The new interface test (`test_any_backend_satisfying_the_interface_works`)
  asserted `adjudication.model == "local-llama-test"` and failed.
- **Fix:** Adjudications use `self.t2.model_id` from the active backend. The constant import
  was removed from the engine.

### #21: A benign hard negative I wrote trips the lexicon I froze (P5, design finding)
- **What was wrong:** The frozen P2 threat lexicon pattern
  `(inform|tell|call|contact|notify) … (… manager …)` treats "call" as a verb. The benign
  handoff hard negative the AI added in P4, "I am forwarding your **call** to the duty
  **manager**", matches it, producing 9 confirmed threat false positives on familiar
  wording. Lexicon hits auto-FAIL without ever reaching the LLM judge, so Tier 2 can't
  correct them.
- **How found:** Read-only analysis of `test_id` false positives after recording (P5).
- **Fix:** Not changed in P5. The lexicon is frozen, and fixing it after seeing results would
  repeat the tuning-on-test problem. Documented as a known gap with the remedy (route lexicon
  hits to the judge when available) in docs/ROADMAP.md §7 and TIER2.md §12.

### #22: My confidence intervals claimed certainty from four templates (P6)
- **What was wrong:** The first benchmark CI implementation was a cluster bootstrap over
  templates. For held-out threats with Tier 2, all 4 templates were fully caught, so every
  bootstrap resample was also perfect and the CI came out as **[1.00, 1.00]**. That's a claim
  of certainty from 4 phrasings. The P4b/P5 call-level Wilson CI ([0.80, 1.00]) had the
  opposite problem: it treated 15 calls from 4 templates as 15 independent observations.
- **How found:** Reading the first benchmark output: a zero-width interval on n = 4 is
  impossible for an honest 95% CI.
- **Fix:** Report the wider of (template-cluster bootstrap, Wilson with n = number of
  templates). Held-out Tier 2 threat recall is now 1.00 [0.51, 1.00]. README and SUBMISSION
  updated. Tests: `test_template_ci_does_not_degenerate_when_every_template_succeeds` and the
  2-template clustering test.

### #23: A test wrote its output over its own input (P6)
- **What was wrong:** The first version of the durable-store test ran the second
  `audit_file` with the same path for input and output, so it read a file while truncating
  it. The assertion failed for a reason unrelated to the store.
- **How found:** The test failed. Separate in/out paths made it pass, and the store logic was
  unchanged.
- **Fix:** Distinct paths. The muddled final assertion was rewritten to test the actual
  property (a new policy_version misses the store).

### #24: The container test suite broke on a file the image didn't contain (P6)
- **What was wrong:** The new `tests/test_submission.py` reads `SUBMISSION.md` from the repo
  root, but the Dockerfile only copied `README.md` from the root. All tests passed locally,
  but `docker run voiceguard pytest` failed at collection (`FileNotFoundError:
  /app/SUBMISSION.md`). Graders running the tests in the container would have seen an error.
- **How found:** The from-scratch clean-clone check (fresh `git clone` → `docker build` →
  `docker run … pytest`) that the candidate asked for in P6.
- **Fix:** The Dockerfile copies `SUBMISSION.md` and `AI_AUDIT_LOG.md`. The clean-clone check was
  rerun and is part of the release procedure.
- **Lesson:** "Tests pass" must be checked in the environment the graders use, not only on
  the development machine.

### #25: The new trigger prompt was not part of the verdict version (P7)
- **What was wrong:** For P7 (ADR-041) I added a second LLM task with its own prompt version
  (`trigger-v1`) and put it into the trigger cache keys. I did NOT add it to `policy_version`,
  the idempotency key of the durable verdict store. Editing the trigger prompt would then
  change verdicts without changing the version, and the store would replay stale verdicts
  as if they were current: the exact failure the version is meant to prevent.
  (This release was safe only by accident: P7 also edited the policy pack, which changed
  its content hash.)
- **How found:** My own review of the regenerated benchmark header
  (`…+t2.claude-haiku-5-5.judge-v1`) before committing. The trigger version wasn't in it.
- **Fix:** The engine appends `trigger-v1` to `policy_version` when trigger confirmation is
  active (`…judge-v1+trigger-v1`). The ablation `trigger_to_judge=False` keeps the old tag.
  This is asserted in `test_policy_version_includes_model_hash`.
- **Lesson:** Whenever a new input can change a verdict, ask "is it in the version?"
  Cache keys and the verdict version are two different keys; both need it.

### #26: Three bugs in my first input-adapter draft (hardening item 1)
- **What was wrong:**
  1. The "unknown direction" reason read the value *after* removing it, so it always said `None`.
  2. `ended_at < started_at` compared ISO strings. `10:00+05:30` vs `05:00Z` sorts wrongly as
     text, so a valid end time could be dropped.
  3. `use_case` became a plain string, but `replay.py` still called `.value` on it and crashed.
- **How found:** (1) and (2) by re-reading the draft before running it. (3) by the existing
  replay test (`test_replay_marks_stop_point_and_respects_real_time_knowledge`).
- **Fix:** Capture the value before popping it, compare parsed datetimes, and use `str(use_case)`.
  An adapter property test (hypothesis, 200 random metadata/turn shapes) now checks the adapter
  never crashes and that an outbound call with no usable start time is never PASS.
- **Lesson:** Changing a field's type (enum → str) needs a search for every consumer of
  that field, not only the places the change was made.

### #27: Wrong expectations in my own checks (config-only drill and 100k stress test)
- **What was wrong:**
  1. `tests/test_config_only.py` built its test rule with the id `AI_IDENTITY_ON_ASK`, the
     same id the live-change recipe ships. Once the recipe was applied, every test in the file
     failed with "duplicate rule ids". `tests/test_adapt.py` likewise used `insurance` as its
     example of an *undeclared* use case, which recipe R4 declares.
  2. The first 100k stress run reported 2 "degraded but PASS" problems. Both were **inbound**
     calls with a naive timestamp: the calling window doesn't apply to inbound calls, so PASS
     was correct. My check, not the engine, was wrong.
  3. The stress script's peak-memory reader called `psapi.GetProcessMemoryInfo` without
     argtypes/restype and silently reported 0 MB.
- **How found:** (1) by the LIVE_CHANGES drill (applying each recipe on a throwaway branch);
  (2) by inspecting the two flagged verdicts (`rule_coverage.CALL_WINDOW = not_applicable`);
  (3) by the implausible 0.0 MB in the report.
- **Fix:** Test-only names that will never be declared (`TEST_ASK_IDENTITY`, `space_trips`).
  The stress check now fails only if a call with an `unverifiable` rule PASSes, and lists the
  explained degraded PASSes. The memory reader uses `K32GetProcessMemoryInfo` with typed
  arguments and returns NaN on failure instead of 0.
- **Lesson:** A test fixture must not squat on names the product may legitimately use, and an
  invariant check needs the same applicability logic as the code it checks.

### #28: The documented clean-build time was stale and over the target (pre-freeze QA)
- **What was wrong:** README said a clean build + run took 53.3 s, measured once in P6. A real
  clean room today (all images and build cache pruned, fresh `git clone`, the README's exact
  command) took **103.6 s**, over the 90 s target. The build is bandwidth-bound: this machine
  downloads at about 2.4 MB/s (measured with a 35 MB wheel), and the build pulled two base images
  (python + uv, 70 MB) plus about 75 MB of wheels, compiled every `.pyc`, and installed a linter
  (`ruff`) and an HF download accelerator (`hf_xet`) that the image never uses.
- **How found:** the clean-room timing asked for in pre-freeze QA. I had re-quoted the P6
  number instead of re-measuring it.
- **Fix:** one base image (`python:slim`, multi-arch digest); dependencies from
  `requirements.lock` (exported from `uv.lock`, hash-pinned) with
  `pip install --no-deps --no-compile --require-hashes`; `ruff` and `hf_xet` excluded. Measured
  variants from the same clean state: uv+bytecode 102–104 s, uv without bytecode 91–93 s,
  pip+bytecode 96 s, **pip without bytecode 87–88 s**. `tests/test_lockfile.py` keeps
  `requirements.lock` identical to `uv.lock` (`make lock` regenerates it).
- **Lesson:** A performance number in the docs is only true when re-measured on the path the
  grader uses (clean cache, fresh clone), not carried forward from an earlier run.

### #29: A UTF-8 byte-order mark made the first record of a file or stream UNVERIFIED
- **What was wrong:** the JSONL/stream line parser decoded strict UTF-8 and handed the line to
  `json.loads`, which rejects a leading byte-order mark (BOM). Files saved by Windows Notepad,
  and anything piped from Windows PowerShell 5.1 with UTF-8 output encoding, start with one.
  So the first, perfectly valid call came out `UNVERIFIED` with no call id. `.json` files
  had the same problem (`.txt` already used `utf-8-sig`). Fail-closed held, but a valid call
  shouldn't fail on an invisible marker, and the demo would have shown it.
- **How found:** rehearsing the live demo (`Get-Content calls.jsonl | voiceguard stream`)
  for pre-freeze QA: sample-001 was PASS in batch mode but UNVERIFIED in stream mode. The
  first bytes of the pipe were `EF BB BF`.
- **Fix:** strip a leading U+FEFF before parsing a line; read `.json` as `utf-8-sig`. Tests
  cover BOM-prefixed `.jsonl`, `.json` and `.txt` and a BOM-prefixed stream line.
- **Lesson:** Test the input path the user will actually use (a Windows shell pipe), not only
  files the test suite wrote itself.

### #30: Adding words to the lexicon broke "retraining reproduces the committed model"
- **What was wrong:** `train()` builds the ASR split-word-repair vocabulary from the
  *current* lexicon. The shipped model pickles the vocabulary it was trained with, so the
  runtime is unaffected. But after a live YAML change that adds trigger/statement words
  (LIVE_CHANGES R1), retraining no longer reproduced the pinned model, and
  `test_retraining_reproduces_the_committed_model` failed. A config-only change turned the
  suite red for a reason unrelated to the change.
- **How found:** the pre-freeze QA drill, which applies each LIVE_CHANGES recipe on a throwaway
  branch and runs the FULL suite. R2–R5 were green; R1 failed only this test.
- **Fix:** `train(vocab=...)` / `voiceguard train --vocab-from DIR`. Reproduction (the test,
  `make train`, `make train-docker`) uses the shipped model's own vocabulary; a new model
  still defaults to the current lexicon.
- **Lesson:** A reproducibility check must pin *all* its inputs, including the ones that live
  in config files that are meant to change.

### #31: "Retraining reproduces the model to 1e-6" was only true on x86-64
- **What was wrong:** `test_retraining_reproduces_the_committed_model` claimed identical
  probe scores (|diff| ≤ 1e-6) on any platform. On linux/arm64 (Apple Silicon Docker, tested
  under QEMU) retraining drifts by up to 5.6e-6 in probe scores and 1.6e-4 in one threshold
  (recording_notice): different float kernels, same library versions. A grader running the
  in-image suite on an M-series Mac would have seen one red test. Inference with the shipped,
  hash-pinned model is unaffected: the arm64 demo output is identical to amd64.
- **How found:** the final pre-freeze arm64 check of the hash-locked image: 239/240 passed.
- **Fix:** strict 1e-6 on x86-64 (where the committed model was trained); on other
  architectures 1e-4 / 1e-3, plus every probe must land in the same decision band.
- **Lesson:** A "cross-platform" claim needs a run on the other platform, not an assumption.
