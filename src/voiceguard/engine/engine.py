"""The audit engine: run every applicable rule on a call and aggregate one verdict.

Verdict precedence (first match wins):

  1. FAIL          any confirmed finding           → act on it, even if coverage is partial
  2. UNVERIFIED    any rule errored                → we can't vouch for the call
  3. NEEDS_REVIEW  only uncertain findings         → a human decides
  4. PASS          every applicable rule checked, nothing found

Fail-closed: a rule that raises is recorded as ``error`` in ``rule_coverage`` and the call
can never be PASS. If the engine itself fails, the call is UNVERIFIED (safety net in
``audit``).
"""

from __future__ import annotations

from pathlib import Path

from voiceguard import ENGINE_VERSION
from voiceguard.detect.lexicon import Lexicon
from voiceguard.engine.monitors import MONITORS, Monitor
from voiceguard.policy.models import PolicyPack, load_policy_pack
from voiceguard.schemas import (
    Call,
    CallVerdict,
    Finding,
    Severity,
    VerdictSource,
    VerdictStatus,
)
from voiceguard.tier1.scorer import Tier1Scorer

CHECKED, NOT_APPLICABLE, ERROR = "checked", "not_applicable", "error"


def aggregate_status(findings: list[Finding], coverage: dict[str, str]) -> VerdictStatus:
    if any(not f.uncertain for f in findings):
        return VerdictStatus.FAIL
    if ERROR in coverage.values():
        return VerdictStatus.UNVERIFIED
    if findings:
        return VerdictStatus.NEEDS_REVIEW
    return VerdictStatus.PASS


DEFAULT_TIER1_DIR = Path("artifacts/tier1")


class Engine:
    """``tier1_dir=None`` → lexical-only mode (the P2 baseline, kept for comparison).
    Otherwise Tier 1 is REQUIRED: if it fails to load, rules that need it report ``error``
    and calls become UNVERIFIED instead of silently falling back to the weaker lexicon."""

    def __init__(
        self, pack: PolicyPack | None = None, tier1_dir: str | Path | None = DEFAULT_TIER1_DIR
    ):
        self.pack = pack or load_policy_pack()
        self.lexicon = Lexicon(self.pack.lexicon_data)
        self.t1 = Tier1Scorer(tier1_dir) if tier1_dir is not None else None
        # Verdicts depend on the model too, so its hash is part of the version (idempotency key).
        t1_tag = "lexical" if self.t1 is None else f"t1.{self.t1.sha256[:8]}"
        self.policy_version = f"{self.pack.effective_version}+{t1_tag}"
        self.monitors: list[Monitor] = [
            MONITORS[r.kind](r, self.lexicon, self.t1) for r in self.pack.rules
        ]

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
        )
