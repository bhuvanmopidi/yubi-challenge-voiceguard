# Design Decisions (ADR log)

Short records of the important choices: the context, the decision, the alternatives we
rejected, and the consequences. New entries go at the bottom.

---

## ADR-001: Python 3.12 + uv lockfile

- **Context:** About 2.5 days to build. We need ML/stats libraries and strict reproducibility.
- **Decision:** Python 3.12. Exact `==` pins in `pyproject.toml`, and `uv.lock` with hashes for
  the full dependency tree. Docker builds run `uv sync --frozen`.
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
