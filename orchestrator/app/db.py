"""Alfred's SQLite database (``/data/alfred.db``).

One small file holds usage records, the audit log, short chat history and
key/value state (paused agents, alert de-duplication). WAL mode keeps writes
safe on the Pi's SD card. Every query is parameterized; no SQL is ever built
from untrusted text.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    day TEXT NOT NULL,
    month TEXT NOT NULL,
    caller TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_day ON usage(day, caller);
CREATE INDEX IF NOT EXISTS usage_month ON usage(month);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
-- The audit table only grows: these keep the status page's per-actor filter and
-- "last run" lookup from scanning it all.
CREATE INDEX IF NOT EXISTS audit_actor ON audit(actor, id);
CREATE INDEX IF NOT EXISTS audit_kind_actor ON audit(kind, actor, ts);

CREATE TABLE IF NOT EXISTS chat (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_ts ON chat(ts);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated REAL NOT NULL
);
"""


class Database:
    """Thread-safe wrapper around one SQLite connection.

    Calls are synchronous and short (a small local file), so they run directly
    on the event loop; a lock serialises the scheduler, Discord and API callers.

    Security: every method takes SQL text written in this codebase plus a
    separate parameter tuple. Never format untrusted text into ``sql``.

    Args:
        path: Database file, or ``":memory:"`` for tests.

    Raises:
        sqlite3.Error: If the file can't be opened or the schema can't be applied.
    """

    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)

    def execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        """Run one parameterized write statement."""
        with self._lock:
            self._conn.execute(sql, tuple(params))

    def execute_count(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run one parameterized write and return how many rows it changed (for atomic claims)."""
        with self._lock:
            return self._conn.execute(sql, tuple(params)).rowcount

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        """Run one parameterized read and return all rows."""
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def get(self, key: str) -> str | None:
        """Read a key/value entry."""
        rows = self.query("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def put(self, key: str, value: str) -> None:
        """Write a key/value entry."""
        self.execute(
            "INSERT INTO kv(key, value, updated) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
            (key, value, time.time()),
        )

    def delete(self, key: str) -> None:
        """Remove a key/value entry if present."""
        self.execute("DELETE FROM kv WHERE key = ?", (key,))
