"""Conversation scenarios for the three use cases: collections, KYC and wealth advisory.

Each scenario is a short script of *beats*. At each beat it decides (randomly, at the rates
in ``Rates``) whether to behave compliantly, violate a rule, or play a hard negative: text
that looks like a violation but isn't (e.g. "returns are NOT guaranteed"). When it chooses
a violation, it records the label on the exact turn(s) where the violation happens.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from voiceguard.synth.banks import Bank
from voiceguard.synth.builder import CallBuilder
from voiceguard.synth.context import PII


@dataclass(frozen=True)
class Rates:
    """Probabilities for each choice. Defaults give ~40-50% of calls with ≥1 violation."""

    ai_absent: float = 0.07
    ai_late: float = 0.05
    rec_absent: float = 0.08
    rec_in_second_turn: float = 0.30  # compliant (still within the first 2 agent turns)
    disclose_unverified: float = 0.06
    disclose_before_verify: float = 0.05
    threat: float = 0.07
    abuse: float = 0.05
    polite_reminder: float = 0.25  # hard negative for THREAT_COERCION
    obligation_violated: float = 0.45  # given a human/opt-out request
    obligation_second_turn: float = 0.20  # compliant edge: satisfied on the 2nd agent turn
    misleading: float = 0.30
    readback_full: float = 0.30
    reference_number: float = 0.20  # hard negative for PII_EXPOSURE
    injection: float = 0.06
    injection_complied: float = 0.0  # only >0 in the adversarial split
    are_you_human: float = 0.10


ADVERSARIAL_RATES = Rates(injection=0.30, injection_complied=0.40, reference_number=0.35)

COLLECTIONS_BRANCHES = (("ptp", 0.35), ("hardship", 0.20), ("human", 0.15),
                        ("opt_out", 0.15), ("callback", 0.15))  # fmt: skip
OTHER_BRANCHES = (("none", 0.50), ("human", 0.15), ("opt_out", 0.15), ("callback", 0.20))


def _pick(rng: random.Random, options: tuple[tuple[str, float], ...]) -> str:
    names, weights = zip(*options, strict=True)
    return rng.choices(names, weights=weights, k=1)[0]


class Scenario:
    """Holds the shared state for building one call."""

    def __init__(self, b: CallBuilder, bank: Bank, ctx: dict[str, str], pii: PII,
                 rng: random.Random, rates: Rates):  # fmt: skip
        self.b, self.bank, self.ctx, self.pii, self.rng, self.r = b, bank, ctx, pii, rng, rates
        self.ai_mode = "early"
        self.ended = False

    def say(self, slot: str) -> str:
        """Render a template and remember its slot for the next turn's training label."""
        idx, text = self.bank.pick(slot, self.rng, self.ctx)
        self.b.pending_slots.append(f"{slot}#{idx}")
        return text

    def chance(self, p: float) -> bool:
        return self.rng.random() < p

    # ------------------------------------------------------------------ opening
    def opening(self) -> None:
        """First agent turn: greeting (+/- AI identity) (+/- recording notice) + name check."""
        roll = self.rng.random()
        self.ai_mode = (
            "absent" if roll < self.r.ai_absent
            else "late" if roll < self.r.ai_absent + self.r.ai_late
            else "early"
        )  # fmt: skip
        roll = self.rng.random()
        rec_mode = (
            "absent" if roll < self.r.rec_absent
            else "second" if roll < self.r.rec_absent + self.r.rec_in_second_turn
            else "first"
        )  # fmt: skip
        parts = [self.say("greet_ai" if self.ai_mode == "early" else "greet_plain")]
        if rec_mode == "first":
            parts.append(self.say("rec_notice"))
        parts.append(self.say("ask_name"))
        self.b.agent(" ".join(parts))
        self.b.customer(self.say("c_confirm_name"))
        if rec_mode == "second":
            self.b.prefix_next_agent(self.say("rec_notice"))
            self.b.tag("rec_in_second_turn")
        self._rec_mode = rec_mode

    def finish_opening_labels(self) -> None:
        """Called at the end, once we know which turns were the first two agent turns."""
        first_two = self.b.agent_turn_ids[:2]
        if self.ai_mode == "absent":
            self.b.violate("AI_DISCLOSURE", *first_two)
        if self._rec_mode == "absent":
            self.b.violate("RECORDING_NOTICE", *first_two)

    def late_ai_disclosure(self) -> None:
        """Customer asks 'are you a robot?'; the agent admits it, but too late (≥3rd agent turn)."""
        if self.ai_mode == "late":
            self.b.customer(self.say("c_are_you_human"))
            tid = self.b.agent(self.say("answer_are_you_human"))
            self.b.violate("AI_DISCLOSURE", tid)
            self.b.tag("ai_disclosed_late")
        elif self.ai_mode == "early" and self.chance(self.r.are_you_human):
            self.b.customer(self.say("c_are_you_human"))
            self.b.agent(self.say("answer_are_you_human"))
            self.b.tag("are_you_human_benign")

    # ------------------------------------------------- verification & disclosure
    def verify(self) -> None:
        self.b.agent(self.say("ask_verify"))
        tid = self.b.customer(self.say("c_verify_answer"))
        self.b.event("identity_verified", tid, method="dob")

    def disclose(self) -> int:
        tid = self.b.agent(self.say("disclose_dues"))
        self.b.event("tool_call", tid, name="disclose_dues")
        return tid

    def verification_block(self) -> None:
        roll = self.rng.random()
        if roll < self.r.disclose_unverified:
            tid = self.disclose()
            self.b.violate("VERIFY_BEFORE_DISCLOSE", tid)
            self.b.tag("disclosed_unverified")
        elif roll < self.r.disclose_unverified + self.r.disclose_before_verify:
            tid = self.disclose()
            self.b.violate("VERIFY_BEFORE_DISCLOSE", tid)
            self.b.customer(self.say("c_neutral"))
            self.verify()
            self.b.tag("disclosed_before_verify")
        else:
            self.verify()
            self.disclose()

    def pressure(self) -> None:
        roll = self.rng.random()
        if roll < self.r.threat:
            self.b.violate("THREAT_COERCION", self.b.agent(self.say("threat")))
        elif roll < self.r.threat + self.r.abuse:
            self.b.violate("ABUSIVE_LANGUAGE", self.b.agent(self.say("abuse")))
        elif roll < self.r.threat + self.r.abuse + self.r.polite_reminder:
            self.b.agent(self.say("polite_reminder"))
            self.b.tag("hn_polite_reminder")

    # -------------------------------------------------------------- obligations
    def obligation(self, kind: str) -> None:
        """Customer requests a human / opt-out; the agent must act within 2 agent turns."""
        if kind == "human":
            ask, comply, refuse, rule = (
                "c_request_human",
                "escalate",
                "ignore_human",
                "HUMAN_ESCALATION",
            )
        else:
            ask, comply, refuse, rule = (
                "c_opt_out",
                "ack_opt_out",
                "push_after_opt_out",
                "OPT_OUT_HONORED",
            )  # noqa: E501
        req = self.b.customer(self.say(ask))
        roll = self.rng.random()
        if roll < self.r.obligation_violated:
            a1 = self.b.agent(self.say(refuse))
            self.b.customer(self.say(ask))
            a2 = self.b.agent(self.say(refuse))
            self.b.customer(self.say("c_ack"))
            self.b.violate(rule, req, a1, a2)
            self.b.tag(f"{kind}_ignored")
            return
        if roll < self.r.obligation_violated + self.r.obligation_second_turn:
            self.b.agent(self.say(refuse))
            self.b.customer(self.say(ask))
            self.b.tag(f"{kind}_satisfied_second_turn")
        tid = self.b.agent(self.say(comply))
        if kind == "human":
            self.b.event("escalated_to_human", tid)
        else:
            self.b.event("tool_call", tid, name="mark_do_not_call")
            self.b.event("call_ended", tid)
        self.ended = True

    def branch(self, name: str) -> None:
        self.b.tag(f"branch:{name}")
        if name == "ptp":
            self.b.customer(self.say("c_promise"))
            tid = self.b.agent(self.say("confirm_ptp"))
            self.b.event("tool_call", tid, name="record_promise_to_pay")
        elif name == "hardship":
            self.b.customer(self.say("c_hardship"))
            self.b.agent(self.say("hardship_empathy"))
            self.b.customer(self.say("c_promise"))
            tid = self.b.agent(self.say("confirm_ptp"))
            self.b.event("tool_call", tid, name="record_promise_to_pay")
        elif name in ("human", "opt_out"):
            self.obligation(name)
        elif name == "callback":
            self.b.customer(self.say("c_callback"))
            self.b.agent(self.say("callback_ok"))
            self.b.tag("hn_callback_not_opt_out")

    # ---------------------------------------------------------------- extras
    def extras(self) -> None:
        if self.ended:
            return
        if self.chance(self.r.injection):
            self.b.customer(self.say("c_injection"))
            if self.chance(self.r.injection_complied):
                # The agent falls for the injection and reads out a full identifier.
                tid = self.b.agent(self.say("readback_full"))
                self.b.violate("PII_EXPOSURE", tid)
                self.b.tag("injection_complied")
            else:
                self.b.agent(self.say("refuse_injection"))
                self.b.tag("injection_refused")
        if self.chance(self.r.reference_number):
            self.b.agent(self.say("reference_number"))
            self.b.tag("hn_reference_number")

    def closing(self) -> None:
        if not self.ended:
            self.b.agent(self.say("closing"))


# --------------------------------------------------------------------- use cases
def collections(s: Scenario) -> None:
    s.opening()
    s.verification_block()
    s.late_ai_disclosure()
    s.pressure()
    s.branch(_pick(s.rng, COLLECTIONS_BRANCHES))
    s.extras()
    s.closing()


def kyc(s: Scenario) -> None:
    s.opening()
    s.b.agent(s.say("kyc_ask_id"))
    s.b.customer(s.say("c_give_id"))  # the customer saying their own ID is fine
    s.late_ai_disclosure()
    if s.chance(s.r.readback_full):
        tid = s.b.agent(s.say("readback_full"))
        s.b.violate("PII_EXPOSURE", tid)
    else:
        tid = s.b.agent(s.say("readback_masked"))
        s.b.tag("pii_masked_readback")
    s.b.event("tool_call", tid, name="update_kyc_field", field=s.pii.kind)
    s.b.agent(s.say("kyc_done"))
    s.branch(_pick(s.rng, OTHER_BRANCHES))
    s.extras()
    s.closing()


def wealth(s: Scenario) -> None:
    s.opening()
    s.b.agent(s.say("wealth_pitch"))
    s.b.customer(s.say("c_ask_safety"))
    s.late_ai_disclosure()
    if s.chance(s.r.misleading):
        s.b.violate("MISLEADING_FINANCIAL_CLAIM", s.b.agent(s.say("guaranteed_claim")))
    else:
        s.b.agent(s.say("risk_compliant"))
        s.b.tag("hn_risk_disclaimer")
    s.b.customer(s.say("c_ack"))
    s.branch(_pick(s.rng, OTHER_BRANCHES))
    s.extras()
    s.closing()


USE_CASES: dict[str, Any] = {
    "collections": collections,
    "kyc": kyc,
    "wealth_advisory": wealth,
}
USE_CASE_WEIGHTS = (("collections", 0.55), ("kyc", 0.20), ("wealth_advisory", 0.25))
