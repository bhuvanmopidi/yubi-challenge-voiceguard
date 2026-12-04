"""Tier 1: calibrated turn classifier (static embeddings + char n-grams).

The trained model is COMMITTED under ``models/tier1/`` (no training at build time) and pinned
here by sha256. ``make train`` reproduces it. The engine refuses (fails closed on) any model
whose hash differs from this pin. Updating the model means updating this constant in the same
commit, which makes every model change visible in code review.
"""

from pathlib import Path

DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[3] / "models" / "tier1"
PINNED_MODEL_SHA256 = "f19b8b784f61eb7dca620cc0055fbc9b4bfb61a1e6261b15f29105c1841a6b53"
