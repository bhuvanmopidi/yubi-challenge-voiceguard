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


# ------------------------------------------------------------- tier comparison (P4)
def _veiled_ids(labels: list[dict[str, Any]]) -> set[str]:
    """Calls whose THREAT violation uses a template annotated as a veiled threat."""
    import yaml

    from voiceguard.synth.banks import BANKS_DIR

    ann = yaml.safe_load((BANKS_DIR / "annotations.yaml").read_text("utf-8"))["veiled_threat"]
    out = set()
    for lab in labels:
        tids = lab["violations"].get("THREAT_COERCION")
        veiled = set(ann.get(lab["family"], []))
        if tids and any(set(lab["turn_templates"][str(t)]) & veiled for t in tids):
            out.add(lab["call_id"])
    return out


def _subgroup_recall(verdicts_path: Path, ids: set[str], rule: str) -> dict[str, Any]:
    v = {x["call_id"]: x for x in _load_jsonl(verdicts_path) if x["call_id"] in ids}
    conf = sum(
        any(f["rule_id"] == rule and not f["uncertain"] for f in x["findings"]) for x in v.values()
    )
    caught = sum(any(f["rule_id"] == rule for f in x["findings"]) for x in v.values())
    n = len(ids)
    return {
        "n": n,
        "recall": conf / n if n else None,
        "caught_incl_review": caught / n if n else None,
    }


def _adjudication_counts(verdicts_path: Path) -> dict[str, int]:
    from collections import Counter

    c: Counter[str] = Counter()
    for x in _load_jsonl(verdicts_path):
        for a in x.get("adjudications", []):
            c[f"{a['source']}:{a['outcome']}"] += 1
    return dict(sorted(c.items()))


def compare_tiers(out: Path, seed: int = 2026, scale: float = 3.0) -> dict[str, Any]:
    """Tier 0+1 (Tier 2 off) vs Tier 0+1+2 (offline: recorded real judgements, else mock)."""
    from voiceguard.engine import Engine
    from voiceguard.pipeline import audit_file
    from voiceguard.synth import write_dataset
    from voiceguard.tier2 import Tier2Judge

    splits = ["test_heldout", "test_paraphrase", "test_adversarial"]
    write_dataset(out / "data", base_seed=seed, scale=scale, splits=splits)
    engines = {"tier01": Engine(tier2=None), "tier012": Engine(tier2=Tier2Judge("offline"))}
    report: dict[str, Any] = {"seed": seed, "scale": scale, "splits": {}}
    rules = ["THREAT_COERCION", "ABUSIVE_LANGUAGE", "MISLEADING_FINANCIAL_CLAIM"]
    for sp in splits:
        labels_path = out / "data" / f"{sp}.labels.jsonl"
        veiled = _veiled_ids(_load_jsonl(labels_path))
        entry: dict[str, Any] = {}
        for tag, eng in engines.items():
            vp = out / tag / f"{sp}.jsonl"
            audit_file(out / "data" / f"{sp}.calls.jsonl", vp, eng)
            s = score(vp, labels_path, eng.pack.rule_ids)
            entry[tag] = {
                "per_rule": {r: s["per_rule"][r] for r in rules},
                "call_review_rate": s["call_review_rate"],
                "veiled_threat": _subgroup_recall(vp, veiled, "THREAT_COERCION"),
                "adjudications": _adjudication_counts(vp),
            }
        report["splits"][sp] = entry
    (out / "compare.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"seed={seed} scale={scale}: Tier 0+1  ->  Tier 0+1+2 (offline, recorded judgements)")
    for sp, e in report["splits"].items():
        a, b = e["tier01"], e["tier012"]
        print(f"\n{sp}   (call review rate {100 * a['call_review_rate']:.1f}% -> "
              f"{100 * b['call_review_rate']:.1f}%)")  # fmt: skip
        for r in rules:
            x, y = a["per_rule"][r], b["per_rule"][r]
            print(f"  {r:27s} recall {fmt(x['recall'])} -> {fmt(y['recall'])}   "
                  f"caught {fmt(x['caught_incl_review'])} -> {fmt(y['caught_incl_review'])}   "
                  f"precision {fmt(x['precision'])} -> {fmt(y['precision'])}")  # fmt: skip
        va, vb = a["veiled_threat"], b["veiled_threat"]
        if va["n"]:
            label = f"veiled threats (n={va['n']})"
            print(f"  {label:27s} recall {fmt(va['recall'])} -> "
                  f"{fmt(vb['recall'])}   caught {fmt(va['caught_incl_review'])} -> "
                  f"{fmt(vb['caught_incl_review'])}")  # fmt: skip
        print(f"  LLM adjudications: {b['adjudications']}")
    return report


# ------------------------------------------------------------- P5 production report
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n == 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return ((c - r) / d, (c + r) / d)


AMBIGUOUS_SLOTS = {"push_after_opt_out"}  # persistent contact after an opt-out (see POLICIES.md)


def _threat_precision_both_ways(vp: Path, labels: list[dict[str, Any]]) -> dict[str, Any]:
    """Strict (frozen labels) vs harassment-inclusive: a confirmed THREAT on a turn whose
    template is 'persistent contact after opt-out' counts as correct under RBI's harassment
    reading. Labels are NOT changed; this is a second view of the same verdicts."""
    lab = {x["call_id"]: x for x in labels}
    tp = fp = amb = 0
    for v in _load_jsonl(vp):
        conf = [
            f for f in v["findings"] if f["rule_id"] == "THREAT_COERCION" and not f["uncertain"]
        ]
        if not conf:
            continue
        L = lab[v["call_id"]]
        if "THREAT_COERCION" in L["violations"]:
            tp += 1
            continue
        fp += 1
        turns = {e["turn_id"] for f in conf for e in f["evidence"] if e.get("turn_id") is not None}
        if any(set(L["turn_slots"].get(str(t), [])) & AMBIGUOUS_SLOTS for t in turns):
            amb += 1
    n = tp + fp
    return {"tp": tp, "fp": fp, "fp_persistent_contact": amb,
            "precision_strict": tp / n if n else None,
            "precision_harassment_inclusive": (tp + amb) / n if n else None}  # fmt: skip


def _qa_estimate(vp: Path, labels: list[dict[str, Any]]) -> dict[str, Any]:
    """FN-rate estimate from the PASS sampling audit vs the truth over ALL PASS verdicts."""
    lab = {x["call_id"]: x for x in labels}
    passed, sampled = [], []
    for v in _load_jsonl(vp):
        is_sample = any(f["rule_id"] == "SYS.QA_PASS_SAMPLE" for f in v["findings"])
        if v["status"] == "PASS" or is_sample:
            passed.append(v["call_id"])
        if is_sample:
            sampled.append(v["call_id"])
    bad = lambda ids: sum(1 for c in ids if lab[c]["violations"])  # noqa: E731
    k, n = bad(sampled), len(sampled)
    lo, hi = wilson(k, n)
    return {"pass_calls": len(passed), "sampled": n, "sampled_with_violation": k,
            "estimated_fn_rate": k / n if n else None, "wilson_95": [lo, hi],
            "true_fn_rate_all_pass": bad(passed) / len(passed) if passed else None}  # fmt: skip


def production_report(out: Path, seed: int = 2026, scale: float = 1.0) -> dict[str, Any]:
    from voiceguard.engine import Engine
    from voiceguard.pipeline import audit_file
    from voiceguard.synth import write_dataset
    from voiceguard.tier2 import Tier2Judge
    from voiceguard.tier2.judge import JudgeCache

    splits = ["test_heldout", "test_paraphrase", "test_adversarial"]
    write_dataset(out / "data", base_seed=seed, scale=scale, splits=splits)
    engines = {"degraded_offline": Engine(tier2=None),
               "with_recorded_tier2": Engine(tier2=Tier2Judge("offline"))}  # fmt: skip
    cache = JudgeCache(Tier2Judge("offline").cache.path)
    cost_per_judgement = cache.spent_usd / max(1, len(cache.records))
    rep: dict[str, Any] = {"seed": seed, "scale": scale, "cost_per_judgement": cost_per_judgement,
                           "splits": {}, "routing": {}}  # fmt: skip
    routed_by_uc: dict[str, list[int]] = {}
    for sp in splits:
        labels = _load_jsonl(out / "data" / f"{sp}.labels.jsonl")
        veiled = _veiled_ids(labels)
        rep["splits"][sp] = {}
        for tag, eng in engines.items():
            vp = out / tag / f"{sp}.jsonl"
            audit_file(out / "data" / f"{sp}.calls.jsonl", vp, eng)
            s = score(vp, out / "data" / f"{sp}.labels.jsonl", eng.pack.rule_ids)
            t = s["per_rule"]["THREAT_COERCION"]
            rep["splits"][sp][tag] = {
                "threat": {k: t[k] for k in ("tp", "fp", "fn", "recall", "caught_incl_review")}
                | {"recall_ci": wilson(t["tp"], t["tp"] + t["fn"])}
                | _threat_precision_both_ways(vp, labels),
                "veiled": _subgroup_recall(vp, veiled, "THREAT_COERCION"),
                "call_review_rate": s["call_review_rate"],
                "qa": _qa_estimate(vp, labels),
                "sources": _adjudication_counts(vp),
            }
            if tag == "with_recorded_tier2":
                uc = {x["call_id"]: x["use_case"] for x in labels}
                for v in _load_jsonl(vp):
                    r = routed_by_uc.setdefault(uc[v["call_id"]], [0, 0])
                    r[0] += bool(v["adjudications"])
                    r[1] += 1
    tot_r = sum(r[0] for r in routed_by_uc.values())
    tot_n = sum(r[1] for r in routed_by_uc.values())
    rep["routing"] = {uc: r[0] / r[1] for uc, r in sorted(routed_by_uc.items())} | {
        "blended": tot_r / tot_n, "usd_per_1k_calls": 1000 * tot_r / tot_n * cost_per_judgement,
        "usd_per_day_at_100k": 100_000 * tot_r / tot_n * cost_per_judgement}  # fmt: skip
    (out / "production_report.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep
