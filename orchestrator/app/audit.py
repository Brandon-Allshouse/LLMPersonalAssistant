"""Audit log: every task, model call, alert and owner command, in one table.

Entries are short structured summaries, never message bodies, email contents or
secrets. ``detail`` is passed through :func:`alfred_agent.logs.redact` as a
backstop. The status page (Phase 8) reads this table.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from alfred_agent.logs import redact

from .db import Database

log = logging.getLogger("alfred.audit")


class AuditLog:
    """Append-only audit trail stored in the database and mirrored to the log."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def record(self, kind: str, actor: str, **detail: Any) -> None:
        """Record one event.

        Args:
            kind: Event type, e.g. ``model_call``, ``task``, ``alert``, ``command``.
            actor: Who caused it: an agent name, ``alfred`` or ``owner``.
            **detail: Small JSON-serialisable facts (no content, no secrets).
        """
        text = redact(json.dumps(detail, default=str, sort_keys=True))[:2000]
        self._db.execute("INSERT INTO audit(ts, kind, actor, detail) VALUES (?, ?, ?, ?)",
                         (time.time(), kind, actor, text))
        log.info("audit", extra={"kind": kind, "actor": actor, "detail": text})

    def last_task_times(self) -> dict[str, float]:
        """Each actor's most recent task (manual or scheduled), for the status page's "last run"."""
        rows = self._db.query("SELECT actor, MAX(ts) AS ts FROM audit"
                              " WHERE kind IN ('task', 'scheduled_task', 'task_failed') GROUP BY actor")
        return {r["actor"]: r["ts"] for r in rows}

    def actors(self) -> list[str]:
        """Every actor that appears in the log (for the status page filter)."""
        return [r["actor"] for r in self._db.query("SELECT DISTINCT actor FROM audit ORDER BY actor")]

    def recent(self, limit: int = 50, actor: str | None = None) -> list[dict[str, Any]]:
        """Most recent entries first, optionally for one actor."""
        if actor:
            rows = self._db.query("SELECT * FROM audit WHERE actor = ? ORDER BY id DESC LIMIT ?", (actor, limit))
        else:
            rows = self._db.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]
