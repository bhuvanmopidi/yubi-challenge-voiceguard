"""Training-stability study + model selection (``voiceguard train-seeds``).

SELECTION RULE (fixed and committed BEFORE any seed was trained; see git history):
    Train one model per seed in ``SEEDS``. Ship the seed whose OUT-OF-FAMILY CALIBRATION
    average precision for THREAT_COERCION is the MEDIAN of the five (ties → lower seed).
    The rule uses calibration data only. Evaluation (test) scores are computed for the report
    but are never an input to the choice.

Report: per seed and mean ± std (sample std, n=5) of Tier 0+1 THREAT precision, recall and
"caught incl. review" on the frozen evaluation splits (reporting seed 2026, ×3), plus the
out-of-fold projected Tier 2 routing rate.
"""

from __future__ import annotations

import json
import shutil
import statistics
from pathlib import Path
from typing import Any

SEEDS = (7, 11, 23, 42, 101)
SELECTION_HEAD = "THREAT_COERCION"
EVAL_SEED, EVAL_SCALE = 2026, 3.0
EVAL_SPLITS = ("test_heldout", "test_paraphrase", "test_adversarial")


def select_median(oof_ap: dict[int, float]) -> int:
    """The seed with the median calibration AP (odd n → exact median; ties → lower seed)."""
    ranked = sorted(oof_ap.items(), key=lambda kv: (kv[1], kv[0]))
    return ranked[(len(ranked) - 1) // 2][0]


def _mean_std(xs: list[float]) -> dict[str, float]:
    return {"mean": statistics.fmean(xs), "std": statistics.stdev(xs) if len(xs) > 1 else 0.0}


def run(work: Path, ship_to: Path | None) -> dict[str, Any]:
    from voiceguard.engine import Engine
    from voiceguard.evaluate import score
    from voiceguard.pipeline import audit_file
    from voiceguard.synth import write_dataset
    from voiceguard.tier1.train import train

    data = work / "eval_data"
    write_dataset(data, base_seed=EVAL_SEED, scale=EVAL_SCALE, splits=list(EVAL_SPLITS))
    per_seed: dict[int, dict[str, Any]] = {}
    for seed in SEEDS:
        mdir = work / f"seed{seed}"
        m = train(mdir, seed=seed)
        eng = Engine(tier1_dir=mdir, tier2=None)  # Tier 0+1 only
        res: dict[str, Any] = {
            "sha256": m["sha256"],
            "oof_ap": m["heads"][SELECTION_HEAD]["oof_average_precision"],
            "llm_call_rate_oof": m["tier2_routing_oof"]["llm_call_rate"],
            "splits": {},
        }
        for sp in EVAL_SPLITS:
            vp = mdir / "verdicts" / f"{sp}.jsonl"
            audit_file(data / f"{sp}.calls.jsonl", vp, eng)
            r = score(vp, data / f"{sp}.labels.jsonl", eng.pack.rule_ids)["per_rule"][
                SELECTION_HEAD
            ]
            res["splits"][sp] = {k: r[k] for k in ("precision", "recall", "caught_incl_review")}
        per_seed[seed] = res
        print(f"[train-seeds] seed {seed}: oof AP {res['oof_ap']:.4f} " + "  ".join(
            f"{sp.replace('test_', '')} P={v['precision'] or 0:.2f} R={v['recall']:.2f}"
            for sp, v in res["splits"].items()))  # fmt: skip
    chosen = select_median({s: r["oof_ap"] for s, r in per_seed.items()})
    summary = {
        sp: {k: _mean_std([per_seed[s]["splits"][sp][k] or 0.0 for s in SEEDS])
             for k in ("precision", "recall", "caught_incl_review")}
        for sp in EVAL_SPLITS
    }  # fmt: skip
    report = {"rule": "median out-of-family calibration AP (THREAT_COERCION)", "seeds": SEEDS,
              "per_seed": per_seed, "mean_std": summary, "chosen_seed": chosen}  # fmt: skip
    (work / "seed_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if ship_to is not None:
        ship_to.mkdir(parents=True, exist_ok=True)
        for f in ("model.pkl", "manifest.json"):
            shutil.copyfile(work / f"seed{chosen}" / f, ship_to / f)
    return report
