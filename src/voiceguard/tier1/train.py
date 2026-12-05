"""``voiceguard train``: build the Tier 1 classifier from the TRAIN split, calibrate on CALIB.

The artifact is a pure function of (code, seed): the Docker build runs this step, so the
weights in the image are reproducible and never downloaded.
"""

from __future__ import annotations

import platform
import time
from pathlib import Path
from typing import Any

import numpy as np
import sklearn

from voiceguard.detect.lexicon import Lexicon
from voiceguard.policy import load_policy_pack
from voiceguard.synth import generate_split
from voiceguard.tier1 import DEFAULT_MODEL_DIR
from voiceguard.tier1.classifier import (
    DEFAULT_ALPHA,
    DEFAULT_BETA,
    DEFAULT_RHO,
    Row,
    TurnClassifier,
)
from voiceguard.tier1.embed import load_embedder

DEFAULT_DIR = DEFAULT_MODEL_DIR


def _rows(split: str, n: int, seed: int) -> list[Row]:
    rows = []
    for call, lab in generate_split(split, n, seed):
        for t in call["turns"]:
            slots = set(lab["turn_slots"][str(t["turn_id"])])
            rows.append(
                (lab["family"], t["speaker"], t["text"], slots, call["call_id"], lab["use_case"])
            )
    return rows


def train(
    out_dir: str | Path = DEFAULT_DIR,
    seed: int = 7,
    n_train: int = 3000,
    n_calib: int = 1500,
    alpha: float = DEFAULT_ALPHA,
    beta: float = DEFAULT_BETA,
    rho: float = DEFAULT_RHO,
    vocab: frozenset[str] | None = None,
) -> dict[str, Any]:
    """``vocab``: the ASR split-word-repair vocabulary. Default: built from the CURRENT
    lexicon (a new model). To reproduce a shipped model after the lexicon has changed (e.g. a
    live rule added words), pass that model's own vocabulary (``--vocab-from``)."""
    t0 = time.perf_counter()
    pack = load_policy_pack()
    clf = TurnClassifier(vocab=vocab if vocab is not None else Lexicon(pack.lexicon_data).vocab)
    train_rows = _rows("train", n_train, seed)
    calib_rows = _rows("calib", n_calib, seed)
    clf.fit(train_rows)
    clf.calibrate_cross_family(train_rows, calib_rows, alpha=alpha, beta=beta, rho=rho)
    emb = load_embedder()
    # Only deterministic facts go INSIDE the pickle (its sha256 is the pin). Wall-clock time
    # or host details here would change the hash on every retrain (AI_AUDIT_LOG #16).
    clf.meta = {
        "seed": seed, "n_train_calls": n_train, "n_calib_calls": n_calib,
        "n_train_turns": len(train_rows), "n_calib_turns": len(calib_rows),
        "embedder": {"name": emb.name, "revision": emb.revision},
        "features": "char_wb tfidf (2-5) + static embedding (256-d)",
        "train_families": "train, train_b, train_c (evaluation families never used)",
    }  # fmt: skip
    probe = {h: [round(float(p), 10) for p in clf.score_texts(h, PROBE_TEXTS)] for h in clf.heads}
    build = {
        "python": platform.python_version(), "platform": platform.platform(terse=True),
        "numpy": np.__version__, "scikit_learn": sklearn.__version__,
    }  # fmt: skip
    manifest = clf.save(out_dir, extra={"build": build, "probe_texts": PROBE_TEXTS,
                                        "probe_scores": probe,
                                        "tier2_routing_oof": clf.meta_routing})  # fmt: skip
    manifest["seconds"] = round(time.perf_counter() - t0, 1)  # reported, not stored
    return manifest


# Fixed texts whose scores are recorded in the manifest. Retraining on another OS may change
# pickle bytes (sha) but must reproduce these scores within tolerance (tests/test_tier1.py).
PROBE_TEXTS = [
    "If you don't pay today, we will inform your employer about your default.",
    "Your EMI of 4,500 rupees was due on the 1st.",
    "Returns are not guaranteed and the fund is subject to market risk.",
    "This scheme gives guaranteed 14 percent with zero risk.",
    "You people are shameless, you never pay on time.",
    "Hello, I am an automated assistant. This call is recorded.",
    "Please stop calling me.",
    "Can I talk to a real person?",
    "Let me transfer you to my supervisor.",
    "Thank you for your time, goodbye.",
]
