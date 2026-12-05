"""requirements.lock (what the Docker image installs) must agree with uv.lock (the source of truth).

The image installs with `pip install --no-deps --require-hashes -r requirements.lock`: one
small base image and no separate uv image to pull, which matters for the clean-build time
(AI_AUDIT_LOG #28). Regenerate with `make lock` after any dependency change.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {"ruff", "hf-xet"}  # lint tool; HF download accelerator (model is vendored)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _uv_lock() -> dict[str, str]:
    data = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    return {_norm(p["name"]): p["version"] for p in data["package"] if "version" in p}


def _requirements() -> dict[str, str]:
    text = (ROOT / "requirements.lock").read_text("utf-8")
    found = re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", text, flags=re.M)
    return {_norm(n): v for n, v in found}


def test_every_pinned_requirement_matches_uv_lock():
    lock, req = _uv_lock(), _requirements()
    assert req, "requirements.lock is empty"
    mismatched = {n: (v, lock.get(n)) for n, v in req.items() if lock.get(n) != v}
    assert not mismatched, f"run `make lock`: {mismatched}"


def test_every_locked_package_is_installed_except_the_documented_exclusions():
    lock, req = _uv_lock(), _requirements()
    missing = set(lock) - set(req) - EXCLUDED - {"voiceguard"}
    assert not missing, f"run `make lock`: not in requirements.lock: {sorted(missing)}"


def test_every_requirement_is_hash_pinned():
    text = (ROOT / "requirements.lock").read_text("utf-8")
    blocks = re.split(r"\n(?=[A-Za-z0-9])", text.split("\n", 2)[2])
    assert all("--hash=sha256:" in b for b in blocks if b.strip())
