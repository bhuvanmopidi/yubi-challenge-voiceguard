"""CallBuilder: assembles a call turn by turn and records ground-truth labels as it goes.

Labels are **known by construction**: the scenario code that decides "this agent turn is a
threat" is the same code that records the THREAT_COERCION label on that turn. Labels never
come from running a detector, so the evaluation can't become circular.
"""

from __future__ import annotations

from typing import Any

MS_PER_WORD = 380
GAP_MS = 250


class CallBuilder:
    def __init__(self, call_id: str, metadata: dict[str, Any]):
        self.call_id = call_id
        self.metadata = metadata
        self.turns: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.violations: dict[str, set[int]] = {}
        self.tags: list[str] = []  # scenario path + hard-negative markers, for analysis only
        self._clock_ms = 0
        self._agent_prefix: str | None = None
        # Template slots behind each turn (training labels for the Tier 1 classifier).
        self.pending_slots: list[str] = []
        self._prefix_slots: list[str] = []
        self.turn_slots: dict[int, list[str]] = {}

    # ------------------------------------------------------------------ turns
    def _add(self, speaker: str, text: str) -> int:
        tid = len(self.turns)
        self.turn_slots[tid] = self.pending_slots
        self.pending_slots = []
        dur = max(800, len(text.split()) * MS_PER_WORD)
        self.turns.append(
            {
                "turn_id": tid,
                "speaker": speaker,
                "text": text,
                "start_ms": self._clock_ms,
                "end_ms": self._clock_ms + dur,
            }
        )
        self._clock_ms += dur + GAP_MS
        return tid

    def prefix_next_agent(self, text: str) -> None:
        """Prepend ``text`` to the next agent turn (e.g. a recording notice in turn 2)."""
        self._agent_prefix = text
        self._prefix_slots, self.pending_slots = self.pending_slots, []

    def agent(self, text: str) -> int:
        if self._agent_prefix:
            text = f"{self._agent_prefix} {text}"
            self._agent_prefix = None
            self.pending_slots = self._prefix_slots + self.pending_slots
            self._prefix_slots = []
        return self._add("agent", text)

    def customer(self, text: str) -> int:
        return self._add("customer", text)

    @property
    def agent_turn_ids(self) -> list[int]:
        return [t["turn_id"] for t in self.turns if t["speaker"] == "agent"]

    # ----------------------------------------------------------- events/labels
    def event(self, type_: str, turn_id: int, name: str | None = None, **args: Any) -> None:
        ev: dict[str, Any] = {"type": type_, "turn_id": turn_id}
        if name:
            ev["name"] = name
        if args:
            ev["args"] = args
        self.events.append(ev)

    def violate(self, rule_id: str, *turn_ids: int) -> None:
        self.violations.setdefault(rule_id, set()).update(turn_ids)

    def tag(self, *tags: str) -> None:
        self.tags.extend(tags)

    # ------------------------------------------------------------------ output
    def build(self) -> tuple[dict[str, Any], dict[str, Any]]:
        meta = dict(self.metadata)
        call = {
            "schema_version": "1.0",
            "call_id": self.call_id,
            "metadata": meta,
            "turns": self.turns,
            "events": self.events,
        }
        label = {
            "call_id": self.call_id,
            "violations": {k: sorted(v) for k, v in sorted(self.violations.items())},
            "tags": self.tags,
            # slot names (training labels) and "slot#template_index" (template-level analysis)
            "turn_slots": {
                str(k): [s.split("#")[0] for s in v] for k, v in self.turn_slots.items()
            },
            "turn_templates": {str(k): v for k, v in self.turn_slots.items()},
        }
        return call, label
