"""Load template banks (one YAML file per family) and render templates.

A *slot* is a named role in a conversation (e.g. ``threat``, ``c_opt_out``). Every family
must define exactly the same slots, so any scenario can be rendered in any family.
"""

from __future__ import annotations

import random
import string
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml

BANKS_DIR = Path(__file__).parent / "banks"
TRAIN_FAMILIES = ("train", "train_b", "train_c")  # may be used to build detectors
EVAL_FAMILIES = ("heldout", "paraphrase_llm")  # evaluation only, never trained on
FAMILIES = TRAIN_FAMILIES + EVAL_FAMILIES
ALLOWED_PLACEHOLDERS = frozenset(
    {
        "company", "name", "first", "amount", "due_date", "pay_date", "dob",
        "product", "pct", "pii", "pii_kind", "pii_masked", "ref_number",
    }
)  # fmt: skip


def placeholders(template: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}


@dataclass(frozen=True)
class Bank:
    family: str
    slots: dict[str, tuple[str, ...]]

    def render(self, slot: str, rng: random.Random, ctx: dict[str, str]) -> str:
        return self.pick(slot, rng, ctx)[1]

    def pick(self, slot: str, rng: random.Random, ctx: dict[str, str]) -> tuple[int, str]:
        """(template index, rendered text). ``randrange`` consumes the RNG exactly like
        ``choice`` (both call ``_randbelow(len)``), so datasets are unchanged."""
        idx = rng.randrange(len(self.slots[slot]))
        return idx, self.slots[slot][idx].format(**ctx)


@cache
def load_bank(family: str) -> Bank:
    if family not in FAMILIES:
        raise ValueError(f"unknown template family {family!r}")
    data = yaml.safe_load((BANKS_DIR / f"{family}.yaml").read_text(encoding="utf-8"))
    if data.get("family") != family:
        raise ValueError(f"{family}.yaml declares family={data.get('family')!r}")
    slots = {k: tuple(v) for k, v in data["slots"].items()}
    for slot, templates in slots.items():
        if not templates:
            raise ValueError(f"{family}.{slot} is empty")
        for t in templates:
            bad = placeholders(t) - ALLOWED_PLACEHOLDERS
            if bad:
                raise ValueError(f"{family}.{slot}: unknown placeholder(s) {sorted(bad)} in {t!r}")
    return Bank(family, slots)
