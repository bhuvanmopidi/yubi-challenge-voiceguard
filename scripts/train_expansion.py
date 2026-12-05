"""Time-boxed training-expansion experiment (hardening item 5).

Question: does training on MORE data from the same training families (3,000 → 9,000 calls)
improve Tier 1? No new templates are written: anything written after looking at evaluation
errors would be tuning on the test set.

DECISION RULE (fixed before running, same discipline as tier1/seeds.py):
    Adopt the expanded model only if its out-of-family CALIBRATION average precision for
    THREAT_COERCION improves by >= 0.01 over the shipped size. Evaluation numbers are reported
    but are NOT an input to the decision. Even then, shipping needs a new model pin AND
    re-recording Tier 2 for calls the new model routes differently (API spend), so it's a
    separate, approved step.

    uv run python scripts/train_expansion.py      # ~5 min
Writes out/train_expansion/report.json.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from voiceguard.engine import Engine
from voiceguard.evaluate import score
from voiceguard.pipeline import audit_file
from voiceguard.synth import write_dataset
from voiceguard.tier1.train import train

SEED = 42  # the shipped seed
SIZES = (3000, 9000)
EVAL_SEED, EVAL_SCALE = 2026, 1.0
EVAL_SPLITS = ("test_heldout", "test_paraphrase", "test_adversarial")
SEMANTIC = ("THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM")


def main() -> int:
    work = Path("out/train_expansion")
    data = work / "eval_data"
    write_dataset(data, base_seed=EVAL_SEED, scale=EVAL_SCALE, splits=list(EVAL_SPLITS))
    report: dict = {"seed": SEED, "rule": "adopt iff calibration AP(THREAT) +0.01", "sizes": {}}
    for n in SIZES:
        t = time.perf_counter()
        m = train(work / f"n{n}", seed=SEED, n_train=n)
        secs = time.perf_counter() - t
        eng = Engine(tier1_dir=work / f"n{n}", tier2=None)  # Tier 0+1 (degraded offline mode)
        res = {
            "train_seconds": round(secs, 1),
            "sha256": m["sha256"],
            "calibration_ap": {
                h: round(m["heads"][h]["oof_average_precision"], 4) for h in SEMANTIC
            },
            "llm_call_rate_oof": m["tier2_routing_oof"]["llm_call_rate"],
            "eval_tier01": {},
        }  # fmt: skip
        for sp in EVAL_SPLITS:
            vp = work / f"n{n}" / "verdicts" / f"{sp}.jsonl"
            audit_file(data / f"{sp}.calls.jsonl", vp, eng)
            per = score(vp, data / f"{sp}.labels.jsonl", eng.pack.rule_ids)["per_rule"]
            res["eval_tier01"][sp] = {
                h: {k: per[h][k] for k in ("tp", "fp", "fn", "precision", "recall")
                    if k in per[h]} for h in SEMANTIC
            }  # fmt: skip
        report["sizes"][n] = res
        print(f"n_train={n}: {secs:.0f}s, calibration AP {res['calibration_ap']}", flush=True)
    base, big = (report["sizes"][n]["calibration_ap"]["THREAT_COERCION"] for n in SIZES)
    report["calibration_ap_gain"] = round(big - base, 4)
    report["adopt"] = big - base >= 0.01
    (work / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
