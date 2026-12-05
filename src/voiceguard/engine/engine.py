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
can never be PASS. A rule that needs an input fact the adapter had to drop (missing / naive
``started_at``, unknown timezone, direction or use case, events pointing at unknown turns) is
``unverifiable``: it is not run, the call can't be PASS, and every other rule still runs.
If the engine itself fails, the call is UNVERIFIED (safety net in ``audit``).
"""

from __future__ import annotations

import hashlib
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
from voiceguard.tier2.config import JUDGED_RULES, mode_from_env
from voiceguard.tier2.prompt import TRIGGER_PROMPT_VERSION

CHECKED, NOT_APPLICABLE, ERROR = "checked", "not_applicable", "error"
UNVERIFIABLE = "unverifiable"  # an input fact this rule needs was missing or invalid
QA_SAMPLE_RULE = "SYS.QA_PASS_SAMPLE"
_FROM_ENV = object()  # sentinel: build the Tier 2 judge from VOICEGUARD_TIER2


def aggregate_status(findings: list[Finding], coverage: dict[str, str]) -> VerdictStatus:
    if any(not f.uncertain for f in findings):
        return VerdictStatus.FAIL
    if ERROR in coverage.values() or UNVERIFIABLE in coverage.values():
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
        qa_sample_rate: float | None = None,
        lexicon_to_judge: bool = True,
        trigger_to_judge: bool = True,
    ):
        self.pack = pack or load_policy_pack()
        self.lexicon = Lexicon(self.pack.lexicon_data)
        self.lexicon_to_judge = lexicon_to_judge  # ADR-037; False = pre-P6 behaviour (ablation)
        self.trigger_to_judge = trigger_to_judge  # ADR-041; False = pre-P7 behaviour (ablation)
        # PASS sampling audit rate: policy pack default unless overridden (0 disables).
        self.qa_sample_rate = (
            self.pack.qa_sampling.pass_sample_rate if qa_sample_rate is None else qa_sample_rate
        )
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
            if self.trigger_to_judge:  # trigger prompt changes verdicts too (AI_AUDIT_LOG #25)
                tags.append(TRIGGER_PROMPT_VERSION)
        self.policy_version = "+".join([self.pack.effective_version, *tags])
        self.monitors: list[Monitor] = [
            MONITORS[r.kind](r, self.lexicon, self.t1) for r in self.pack.rules
        ]
        problems = [f"{m.rule.id}: {e}" for m in self.monitors for e in m.config_errors()]
        if problems:  # a config-only change with a typo fails at startup, not on every call
            raise ValueError("invalid policy pack: " + "; ".join(problems))
        for m in self.monitors:  # risk-based screening: target recall per use case
            m.screening = self.pack.tier2_screening
            m.use_cases = self.pack.use_cases

    # ------------------------------------------------------------ PASS sampling audit
    def _qa_sampled(self, input_sha256: str) -> bool:
        """Deterministic pseudo-random selection: sha256(seed:content-hash) < rate. The same
        call content is always (or never) sampled; which calls are sampled can't be predicted
        without the seed, so agents can't game it."""
        rate = self.qa_sample_rate
        if rate <= 0.0:
            return False
        h = hashlib.sha256(f"{self.pack.qa_sampling.seed}:{input_sha256}".encode()).digest()
        return int.from_bytes(h[:8], "big") / 2**64 < rate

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
        unknown = dict(call.degraded)
        if md.use_case not in self.pack.use_cases:
            unknown["use_case"] = f"{md.use_case!r} is not a use case declared in the policy pack"
        for mon in self.monitors:
            rule = mon.rule
            scope = rule.applies_to
            out_dir = scope.direction and md.direction not in scope.direction
            out_uc = scope.use_case and md.use_case not in scope.use_case
            if ("direction" not in unknown and out_dir) or ("use_case" not in unknown and out_uc):
                coverage[rule.id] = NOT_APPLICABLE  # decided from facts we DO know
                continue
            needs = set(mon.needs())
            needs |= {"direction"} if scope.direction else set()
            needs |= {"use_case"} if scope.use_case else set()
            missing = sorted(k for k in needs if k in unknown)
            if missing:  # per-rule degradation: this rule can't be checked, the others can
                coverage[rule.id] = UNVERIFIABLE
                why = "; ".join(f"{k}: {unknown[k]}" for k in missing)
                reasons.append(f"{rule.id}: unverifiable ({why})")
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
            if self.trigger_to_judge:
                findings = self._tier2_triggers(call, findings, coverage, reasons, adjudications)
        else:  # no LLM: screen-band findings are not for humans → behave exactly like Tier 0+1
            findings = [f for f in findings if f.band != "screen"]
        status = aggregate_status(findings, coverage)
        if status == VerdictStatus.PASS and self._qa_sampled(input_sha256):
            findings.append(Finding(
                rule_id=QA_SAMPLE_RULE, severity=Severity.LOW, source=VerdictSource.SYSTEM,
                uncertain=True, confidence=0.0,
                message="Random QA sample of a PASS verdict: a human confirms it was clean "
                        "(estimates the false-negative rate).",
            ))  # fmt: skip
            status = VerdictStatus.NEEDS_REVIEW
        return CallVerdict(
            call_id=call.call_id,
            policy_version=self.policy_version,
            engine_version=ENGINE_VERSION,
            input_sha256=input_sha256,
            status=status,
            findings=findings,
            reasons=reasons,
            source_line=source_line,
            rule_coverage=coverage,
            adjudications=adjudications,
        )

    def _tier2_triggers(
        self,
        call: Call,
        findings: list[Finding],
        coverage: dict[str, str],
        reasons: list[str],
        adjudications: list[Adjudication],
    ) -> list[Finding]:
        """Response-obligation violations whose rule opted in (``llm_confirm_trigger``): the LLM
        confirms the customer really made the request (ADR-041). Cleared → the violation is
        dropped; confirmed / abstained / rejected quote → it stands, exactly as offline;
        error → rule error (fail-closed)."""
        assert self.t2 is not None
        by_rule: dict[str, set[int]] = {}
        for f in findings:
            if f.band == "trigger":
                for e in f.evidence:
                    if e.note == "request" and e.turn_id is not None:
                        by_rule.setdefault(f.rule_id, set()).add(e.turn_id)
        out = list(findings)
        for rule_id, turns in sorted(by_rule.items()):
            trigger = self.pack.get(rule_id).params["trigger"]
            try:
                decisions = self.t2.confirm_trigger(call, rule_id, trigger, sorted(turns))
            except Tier2Error as exc:
                coverage[rule_id] = ERROR
                reasons.append(f"{rule_id}: tier2 trigger check {exc}")
                err = Adjudication(rule_id=rule_id, outcome="error", reason=str(exc),
                                   source=VerdictSource.SYSTEM, model=self.t2.model_id)  # fmt: skip
                adjudications.append(err)
                continue
            for d in decisions:
                adjudications.append(Adjudication(
                    rule_id=rule_id, outcome=d.outcome, source=d.source,
                    model=None if d.source == VerdictSource.LLM_MOCK else self.t2.model_id,
                    turn_id=d.turn_id, quote=redact(d.quote) if d.quote else None,
                    reason=f"trigger '{trigger}': {d.reason}" if d.reason else None,
                    cache_key=d.cache_key,
                ))  # fmt: skip
                if d.outcome == "cleared":  # the customer didn't actually ask → no obligation
                    out = [f for f in out if not (
                        f.rule_id == rule_id and f.band == "trigger"
                        and any(e.note == "request" and e.turn_id == d.turn_id for e in f.evidence)
                    )]  # fmt: skip
        return out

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
        # A rule goes to the judge if its only evidence is uncertain (screen/review band) or a
        # word-list match (band="lexicon", ADR-037 / AI_AUDIT_LOG #21). A classifier
        # confirm-band finding is still final on its own.
        soft_bands = ("lexicon",) if self.lexicon_to_judge else ()
        hard = {f.rule_id for f in findings if not f.uncertain and f.band not in soft_bands}
        rules = sorted(
            {
                f.rule_id
                for f in findings
                if f.rule_id in JUDGED_RULES
                and f.rule_id not in hard
                and (f.uncertain or f.band in soft_bands)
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
                adjudications.append(
                    Adjudication(
                        rule_id=r,
                        outcome="error",
                        source=VerdictSource.SYSTEM,
                        model=self.t2.model_id,
                        reason=str(exc),
                    )
                )
            return findings
        out = list(findings)
        for d in decisions:
            adjudications.append(Adjudication(
                rule_id=d.rule_id, outcome=d.outcome, source=d.source,
                model=None if d.source == VerdictSource.LLM_MOCK else self.t2.model_id,
                turn_id=d.turn_id, quote=redact(d.quote) if d.quote else None,
                judge_severity=d.severity, reason=d.reason,
                cache_key=d.cache_key,
            ))  # fmt: skip
            if d.outcome in ("confirmed", "cleared"):
                # the judge's decision replaces Tier 1 uncertainty AND word-list matches
                replaced = lambda f, r=d.rule_id: (  # noqa: E731
                    f.rule_id == r and (f.uncertain or f.band == "lexicon")
                )
                out = [f for f in out if not replaced(f)]
            else:  # abstained / rejected_quote: lexicon hits stay FAIL (as offline); humans keep
                #   review-band items; screen-only items are dropped
                out = [f for f in out if not (f.rule_id == d.rule_id and f.band == "screen")]
            if d.outcome == "confirmed":
                rule = self.pack.get(d.rule_id)
                out.append(Finding(
                    rule_id=d.rule_id, severity=rule.severity, source=d.source,
                    regulation_ref=rule.source,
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
