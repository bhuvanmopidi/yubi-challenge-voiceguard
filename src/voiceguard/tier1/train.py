"""``voiceguard train``: build the Tier 1 classifier from the TRAIN split, calibrate on CALIB.

The artifact is a pure function of (code, seed): the Docker build runs this step, so the
weights in the image are reproducible and never downloaded.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from voiceguard.detect.lexicon import Lexicon
from voiceguard.policy import load_policy_pack
from voiceguard.synth import generate_split
from voiceguard.tier1.classifier import (
    DEFAULT_ALPHA,
    DEFAULT_BETA,
    DEFAULT_RHO,
    Row,
    TurnClassifier,
)
from voiceguard.tier1.embed import load_embedder

DEFAULT_DIR = Path("artifacts/tier1")


def _rows(split: str, n: int, seed: int) -> list[Row]:
    rows = []
    for call, lab in generate_split(split, n, seed):
        for t in call["turns"]:
            slots = set(lab["turn_slots"][str(t["turn_id"])])
            rows.append((lab["family"], t["speaker"], t["text"], slots))
    return rows


def train(
    out_dir: str | Path = DEFAULT_DIR,
    seed: int = 7,
    n_train: int = 3000,
    n_calib: int = 1500,
    alpha: float = DEFAULT_ALPHA,
    beta: float = DEFAULT_BETA,
    rho: float = DEFAULT_RHO,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    pack = load_policy_pack()
    clf = TurnClassifier(vocab=Lexicon(pack.lexicon_data).vocab)
    train_rows = _rows("train", n_train, seed)
    calib_rows = _rows("calib", n_calib, seed)
    clf.fit(train_rows)
    clf.calibrate_cross_family(train_rows, calib_rows, alpha=alpha, beta=beta, rho=rho)
    emb = load_embedder()
    clf.meta = {
        "seed": seed, "n_train_calls": n_train, "n_calib_calls": n_calib,
        "n_train_turns": len(train_rows), "n_calib_turns": len(calib_rows),
        "embedder": {"name": emb.name, "revision": emb.revision},
        "features": "char_wb tfidf (2-5) + static embedding (256-d)",
        "train_families": "train, train_b, train_c (evaluation families never used)",
        "seconds": round(time.perf_counter() - t0, 1),
    }  # fmt: skip
    return clf.save(out_dir)
