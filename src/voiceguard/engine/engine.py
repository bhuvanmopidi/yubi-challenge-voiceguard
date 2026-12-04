"""The audit engine: run every applicable rule on a call and aggregate one verdict.

Verdict precedence (first match wins):

  1. FAIL          any confirmed finding           → act on it, even if coverage is partial
  2. UNVERIFIED    any rule errored                → we can't vouch for the call
  3. NEEDS_REVIEW  only uncertain findings         → a human decides
  4. PASS          every applicable rule checked, nothing found

Tiers:
  Tier 0  deterministic monitors (+ frozen lexicon)
  Tier 1  calibrated classifier: confirm band → FAIL, review band → uncertain finding
  Tier 2  LLM judge for semantic rules with uncertain findings in the SCREEN or REVIEW band:
          confirmed (verified quote) → FAIL · cleared → finding dropped ·
          abstained / rejected_quote → review items stay NEEDS_REVIEW, screen items dropped ·
          error → rule ``error`` (fail-closed). Without Tier 2, screen items are dropped
          (identical to Tier 0+1).

Fail-closed: a rule that raises is recorded as ``error`` in ``rule_coverage`` and the call
can never be PASS. If the engine itself fails, the call is UNVERIFIED (safety net in ``audit``).
"""

from __future__ import annotations

from pathlib import Path

from voiceguard import ENGINE_VERSION
from voiceguard.detect.lexicon import Lexicon
from voiceguard.detect.pii import redact
from voiceguard.engine.monitors import MONITORS, Monitor
from voiceguard.policy.models import PolicyPack, load_policy_pack
from voiceguard.schemas import (
    Adjudication,
    Call,
    CallVerdict,
    Evidence,
    Finding,
    Severity,
    VerdictSource,
    VerdictStatus,
)
from voiceguard.tier1 import DEFAULT_MODEL_DIR, PINNED_MODEL_SHA256
from voiceguard.tier1.scorer import Tier1Scorer
from voiceguard.tier2 import Tier2Error, Tier2Judge
from voiceguard.tier2.config import JUDGED_RULES, MODEL_ID, mode_from_env

CHECKED, NOT_APPLICABLE, ERROR = "checked", "not_applicable", "error"
_FROM_ENV = object()  # sentinel: build the Tier 2 judge from VOICEGUARD_TIER2


def aggregate_status(findings: list[Finding], coverage: dict[str, str]) -> VerdictStatus:
    if any(not f.uncertain for f in findings):
        return VerdictStatus.FAIL
    if ERROR in coverage.values():
        return VerdictStatus.UNVERIFIED
    if findings:
        return VerdictStatus.NEEDS_REVIEW
    return VerdictStatus.PASS


class Engine:
    """``tier1_dir=None`` → lexical-only mode (the P2 baseline). Otherwise Tier 1 is REQUIRED:
    if it fails to load or its hash doesn't match the pin, dependent rules report ``error``.

    ``tier2``: a ``Tier2Judge``, ``None`` (disabled), or default = from ``VOICEGUARD_TIER2``
    (offline unless set; disabled automatically in lexical-only mode)."""

    def __init__(
        self,
        pack: PolicyPack | None = None,
        tier1_dir: str | Path | None = DEFAULT_MODEL_DIR,
        tier2: Tier2Judge | None | object = _FROM_ENV,
    ):
        self.pack = pack or load_policy_pack()
        self.lexicon = Lexicon(self.pack.lexicon_data)
        self.t1: Tier1Scorer | None = None
        if tier1_dir is not None:
            pinned = (
                PINNED_MODEL_SHA256
                if Path(tier1_dir).resolve() == Path(DEFAULT_MODEL_DIR).resolve()
                else None
            )
            self.t1 = Tier1Scorer(tier1_dir, expected_sha256=pinned)
        if tier2 is _FROM_ENV:
            mode = mode_from_env()
            tier2 = Tier2Judge(mode) if (mode != "off" and self.t1 is not None) else None
        self.t2: Tier2Judge | None = tier2  # type: ignore[assignment]
        # Verdicts depend on the models too, so they are part of the version (idempotency key).
        tags = ["lexical" if self.t1 is None else f"t1.{self.t1.sha256[:8]}"]
        if self.t2 is not None:
            tags.append(self.t2.version_tag)
        self.policy_version = "+".join([self.pack.effective_version, *tags])
        self.monitors: list[Monitor] = [
            MONITORS[r.kind](r, self.lexicon, self.t1) for r in self.pack.rules
        ]

    # ------------------------------------------------------------ batching hooks
    def prefetch(self, calls: list[Call]) -> None:
        if self.t1 is not None:
            self.t1.prefetch(calls)

    def clear_prefetch(self) -> None:
        if self.t1 is not None:
            self.t1.clear_prefetch()

    # ------------------------------------------------------------------ verdicts
    def _system_verdict(
        self, call_id: str | None, sha: str, reasons: list[str], line: int | None
    ) -> CallVerdict:
        return CallVerdict(
            call_id=call_id,
            policy_version=self.policy_version,
            engine_version=ENGINE_VERSION,
            input_sha256=sha,
            status=VerdictStatus.UNVERIFIED,
            reasons=reasons,
            source_line=line,
            findings=[
                Finding(
                    rule_id="SYS.NOT_AUDITED",
                    severity=Severity.HIGH,
                    source=VerdictSource.SYSTEM,
                    message="The call could not be audited; see reasons.",
                )
            ],
        )

    def rejected(
        self, call_id: str | None, sha: str, reasons: list[str], line: int | None
    ) -> CallVerdict:
        """Verdict for a record that failed input validation."""
        return self._system_verdict(call_id, sha, reasons, line)

    def audit(self, call: Call, input_sha256: str, source_line: int | None = None) -> CallVerdict:
        try:
            return self._audit(call, input_sha256, source_line)
        except Exception as exc:  # noqa: BLE001 - safety net: never crash, never PASS
            return self._system_verdict(
                call.call_id, input_sha256, [f"engine error: {type(exc).__name__}"], source_line
            )

    def _audit(self, call: Call, input_sha256: str, source_line: int | None) -> CallVerdict:
        if self.t1 is not None:
            self.t1.begin(call)
        findings: list[Finding] = []
        coverage: dict[str, str] = {}
        reasons: list[str] = []
        md = call.metadata
        for mon in self.monitors:
            rule = mon.rule
            if not rule.applies_to.matches(md.direction, md.use_case):
                coverage[rule.id] = NOT_APPLICABLE
                continue
            try:
                res = mon.check(call)
            except Exception as exc:  # noqa: BLE001 - fail closed per rule
                coverage[rule.id] = ERROR
                reasons.append(f"{rule.id}: monitor error {type(exc).__name__}")
                continue
            coverage[rule.id] = CHECKED if res.applicable else NOT_APPLICABLE
            findings.extend(res.findings)
        adjudications: list[Adjudication] = []
        if self.t2 is not None:
            findings = self._tier2(call, findings, coverage, reasons, adjudications)
        else:  # no LLM: screen-band findings are not for humans → behave exactly like Tier 0+1
            findings = [f for f in findings if f.band != "screen"]
        return CallVerdict(
            call_id=call.call_id,
            policy_version=self.policy_version,
            engine_version=ENGINE_VERSION,
            input_sha256=input_sha256,
            status=aggregate_status(findings, coverage),
            findings=findings,
            reasons=reasons,
            source_line=source_line,
            rule_coverage=coverage,
            adjudications=adjudications,
        )

    def _tier2(
        self,
        call: Call,
        findings: list[Finding],
        coverage: dict[str, str],
        reasons: list[str],
        adjudications: list[Adjudication],
    ) -> list[Finding]:
        """Send review-band semantic rules to the LLM judge and apply its decisions."""
        assert self.t2 is not None
        confirmed = {f.rule_id for f in findings if not f.uncertain}
        rules = sorted(
            {
                f.rule_id
                for f in findings
                if f.uncertain and f.rule_id in JUDGED_RULES and f.rule_id not in confirmed
            }
        )
        if not rules:
            return findings
        try:
            decisions = self.t2.judge(call, rules)
        except Tier2Error as exc:
            for r in rules:
                coverage[r] = ERROR
                reasons.append(f"{r}: tier2 {exc}")
                adjudications.append(Adjudication(rule_id=r, outcome="error",
                                                  source=VerdictSource.SYSTEM, model=MODEL_ID,
                                                  reason=str(exc)))  # fmt: skip
            return findings
        out = list(findings)
        for d in decisions:
            adjudications.append(Adjudication(
                rule_id=d.rule_id, outcome=d.outcome, source=d.source,
                model=None if d.source == VerdictSource.LLM_MOCK else MODEL_ID,
                turn_id=d.turn_id, quote=redact(d.quote) if d.quote else None,
                judge_severity=d.severity, reason=d.reason,
                cache_key=d.cache_key,
            ))  # fmt: skip
            if d.outcome in ("confirmed", "cleared"):
                out = [f for f in out if not (f.rule_id == d.rule_id and f.uncertain)]
            else:  # abstained / rejected_quote: humans keep review-band items, never screen-only
                out = [f for f in out if not (f.rule_id == d.rule_id and f.band == "screen")]
            if d.outcome == "confirmed":
                rule = self.pack.get(d.rule_id)
                out.append(Finding(
                    rule_id=d.rule_id, severity=rule.severity, source=d.source,
                    message=f"LLM judge: {d.reason}",
                    evidence=[Evidence(turn_id=d.turn_id, excerpt=d.quote,
                                       note="verbatim quote verified against the transcript")],
                ))  # fmt: skip
            elif d.outcome == "rejected_quote":
                reasons.append(
                    f"{d.rule_id}: tier2 quote not found in agent turn {d.turn_id} "
                    "(judgement rejected; review-band items stay for human review)"
                )
        return out
