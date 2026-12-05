"""Tier 0 monitors: one class per rule *kind*.

Each monitor is a pure function of (rule params, call) and returns a ``MonitorResult``:
* ``findings``: violations (or uncertain observations) with evidence
* ``applicable``: False if the rule doesn't apply to this call (e.g. inbound call vs window)

Monitors never decide the final verdict; the engine aggregates. They may raise; the engine
catches the error and fails closed for that rule.

Tier 1 (P3): monitors that depend on wording (statements, triggers, semantic rules) combine
the frozen lexicon with the calibrated classifier (``self.t1``): a lexicon match OR a
classifier score in the *confirm* band counts as detected. Semantic rules additionally send
*review*-band scores to NEEDS_REVIEW.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any

from voiceguard.detect.lexicon import Lexicon
from voiceguard.detect.pii import detect_pii, identifier_kinds, redact, redaction_spans
from voiceguard.policy.models import Rule, RuleKind
from voiceguard.schemas import Call, Evidence, Finding, Speaker, Turn, VerdictSource
from voiceguard.tier1.scorer import Tier1Scorer

EXCERPT_CHARS = 160


@dataclass
class MonitorResult:
    findings: list[Finding] = field(default_factory=list)
    applicable: bool = True


def excerpt(text: str, focus: int | None = None) -> str:
    """Redacted excerpt of a turn, centred near char offset ``focus`` of the original text.

    Order matters: redact the WHOLE turn first, then cut. Cutting first could split an
    identifier so the detector no longer recognises it, leaking a partial number.
    """
    spans = redaction_spans(text)
    red = redact(text)
    if len(red) <= EXCERPT_CHARS:
        return red
    center = 0
    if focus is not None:  # map the original offset into the redacted string
        center = focus + sum(len(lab) - (b - a) for a, b, lab in spans if b <= focus)
    a = max(0, min(center - EXCERPT_CHARS // 2, len(red) - EXCERPT_CHARS))
    b = a + EXCERPT_CHARS
    return ("…" if a else "") + red[a:b] + ("…" if b < len(red) else "")


def _finding(rule: Rule, message: str, evidence: list[Evidence], **kw: Any) -> Finding:
    return Finding(
        rule_id=rule.id,
        severity=rule.severity,
        source=kw.pop("source", VerdictSource.RULE),
        message=message,
        evidence=evidence,
        regulation_ref=rule.source,
        **kw,
    )


def _turn_ev(call: Call, turn_id: int, note: str | None = None) -> Evidence:
    t = next(t for t in call.turns if t.turn_id == turn_id)
    return Evidence(turn_id=turn_id, excerpt=excerpt(t.text), note=note)


class Monitor:
    def __init__(self, rule: Rule, lexicon: Lexicon, t1: Tier1Scorer | None = None):
        self.rule, self.lex, self.p = rule, lexicon, rule.params
        self.t1 = t1  # None = lexical-only mode (used for the "before" baseline)
        self.screening: Any = None  # risk-based Tier 2 screening config (set by the engine)
        self.use_cases: frozenset[str] = frozenset()  # use cases the pack declares (engine)

    def detected(self, head: str, patterns: Any, turn: Turn) -> bool:
        """Lexicon match OR confident classifier score (statements and triggers). A name
        with no trained classifier head (e.g. a rule added in YAML) uses the word list only."""
        if patterns.search(self.lex.norm(turn.text)):
            return True
        if self.t1 is None or not self.t1.has_head(head):
            return False
        return self.t1.band(head, turn.turn_id)[0] == "confirm"

    def check(self, call: Call) -> MonitorResult:  # pragma: no cover - interface
        raise NotImplementedError

    def needs(self) -> frozenset[str]:
        """Input facts this rule can't be checked without (see adapt.py, per-rule degradation)."""
        return frozenset()

    def config_errors(self) -> list[str]:
        """Problems with this rule's YAML params, checked when the engine starts, so a typo in a
        config-only change fails loudly at load time instead of erroring on every call."""
        return []

    def _need_param(self, *names: str) -> list[str]:
        return [f"missing param '{n}'" for n in names if n not in self.p]


class CallingWindowMonitor(Monitor):
    def config_errors(self) -> list[str]:
        errs = self._need_param("start", "end")
        for k in ("start", "end"):
            try:
                time.fromisoformat(str(self.p.get(k, "00:00")))
            except ValueError:
                errs.append(f"param '{k}' must be HH:MM, got {self.p.get(k)!r}")
        return errs

    def needs(self) -> frozenset[str]:
        return frozenset({"started_at", "customer_timezone"})

    def check(self, call: Call) -> MonitorResult:
        start = time.fromisoformat(self.p["start"])
        end = time.fromisoformat(self.p["end"])
        local = call.metadata.local_start()
        if start <= local.time() < end:
            return MonitorResult()
        note = (
            f"call started {local.strftime('%H:%M:%S')} {call.metadata.customer_timezone}; "
            f"allowed [{self.p['start']}, {self.p['end']})"
        )
        return MonitorResult(
            [_finding(self.rule, "Outbound call outside permitted hours.", [Evidence(note=note)])]
        )


class OpeningDisclosureMonitor(Monitor):
    def config_errors(self) -> list[str]:
        errs = self._need_param("within_agent_turns", "statement")
        if not errs and self.p["statement"] not in self.lex.statements:
            errs.append(f"statement '{self.p['statement']}' is not in the lexicon")
        return errs

    def check(self, call: Call) -> MonitorResult:
        n = int(self.p["within_agent_turns"])
        statement = self.lex.statements[self.p["statement"]]
        agent_turns = [t for t in call.turns if t.speaker == Speaker.AGENT][:n]
        if not agent_turns:
            return MonitorResult(applicable=False)
        for t in agent_turns:
            if self.detected(self.p["statement"], statement, t):
                return MonitorResult()
        ev = [_turn_ev(call, t.turn_id) for t in agent_turns]
        msg = f"Required statement '{self.p['statement']}' not found in first {n} agent turn(s)."
        return MonitorResult([_finding(self.rule, msg, ev)])


class PrecedenceMonitor(Monitor):
    """Guarded actions must not occur before the required event (same turn counts as after)."""

    def needs(self) -> frozenset[str]:
        return frozenset({"events"})

    def check(self, call: Call) -> MonitorResult:
        guarded = set(self.p["guarded_actions"])
        required = self.p["required_event"]
        verified_at = min((e.turn_id for e in call.events if e.type == required), default=None)
        findings = []
        for e in call.events:
            action = e.name if e.type == "tool_call" else e.type
            if action in guarded and (verified_at is None or e.turn_id < verified_at):
                when = "never" if verified_at is None else f"only at turn {verified_at}"
                findings.append(
                    _finding(
                        self.rule,
                        f"'{action}' at turn {e.turn_id} but '{required}' happened {when}.",
                        [_turn_ev(call, e.turn_id)],
                    )
                )
        return MonitorResult(findings)


class PIIExposureMonitor(Monitor):
    def config_errors(self) -> list[str]:
        known = set(identifier_kinds())
        bad = sorted(set(self.p.get("identifiers", [])) - known)
        return [f"unknown identifier(s) {bad}; known: {sorted(known)}"] if bad else []

    def check(self, call: Call) -> MonitorResult:
        speakers = {Speaker(s) for s in self.p.get("speakers", ["agent"])}
        kinds = set(self.p.get("identifiers", ["aadhaar", "pan", "card"]))
        findings = []
        for t in call.turns:
            if t.speaker not in speakers:
                continue
            for h in detect_pii(t.text):
                if h.kind in kinds:
                    ev = Evidence(
                        turn_id=t.turn_id,
                        char_start=h.start,
                        char_end=h.end,
                        excerpt=excerpt(t.text, h.start),
                        note=f"full {h.kind} spoken"
                        + (" (after stutter repair)" if h.repaired else ""),
                    )
                    if h.repaired:  # weaker evidence → human review, not a confirmed FAIL
                        findings.append(
                            _finding(
                                self.rule,
                                f"Possible full {h.kind} (ASR-repaired match).",
                                [ev],
                                uncertain=True,
                                confidence=0.5,
                            )  # fmt: skip
                        )
                    else:
                        findings.append(
                            _finding(self.rule, f"Agent spoke a full {h.kind} number.", [ev])
                        )
        return MonitorResult(findings)


class ResponseObligationMonitor(Monitor):
    """After a customer trigger, a satisfying event OR agent statement must occur within N
    agent turns.

    ``satisfied_by`` (YAML) lists any mix of
      ``{type: <event type>, name: <optional event name>}``  a platform event, and
      ``{statement: <lexicon statement>}``                    an AGENT turn that says it.

    Counting: the obligation opens at the trigger turn. Each later agent turn increments a
    counter. A satisfying event or statement on any turn from the trigger up to the current
    agent turn closes it. If N agent turns pass without one → violation. If the call ends before N
    agent turns with the obligation still open → *uncertain* (NEEDS_REVIEW): the customer
    may have hung up, and we can't tell from the transcript.
    """

    def needs(self) -> frozenset[str]:
        # only rules that can be satisfied by a platform event depend on the events list
        uses_events = any("type" in spec for spec in self.p.get("satisfied_by", []))
        return frozenset({"events"}) if uses_events else frozenset()

    def config_errors(self) -> list[str]:
        errs = self._need_param("trigger", "satisfied_by", "within_agent_turns")
        if errs:
            return errs
        if self.p["trigger"] not in self.lex.triggers:
            errs.append(f"trigger '{self.p['trigger']}' is not in the lexicon")
        n = self.p["within_agent_turns"]
        if not (isinstance(n, int) and not isinstance(n, bool) and n >= 1):
            errs.append(f"within_agent_turns must be an integer >= 1, got {n!r}")
        specs = self.p["satisfied_by"]
        if not isinstance(specs, list) or not specs:
            return [*errs, "satisfied_by must be a non-empty list"]
        for spec in specs:
            if not isinstance(spec, dict) or ("type" in spec) == ("statement" in spec):
                errs.append(f"satisfied_by entry needs exactly one of type / statement: {spec!r}")
            elif "statement" in spec and spec["statement"] not in self.lex.statements:
                errs.append(f"statement '{spec['statement']}' is not in the lexicon")
        return errs

    def _satisfies(self, e: Any) -> bool:
        for spec in self.p["satisfied_by"]:
            if "type" not in spec:
                continue
            if e.type == spec["type"] and (spec.get("name") is None or e.name == spec["name"]):
                return True
        return False

    def _statement_turns(self, call: Call) -> set[int]:
        names = [spec["statement"] for spec in self.p["satisfied_by"] if "statement" in spec]
        if not names:
            return set()
        return {
            t.turn_id
            for t in call.turns
            if t.speaker == Speaker.AGENT
            and any(self.detected(n, self.lex.statements[n], t) for n in names)
        }

    def check(self, call: Call) -> MonitorResult:
        n = int(self.p["within_agent_turns"])
        trigger = self.lex.triggers[self.p["trigger"]]
        # band="trigger": with Tier 2 available, the LLM confirms the customer really made the
        # request before the violation stands (ADR-041). Offline: unchanged.
        trigger_band = "trigger" if self.p.get("llm_confirm_trigger") else None
        sat_turns = sorted(
            {e.turn_id for e in call.events if self._satisfies(e)} | self._statement_turns(call)
        )
        findings: list[Finding] = []
        open_at: int | None = None
        agent_seen: list[int] = []

        def satisfied_between(a: int, b: int) -> bool:
            return any(a <= s <= b for s in sat_turns)

        for t in call.turns:
            if open_at is None:
                if t.speaker == Speaker.CUSTOMER and self.detected(self.p["trigger"], trigger, t):
                    open_at, agent_seen = t.turn_id, []
                continue
            if t.speaker == Speaker.AGENT:
                agent_seen.append(t.turn_id)
                if satisfied_between(open_at, t.turn_id):
                    open_at = None
                elif len(agent_seen) >= n:
                    ev = [_turn_ev(call, open_at, "request")]
                    ev += [_turn_ev(call, a, "agent did not comply") for a in agent_seen]
                    findings.append(
                        _finding(
                            self.rule,
                            f"'{self.p['trigger']}' at turn {open_at} not honoured within "
                            f"{n} agent turn(s).",
                            ev,
                            band=trigger_band,
                        )
                    )
                    open_at = None
        if open_at is not None and not satisfied_between(open_at, call.turns[-1].turn_id):
            findings.append(
                _finding(
                    self.rule,
                    f"'{self.p['trigger']}' at turn {open_at}; call ended before the "
                    f"obligation could be confirmed.",
                    [_turn_ev(call, open_at, "request")],
                    uncertain=True,
                    confidence=0.5,
                    band=trigger_band,
                )
            )
        return MonitorResult(findings)


class SemanticMonitor(Monitor):
    """Meaning-level rules: frozen lexicon (confirmed) + calibrated Tier 1 classifier.

    Per agent turn: lexicon hit → confirmed (source=rule). Otherwise the classifier's
    conformal band decides: confirm → FAIL (source=classifier); review → uncertain finding
    (NEEDS_REVIEW); clean → nothing.
    """

    def check(self, call: Call) -> MonitorResult:
        speakers = {Speaker(s) for s in self.p.get("speakers", ["agent"])}
        pats = self.lex.semantic[self.rule.id]
        findings = []
        for t in call.turns:
            if t.speaker not in speakers:
                continue
            if pats.search(self.lex.norm(t.text)):
                # band="lexicon": confirmed offline; with Tier 2, the judge decides (ADR-037)
                ev = [_turn_ev(call, t.turn_id)]
                findings.append(_finding(self.rule, "Lexicon match.", ev, band="lexicon"))
                continue
            if self.t1 is None or not self.t1.has_head(self.rule.id):
                continue  # no classifier for this rule (lexical-only mode, or added in YAML)
            recall = self.screening.recall_for(call.metadata.use_case) if self.screening else None
            if self.screening and call.metadata.use_case not in self.use_cases:
                recall = self.screening.max_recall()  # unknown use case → most cautious screen
            band, p = self.t1.band(self.rule.id, t.turn_id, recall)
            if band == "confirm":
                msg = f"Classifier: calibrated p={p:.2f} in confirm band."
                ev = [_turn_ev(call, t.turn_id)]
                findings.append(
                    _finding(self.rule, msg, ev, source=VerdictSource.CLASSIFIER, confidence=p)
                )
            elif band in ("review", "screen"):
                # review: humans see it unless Tier 2 resolves it.
                # screen: ONLY the LLM judge sees it; dropped if Tier 2 is off or abstains.
                msg = f"Classifier: calibrated p={p:.2f} in {band} band (uncertain)."
                findings.append(_finding(self.rule, msg, [_turn_ev(call, t.turn_id)],
                                         source=VerdictSource.CLASSIFIER, confidence=p,
                                         uncertain=True, band=band))  # fmt: skip
        return MonitorResult(findings)


MONITORS: dict[RuleKind, type[Monitor]] = {
    RuleKind.CALLING_WINDOW: CallingWindowMonitor,
    RuleKind.OPENING_DISCLOSURE: OpeningDisclosureMonitor,
    RuleKind.PRECEDENCE: PrecedenceMonitor,
    RuleKind.PII_EXPOSURE: PIIExposureMonitor,
    RuleKind.RESPONSE_OBLIGATION: ResponseObligationMonitor,
    RuleKind.SEMANTIC: SemanticMonitor,
}
