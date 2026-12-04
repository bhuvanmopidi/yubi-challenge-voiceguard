"""Score verdicts against ground-truth labels (evaluation only; reads the separate label files).

Unit of evaluation: (call, rule) pairs.
* predicted positive = the verdict has a *confirmed* (non-uncertain) finding for that rule
* uncertain findings are counted separately as ``review`` (sent to humans)
* ground-truth positive = the rule id is in the label's ``violations``

Rules that don't apply to a call (e.g. MISLEADING_FINANCIAL_CLAIM on a KYC call) are still
scored: the ground truth there is always negative, so any finding is a false positive.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def score(
    verdicts_path: str | Path, labels_path: str | Path, rule_ids: list[str]
) -> dict[str, Any]:
    verdicts = {v["call_id"]: v for v in _load_jsonl(Path(verdicts_path))}
    labels = _load_jsonl(Path(labels_path))
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: dict(tp=0, fp=0, fn=0, tn=0, review=0, review_pos=0)
    )
    missing = 0
    call_level = dict(tp=0, fp=0, fn=0, tn=0)
    for lab in labels:
        v = verdicts.get(lab["call_id"])
        if v is None:
            missing += 1
            continue
        confirmed = {f["rule_id"] for f in v["findings"] if not f["uncertain"]}
        uncertain = {f["rule_id"] for f in v["findings"] if f["uncertain"]}
        truth = set(lab["violations"])
        for r in rule_ids:
            c = counts[r]
            pred, true = r in confirmed, r in truth
            if r in uncertain and not pred:
                c["review"] += 1
                c["review_pos"] += int(true)  # a real violation a human will see
            c["tp" if pred and true else "fp" if pred else "fn" if true else "tn"] += 1
        pred_call, true_call = v["status"] == "FAIL", bool(truth)
        key = (
            "tp" if pred_call and true_call else "fp" if pred_call else "fn" if true_call else "tn"
        )
        call_level[key] += 1

    def prf(c: dict[str, int]) -> dict[str, Any]:
        p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else None
        r = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else None
        f1 = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
        npos = c["tp"] + c["fn"]
        # caught = confirmed OR sent to human review (the violation reaches a person)
        caught = (c["tp"] + c.get("review_pos", 0)) / npos if npos else None
        return {**c, "precision": p, "recall": r, "f1": f1, "caught_incl_review": caught}

    n_review = sum(
        1 for lab in labels if verdicts.get(lab["call_id"], {}).get("status") == "NEEDS_REVIEW"
    )
    return {
        "n_labels": len(labels),
        "call_review_rate": n_review / len(labels) if labels else 0.0,
        "missing_verdicts": missing,
        "per_rule": {r: prf(counts[r]) for r in rule_ids},
        "call_level": prf(call_level),
    }


def fmt(x: float | None) -> str:
    return "  -  " if x is None else f"{x:.3f}"
