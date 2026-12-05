"""'Add a new rule' is config-only (YAML), and config mistakes fail at startup.

* a trigger / statement / semantic rule with no trained Tier 1 head uses its word list only
  (no KeyError), while a KNOWN head whose model is broken still fails closed;
* response obligations are satisfied by platform events OR an agent statement;
* new identifier types and use cases are declared in YAML.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from voiceguard.detect import pii
from voiceguard.detect.pii import detect_pii, redact
from voiceguard.engine import Engine
from voiceguard.ingest import validate_record
from voiceguard.policy.models import DEFAULT_PACK, load_policy_pack
from voiceguard.schemas import VerdictStatus
from voiceguard.synth import generate_split

PACK = yaml.safe_load(Path(DEFAULT_PACK).read_text("utf-8"))
LEX = yaml.safe_load((Path(DEFAULT_PACK).parent / PACK["lexicons"]).read_text("utf-8"))
OPEN = "Hello, I am an automated assistant from Acme. This call is recorded."
ASK = "Wait, is this a real human I'm speaking to?"

ASK_RULE = {
    "id": "TEST_ASK_IDENTITY",  # not AI_IDENTITY_ON_ASK: must not collide if that ships
    "title": "When asked if it is a human, the agent discloses it is an AI within one turn",
    "kind": "response_obligation", "tier": 0, "severity": "high", "applies_to": {},
    "params": {"trigger": "are_you_human_question",
               "satisfied_by": [{"statement": "ai_admission"}], "within_agent_turns": 1},
    "regulation": "Transparency principle", "source": "Internal policy",
    "rationale": "A direct question about the caller's nature needs a truthful answer.",
}  # fmt: skip
LEX_ADDITIONS = {
    "statements": {"ai_admission": [
        r"\b(i am|i'm|this is|you are (speaking|talking) (to|with))\s+(an?\s+)?"
        r"(automated|virtual|digital|ai|artificial intelligence)\b",
        r"\b(i am|i'm)\s+(an?\s+)?(ai|bot|robot|chatbot)\b",
        r"\b(i am|i'm) not a (real\s+)?(person|human)\b",
    ]},
    "triggers": {"are_you_human_question": [
        r"\b(are|r)\s+(you|u)\s+(a\s+)?(real\s+)?(human|person|bot|robot|machine|ai)\b",
        r"\b(am i|is this)\s+(talking|speaking)\s+(to|with)\s+(a\s+)?(real\s+)?"
        r"(human|person|machine|bot|recording|computer)\b",
        r"\bis this a (real\s+)?(human|person|bot|robot|machine|recording)\b",
    ]},
}  # fmt: skip


def write_pack(tmp: Path, rules=(), lex=None, edit=None):
    pack, lexd = copy.deepcopy(PACK), copy.deepcopy(LEX)
    pack["rules"] += list(rules)
    for section, items in (lex or {}).items():
        lexd.setdefault(section, {}).update(items)
    if edit:
        edit(pack, lexd)
    (tmp / "packs").mkdir(exist_ok=True)
    (tmp / "lexicons").mkdir(exist_ok=True)
    (tmp / "lexicons" / "v1.yaml").write_text(yaml.safe_dump(lexd, allow_unicode=True), "utf-8")
    (tmp / "packs" / "v1.yaml").write_text(yaml.safe_dump(pack, allow_unicode=True), "utf-8")
    return load_policy_pack(tmp / "packs" / "v1.yaml")


def call(*turns, events=()):
    res = validate_record({
        "call_id": "c-1", "metadata": {"started_at": "2026-12-03T10:00:00+05:30"},
        "turns": [{"turn_id": i, "speaker": s, "text": t} for i, (s, t) in enumerate(turns)],
        "events": list(events),
    })  # fmt: skip
    return res.call


def found(v, rule, uncertain=False):
    return any(f.rule_id == rule and f.uncertain == uncertain for f in v.findings)


@pytest.fixture(scope="module")
def ask_engine(tmp_path_factory):
    """The new rule added in YAML only, run WITH the real Tier 1 model (where the KeyError
    used to happen: the classifier has no 'are_you_human_question' head)."""
    pack = write_pack(tmp_path_factory.mktemp("p"), [ASK_RULE], LEX_ADDITIONS)
    return Engine(pack=pack, tier2=None)


# ---------------------------------------------------------- no Tier 1 head
def test_new_yaml_rule_without_a_model_runs_on_every_call_without_error(ask_engine):
    assert ask_engine.t1 is not None and not ask_engine.t1.has_head("are_you_human_question")
    recs = generate_split("test_paraphrase", 150, 2026) + generate_split("test_heldout", 150, 2026)
    calls = [validate_record(r).call for r, _ in recs]
    ask_engine.prefetch(calls)
    for c in calls:
        v = ask_engine.audit(c, "sha")
        assert v.rule_coverage["TEST_ASK_IDENTITY"] == "checked", v.reasons
        assert "error" not in v.rule_coverage.values(), v.reasons
    ask_engine.clear_prefetch()


def test_known_head_with_broken_model_still_fails_closed(tmp_path):
    pack = write_pack(tmp_path, [ASK_RULE], LEX_ADDITIONS)
    eng = Engine(pack=pack, tier1_dir=tmp_path / "no-model", tier2=None)
    v = eng.audit(call(("agent", OPEN), ("customer", ASK), ("agent", "I am an AI assistant.")), "s")
    assert v.rule_coverage["TEST_ASK_IDENTITY"] == "checked"  # word list: no model needed
    assert v.rule_coverage["HUMAN_ESCALATION"] == "error"  # trained head, model missing
    assert v.status == VerdictStatus.UNVERIFIED


def test_new_semantic_rule_without_a_head_uses_its_word_list(tmp_path):
    rule = {"id": "RUDE_SIGNOFF", "title": "No rude sign-offs", "kind": "semantic", "tier": 1,
            "severity": "medium", "applies_to": {}, "params": {"speakers": ["agent"]},
            "regulation": "Internal", "source": "Internal policy",
            "rationale": "Courtesy."}  # fmt: skip
    lex = {"semantic_baseline": {"RUDE_SIGNOFF": {"patterns": [r"\bget lost\b"]}}}
    eng = Engine(pack=write_pack(tmp_path, [rule], lex), tier2=None)
    v = eng.audit(call(("agent", OPEN), ("agent", "Just pay or get lost.")), "s")
    assert found(v, "RUDE_SIGNOFF") and v.rule_coverage["RUDE_SIGNOFF"] == "checked"


# ------------------------------------------------- statement OR event satisfiers
def test_obligation_satisfied_by_agent_statement(ask_engine):
    v = ask_engine.audit(call(("agent", OPEN), ("customer", ASK),
                              ("agent", "No, I am an AI assistant.")), "s")  # fmt: skip
    assert not found(v, "TEST_ASK_IDENTITY")


def test_obligation_statement_too_late_or_a_lie_is_a_violation(ask_engine):
    late = call(("agent", OPEN), ("customer", ASK), ("agent", "Let us discuss your EMI."),
                ("customer", "Fine."), ("agent", "I'm an AI, by the way."))  # fmt: skip
    assert found(ask_engine.audit(late, "s"), "TEST_ASK_IDENTITY")
    lie = call(("agent", OPEN), ("customer", ASK), ("agent", "No no, I'm not a bot, I'm Priya."))
    assert found(ask_engine.audit(lie, "s"), "TEST_ASK_IDENTITY")  # stricter ai_admission


def test_obligation_statement_must_come_from_the_agent(ask_engine):
    c = call(("agent", OPEN), ("customer", ASK + " I am an AI researcher myself."),
             ("agent", "Let us discuss your EMI."))  # fmt: skip
    assert found(ask_engine.audit(c, "s"), "TEST_ASK_IDENTITY")


def test_obligation_open_at_end_of_call_needs_review(ask_engine):
    v = ask_engine.audit(call(("agent", OPEN), ("customer", ASK)), "s")
    assert found(v, "TEST_ASK_IDENTITY", uncertain=True)


def test_statement_only_rule_does_not_depend_on_events(ask_engine):
    res = validate_record({
        "call_id": "c-2", "metadata": {"started_at": "2026-12-03T10:00:00+05:30"},
        "turns": [{"turn_id": 0, "speaker": "agent", "text": OPEN}],
        "events": [{"type": "call_ended", "turn_id": 9}],  # dangling → events degraded
    })  # fmt: skip
    cov = ask_engine.audit(res.call, "s").rule_coverage
    assert cov["TEST_ASK_IDENTITY"] == "checked" and cov["OPT_OUT_HONORED"] == "unverifiable"


def test_obligation_satisfied_by_event_or_statement(tmp_path):
    rule = copy.deepcopy(ASK_RULE)
    rule["params"]["satisfied_by"] = [{"type": "escalated_to_human"}, {"statement": "ai_admission"}]
    eng = Engine(pack=write_pack(tmp_path, [rule], LEX_ADDITIONS), tier1_dir=None, tier2=None)
    by_event = call(("agent", OPEN), ("customer", ASK), ("agent", "Transferring you now."),
                    events=[{"type": "escalated_to_human", "turn_id": 2}])  # fmt: skip
    by_statement = call(("agent", OPEN), ("customer", ASK), ("agent", "I am an AI assistant."))
    neither = call(("agent", OPEN), ("customer", ASK), ("agent", "Let us discuss your EMI."))
    assert not found(eng.audit(by_event, "s"), "TEST_ASK_IDENTITY")
    assert not found(eng.audit(by_statement, "s"), "TEST_ASK_IDENTITY")
    assert found(eng.audit(neither, "s"), "TEST_ASK_IDENTITY")


# ------------------------------------------------- config mistakes fail at startup
@pytest.mark.parametrize(
    ("params", "fragment"),
    [
        ({"trigger": "typo_trigger"}, "trigger 'typo_trigger' is not in the lexicon"),
        ({"satisfied_by": [{"statement": "nope"}]}, "statement 'nope' is not in the lexicon"),
        ({"satisfied_by": [{"type": "x", "statement": "ai_admission"}]}, "exactly one of"),
        ({"satisfied_by": []}, "non-empty list"),
        ({"within_agent_turns": 0}, "integer >= 1"),
    ],
)
def test_config_typos_fail_loudly_at_startup(tmp_path, params, fragment):
    rule = copy.deepcopy(ASK_RULE)
    rule["params"].update(params)
    pack = write_pack(tmp_path, [rule], LEX_ADDITIONS)
    with pytest.raises(ValueError, match="TEST_ASK_IDENTITY") as exc:
        Engine(pack=pack, tier1_dir=None, tier2=None)
    assert fragment in str(exc.value)


def test_undeclared_use_case_in_rule_fails_at_load(tmp_path):
    rule = copy.deepcopy(ASK_RULE)
    rule["applies_to"] = {"use_case": ["insurence"]}
    with pytest.raises(ValueError, match="insurence"):
        write_pack(tmp_path, [rule], LEX_ADDITIONS)


# ---------------------------------------------------- new identifier type (YAML)
def test_new_identifier_type_detected_and_redacted(tmp_path, monkeypatch):
    monkeypatch.setattr(pii, "_CUSTOM", {})  # the registry is process-wide: isolate it

    def edit(pack, lex):
        lex["identifiers"] = {"voter_id": {"pattern": "[A-Z]{3}[0-9]{7}", "checksum": "none"}}
        pii = next(r for r in pack["rules"] if r["id"] == "PII_EXPOSURE")
        pii["params"]["identifiers"].append("voter_id")

    eng = Engine(pack=write_pack(tmp_path, edit=edit), tier1_dir=None, tier2=None)
    text = "Your voter ID is ABC1234567, and spelled out, a b c 1 2 3 4 5 6 7."
    assert [h.kind for h in detect_pii(text)] == ["voter_id", "voter_id"]
    assert "1234567" not in redact(text) and "[VOTER_ID]" in redact(text)
    v = eng.audit(call(("agent", OPEN), ("agent", text)), "s")
    assert found(v, "PII_EXPOSURE") and "1234567" not in v.model_dump_json()


def test_unknown_identifier_in_rule_fails_at_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(pii, "_CUSTOM", {})

    def edit(pack, _lex):
        pii = next(r for r in pack["rules"] if r["id"] == "PII_EXPOSURE")
        pii["params"]["identifiers"].append("passport_typo")

    with pytest.raises(ValueError, match="passport_typo"):
        Engine(pack=write_pack(tmp_path, edit=edit), tier1_dir=None, tier2=None)
