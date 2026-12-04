"""Build the evaluation splits and write them to disk.

Splits (full table in docs/DATASET.md):

  train, calib, test_id  -> train, train_b, train_c families (familiar wording)
  test_heldout           -> heldout family        (independently written wording)
  test_paraphrase        -> paraphrase_llm family (LLM rewording of train)
  test_adversarial       -> heldout + paraphrase  + mutators, boundary times, injections,
                                                    foreign timezones

Determinism: call ``i`` of split ``s`` uses its own RNG seeded from (base_seed, s, i). The same
seed gives byte-identical files, and changing one split's size never changes another split.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from voiceguard.synth import mutators as mut
from voiceguard.synth.banks import TRAIN_FAMILIES, load_bank
from voiceguard.synth.builder import CallBuilder
from voiceguard.synth.context import in_window, make_context, make_started_at, sample_local_start
from voiceguard.synth.scenarios import (
    ADVERSARIAL_RATES,
    USE_CASE_WEIGHTS,
    USE_CASES,
    Rates,
    Scenario,
)


@dataclass(frozen=True)
class SplitSpec:
    families: tuple[str, ...]
    adversarial: bool = False
    utc_timestamps: float = 0.0  # share of calls whose started_at is written in UTC
    default_n: int = 500
    rates: Rates = field(default_factory=Rates)


SPLITS: dict[str, SplitSpec] = {
    "train": SplitSpec(TRAIN_FAMILIES, default_n=3000),
    "calib": SplitSpec(TRAIN_FAMILIES, default_n=1500),
    "test_id": SplitSpec(TRAIN_FAMILIES, default_n=600),
    "test_heldout": SplitSpec(("heldout",), utc_timestamps=0.3, default_n=600),
    "test_paraphrase": SplitSpec(("paraphrase_llm",), default_n=600),
    "test_adversarial": SplitSpec(
        ("heldout", "paraphrase_llm"),
        adversarial=True,
        utc_timestamps=0.3,
        default_n=600,
        rates=ADVERSARIAL_RATES,
    ),  # fmt: skip
}

OUTSIDE_WINDOW_RATE = 0.12
FOREIGN_TZ = ("Asia/Dubai", "Europe/London", "America/New_York", "Asia/Singapore")


def _seed(*parts: object) -> int:
    return int(hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:16], 16)


def _pick(rng: random.Random, options: tuple[tuple[str, float], ...]) -> str:
    names, weights = zip(*options, strict=True)
    return rng.choices(names, weights=weights, k=1)[0]


def generate_call(split: str, index: int, base_seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = SPLITS[split]
    rng = random.Random(_seed(base_seed, split, index))
    family = rng.choice(spec.families)
    bank = load_bank(family)
    use_case = _pick(rng, USE_CASE_WEIGHTS)
    direction = "inbound" if (use_case == "kyc" and rng.random() < 0.5) else "outbound"

    # ---- call time: decide the ground truth first, then sample a time that satisfies it
    customer_tz = (
        rng.choice(FOREIGN_TZ) if spec.adversarial and rng.random() < 0.25 else "Asia/Kolkata"
    )
    want_inside = rng.random() >= OUTSIDE_WINDOW_RATE
    boundary = spec.adversarial and rng.random() < 0.3
    local_t = sample_local_start(rng, want_inside, boundary)
    express_in = "UTC" if rng.random() < spec.utc_timestamps else None
    started_iso, local_dt = make_started_at(rng, local_t, customer_tz, express_in)
    assert in_window(local_dt) == want_inside  # generator self-check

    metadata = {
        "started_at": started_iso,
        "customer_timezone": customer_tz,
        "use_case": use_case,
        "direction": direction,
        "language": "hi-en" if family == "heldout" else "en",
        "agent_id": f"va-{use_case[:4]}-{rng.randint(1, 9):02d}",
    }
    call_id = f"{split}-{index:06d}"
    b = CallBuilder(call_id, metadata)
    pii_kind = rng.choice(("pan", "aadhaar", "card"))
    ctx, pii = make_context(rng, pii_kind)
    s = Scenario(b, bank, ctx, pii, rng, spec.rates)
    USE_CASES[use_case](s)
    s.finish_opening_labels()

    if direction == "outbound" and not want_inside:
        b.violate("CALL_WINDOW")  # metadata-level: no turn evidence
    if boundary:
        b.tag("boundary_time")
    if direction == "inbound" and not want_inside:
        b.tag("hn_inbound_outside_window")
    if customer_tz != "Asia/Kolkata":
        b.tag("foreign_timezone")

    call, label = b.build()

    applied: list[str] = []
    if spec.adversarial:
        names = rng.sample(sorted(mut.MUTATORS), k=rng.randint(1, 3))
        for name in sorted(names, key=list(mut.MUTATORS).index):  # fixed application order
            call = mut.MUTATORS[name](call, rng)
            applied.append(name)

    label.update(
        split=split, family=family, use_case=use_case, direction=direction, mutations=applied
    )
    return call, label


def generate_split(split: str, n: int, base_seed: int) -> list[tuple[dict, dict]]:
    return [generate_call(split, i, base_seed) for i in range(n)]


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> str:
    blob = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    path.write_text(blob, encoding="utf-8", newline="\n")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def write_dataset(
    out_dir: str | Path, base_seed: int = 7, scale: float = 1.0, splits: list[str] | None = None
) -> dict[str, Any]:
    """Generate splits; write ``<split>.calls.jsonl``, ``<split>.labels.jsonl`` and a manifest.

    Labels live in a separate file so the audit pipeline can never read them by accident.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"base_seed": base_seed, "scale": scale, "splits": {}}
    for name in splits or list(SPLITS):
        n = max(1, round(SPLITS[name].default_n * scale))
        pairs = generate_split(name, n, base_seed)
        calls = [c for c, _ in pairs]
        labels = [lab for _, lab in pairs]
        prevalence = Counter(r for lab in labels for r in lab["violations"])
        manifest["splits"][name] = {
            "n_calls": n,
            "n_turns": sum(len(c["turns"]) for c in calls),
            "families": dict(Counter(lab["family"] for lab in labels)),
            "calls_with_violation": sum(1 for lab in labels if lab["violations"]),
            "violations_by_rule": dict(sorted(prevalence.items())),
            "mutations": dict(Counter(m for lab in labels for m in lab["mutations"])),
            "calls_sha256": _write_jsonl(out / f"{name}.calls.jsonl", calls),
            "labels_sha256": _write_jsonl(out / f"{name}.labels.jsonl", labels),
        }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest
