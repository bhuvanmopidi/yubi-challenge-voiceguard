"""Tier 2 screening trade-off on CALIBRATION data only (out-of-family scores, shipped seed).

For each target recall r: the per-head screening threshold that keeps r of out-of-family
calibration positives, the share of CALLS that would be routed to the LLM, and projected
cost. No evaluation (test) data is used.

    uv run python scripts/screening_curve.py --cost-per-call 0.000333
"""

import argparse
import json
import math

import numpy as np

from voiceguard.detect.lexicon import Lexicon
from voiceguard.policy import load_policy_pack
from voiceguard.tier1 import DEFAULT_MODEL_DIR
from voiceguard.tier1.classifier import HEADS, SCREENED_HEADS, TurnClassifier, load_classifier
from voiceguard.tier1.train import _rows

ap = argparse.ArgumentParser()
ap.add_argument("--cost-per-call", type=float, required=True, help="measured USD per judged call")
args = ap.parse_args()

manifest = json.loads((DEFAULT_MODEL_DIR / "manifest.json").read_text("utf-8"))
seed = manifest["seed"]
clf = load_classifier(DEFAULT_MODEL_DIR)
vocab = Lexicon(load_policy_pack().lexicon_data).vocab
train_rows, calib_rows = _rows("train", 3000, seed), _rows("calib", 1500, seed)

oof = {h: [] for h in SCREENED_HEADS}  # (calibrated p, is_positive, call_id)
for fam in sorted({r[0] for r in train_rows}):
    fold = TurnClassifier(vocab)
    fold.fit([r for r in train_rows if r[0] != fam])
    held = [r for r in calib_rows if r[0] == fam]
    for h in SCREENED_HEADS:
        spk, slots = HEADS[h]
        rows = [r for r in held if r[1] == spk]
        raw = fold.turn_raw(h, [r[2] for r in rows]).reshape(-1, 1)
        probs = clf.heads[h].platt.predict_proba(raw)[:, 1]
        oof[h] += [(float(p), bool(r[3] & slots), r[4]) for p, r in zip(probs, rows, strict=True)]

all_calls = {cid for h in oof for _, _, cid in oof[h]}
print(f"seed {seed}: {len(all_calls)} calibration calls (out-of-family scores)\n")
print(f"{'target recall':>13} {'threat t_screen':>15} {'routed calls':>12} "
      f"{'$ / 1k calls':>12} {'$ / day @100k':>13}")  # fmt: skip
for r in (0.80, 0.85, 0.90, 0.95):
    routed = set()
    t_threat = None
    for h in SCREENED_HEADS:
        pos = np.sort([p for p, y, _ in oof[h] if y])
        k = math.floor((1 - r) * (len(pos) + 1))
        t = float(pos[k - 1]) if k >= 1 else 0.0
        t = min(t, clf.heads[h].t_low)
        if h == "THREAT_COERCION":
            t_threat = t
        conf = clf.heads[h].t_confirm
        routed |= {cid for p, _, cid in oof[h] if t <= p < conf}
    frac = len(routed) / len(all_calls)
    per_k = frac * 1000 * args.cost_per_call
    print(f"{r:>13.0%} {t_threat:>15.4f} {frac:>12.1%} {per_k:>12.3f} {per_k * 100:>13.2f}")
