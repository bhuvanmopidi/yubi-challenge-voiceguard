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
