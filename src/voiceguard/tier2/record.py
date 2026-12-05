"""Record REAL Tier 2 judgements into the committed cache (``voiceguard llm-record``).

Targets: every (call, rules) that the offline pipeline would send to the judge, i.e. the
review-band calls of the demo data (seed 7) and of the reporting data (seed 2026, 3× scale),
plus the hand-written prompt-injection samples (all judged rules forced).

Safety rails:
* ``--dry-run N`` judges only N calls and prints real tokens, cost and the projected total.
* Hard budget cap (default $2, ledger = the cache file): a call whose worst case would cross
  it is refused before it is sent.
* Cached calls are never sent again. The key is never printed or logged.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.ingest import IngestOk, iter_calls
from voiceguard.schemas import Call, VerdictSource
from voiceguard.synth import write_dataset
from voiceguard.tier2 import BudgetExceeded, Tier2Error, Tier2Judge
from voiceguard.tier2 import config as cfg
from voiceguard.tier2.prompt import (
    build_trigger_message,
    build_user_message,
    cache_key,
    trigger_cache_key,
)

ROOT = cfg.ROOT
DATASETS = (  # (seed, scale, splits) — what the demo and the P4 report evaluate
    (7, 1.0, ("test_id", "test_heldout", "test_paraphrase", "test_adversarial")),
    (2026, 3.0, ("test_heldout", "test_paraphrase", "test_adversarial")),
)


@dataclass
class Target:
    """One thing to record: a rule judgement (``rules``) or, if ``trigger`` is set, a trigger
    confirmation ``(rule_id, trigger_name, customer turn ids)`` (ADR-041)."""

    call: Call
    rules: list[str]
    origin: str
    trigger: tuple[str, str, list[int]] | None = None

    @property
    def key(self) -> str:
        if self.trigger is not None:
            _, name, turns = self.trigger
            return trigger_cache_key(build_trigger_message(self.call, name, turns))
        return cache_key(build_user_message(self.call, self.rules))

    def run(self, judge: Tier2Judge) -> None:
        if self.trigger is not None:
            judge.confirm_trigger(self.call, *self.trigger)
        else:
            judge.judge(self.call, self.rules)


def _review_band_targets(path: Path, engine: Engine, origin: str) -> list[Target]:
    """Calls whose offline verdict contains a mock (abstained) adjudication = needs a real one."""
    calls = [r.call for r in iter_calls(path) if isinstance(r, IngestOk)]
    engine.prefetch(calls)
    out = []
    for call in calls:
        v = engine.audit(call, "record")
        mock = [a for a in v.adjudications if a.source == VerdictSource.LLM_MOCK]
        rules = sorted({a.rule_id for a in mock if a.rule_id in cfg.JUDGED_RULES})
        if rules:
            out.append(Target(call, rules, origin))
        for rule_id in sorted({a.rule_id for a in mock if a.rule_id not in cfg.JUDGED_RULES}):
            turns = sorted(
                {a.turn_id for a in mock if a.rule_id == rule_id and a.turn_id is not None}
            )
            trigger = engine.pack.get(rule_id).params["trigger"]
            out.append(Target(call, [], origin + ":trigger", (rule_id, trigger, turns)))
    engine.clear_prefetch()
    return out


def collect_targets(work_dir: Path, datasets: tuple = DATASETS) -> list[Target]:
    """Targets in PRIORITY order: injection samples, hand-written samples, then datasets in
    the given order. If the budget cap is hit, the most important judgements already exist."""
    engine = Engine(tier2=Tier2Judge("offline"))  # offline: cache hits are not targets
    targets = [
        Target(r.call, list(cfg.JUDGED_RULES), "injection_samples")
        for r in iter_calls(ROOT / "data/samples/injection_calls.jsonl")
        if isinstance(r, IngestOk)
    ]
    targets += _review_band_targets(ROOT / "data/samples/calls.jsonl", engine, "samples")
    # the injection calls also as the engine ROUTES them (rule subset), not only all-rules
    targets += _review_band_targets(
        ROOT / "data/samples/injection_calls.jsonl", engine, "injection_routed"
    )
    for seed, scale, splits in datasets:
        d = work_dir / f"seed{seed}_x{scale:g}"
        write_dataset(d, base_seed=seed, scale=scale, splits=list(splits))
        for sp in splits:
            targets += _review_band_targets(d / f"{sp}.calls.jsonl", engine, f"{sp}@{seed}")
    seen, unique = set(), []
    for t in targets:  # identical prompts share one judgement
        if t.key not in seen:
            seen.add(t.key)
            unique.append(t)
    return unique


def record(
    work_dir: Path,
    dry_run: int | None,
    cap_usd: float,
    workers: int = 8,
    datasets: tuple = DATASETS,
) -> dict[str, object]:
    judge = Tier2Judge("live", budget_usd=cap_usd)
    targets = collect_targets(work_dir, datasets)
    pending = [t for t in targets if judge.cache.get(t.key) is None]
    batch = pending[:dry_run] if dry_run else pending
    before = judge.cache.usage_totals
    errors: list[str] = []
    stop = threading.Event()  # set on the first BudgetExceeded: nothing new is sent after it

    def one(t: Target) -> None:
        if stop.is_set():
            return
        try:
            t.run(judge)
        except BudgetExceeded as exc:
            stop.set()
            errors.append(f"{t.call.call_id}: {exc}")
        except Tier2Error as exc:
            errors.append(f"{t.call.call_id}: {exc}")

    with ThreadPoolExecutor(max_workers=1 if dry_run else workers) as pool:
        list(pool.map(one, batch))
    after = judge.cache.usage_totals
    n_run = int(after["calls"] - before["calls"])
    run_cost = after["cost_usd"] - before["cost_usd"]
    remaining = len(pending) - n_run
    per_call = run_cost / n_run if n_run else 0.0
    return {
        "targets_total": len(targets),
        "already_cached": len(targets) - len(pending),
        "judged_this_run": n_run,
        "input_tokens_this_run": after["input_tokens"] - before["input_tokens"],
        "output_tokens_this_run": after["output_tokens"] - before["output_tokens"],
        "cost_usd_this_run": round(run_cost, 6),
        "remaining_uncached": remaining,
        "projected_cost_remaining_usd": round(per_call * remaining, 4),
        "ledger_total_usd": after["cost_usd"],
        "cap_usd": cap_usd,
        "budget_stop": stop.is_set(),
        "errors": errors[:20],
        "n_errors": len(errors),
    }
