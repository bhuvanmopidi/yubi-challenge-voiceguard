"""Durable verdict store: a call is never audited twice across runs.

Key = (content sha256 of the input record, policy_version). ``policy_version`` already
includes the policy-pack + lexicon hash, the Tier 1 model hash and the Tier 2 model/prompt
version, so any change that could change a verdict produces a new key and a re-audit,
while re-sending the same content under the same policy reuses the stored verdict.

SQLite with WAL journaling; the PRIMARY KEY makes duplicates impossible even with several
writers (``INSERT OR IGNORE``: the first writer wins, later ones are no-ops).
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from voiceguard.schemas import CallVerdict

SCHEMA = """
CREATE TABLE IF NOT EXISTS verdicts (
    content_sha256  TEXT NOT NULL,
    policy_version  TEXT NOT NULL,
    call_id         TEXT,
    status          TEXT NOT NULL,
    verdict_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (content_sha256, policy_version)
);
"""


class VerdictStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()

    def get(self, content_sha256: str, policy_version: str) -> CallVerdict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT verdict_json FROM verdicts WHERE content_sha256=? AND policy_version=?",
                (content_sha256, policy_version),
            ).fetchone()
        return CallVerdict.model_validate_json(row[0]) if row else None

    def put(self, verdict: CallVerdict) -> bool:
        """Insert; returns False if this (content, policy) was already stored (no overwrite)."""
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO verdicts "
                "(content_sha256, policy_version, call_id, status, verdict_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (verdict.input_sha256, verdict.policy_version, verdict.call_id,
                 verdict.status.value, verdict.model_dump_json()),
            )  # fmt: skip
            self._db.commit()
            return cur.rowcount == 1

    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._db.close()
