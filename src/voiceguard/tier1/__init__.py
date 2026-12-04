"""Tier 1: calibrated turn classifier (static embeddings + char n-grams).

The trained model is COMMITTED under ``models/tier1/`` (no training at build time) and pinned
here by sha256. ``make train`` reproduces it. The engine refuses (fails closed on) any model
whose hash differs from this pin. Updating the model means updating this constant in the same
commit, which makes every model change visible in code review.
"""

from pathlib import Path

DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[3] / "models" / "tier1"
PINNED_MODEL_SHA256 = "6e575d076215d05943acdc1dc812b9f301c01527f38ee7982fa4652ca671ee9c"
