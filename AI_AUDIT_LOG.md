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
