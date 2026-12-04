"""Machine health from the caretaker: the latest check, alert de-duplication, briefing warnings.

Critical findings become a silent Discord text at once (never audio), but the
same finding (by its ``key``) is not repeated within :data:`REPEAT_S` (6 hours,
spec section 10.6). A finding that clears and comes back later alerts again.
Warnings are shown in the briefing and on the status page instead.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from .db import Database

REPEAT_S = 6 * 3600
LATEST_KEY = "health:latest"


class HealthStore:
    """Keeps the newest caretaker result and decides which findings to alert on.

    Args:
        db: Alfred's database (key-value table).
        clock: Injectable time source (tests).
    """

    def __init__(self, db: Database, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._clock = clock

    def save(self, result: dict[str, Any]) -> list[dict[str, str]]:
        """Store a check result; return the critical findings that should alert now."""
        now = self._clock()
        self._db.put(LATEST_KEY, json.dumps({"ts": now, "result": result}))
        findings = [f for f in result.get("findings", []) if isinstance(f, dict)]
        active = {f.get("key") for f in findings}
        # Forget alerts for findings that have cleared, so a recurrence alerts again.
        for row in self._db.query("SELECT key FROM kv WHERE key LIKE 'health:alerted:%'"):
            if row["key"].removeprefix("health:alerted:") not in active:
                self._db.execute("DELETE FROM kv WHERE key = ?", (row["key"],))
        due = []
        for f in findings:
            if f.get("level") != "critical":
                continue
            key = f"health:alerted:{f.get('key')}"
            last = self._db.get(key)
            if last is None or now - float(last) >= REPEAT_S:
                self._db.put(key, str(now))
                due.append(f)
        return due

    def latest(self) -> dict[str, Any] | None:
        """``{"ts": epoch, "result": {...}}`` of the newest check, or None."""
        raw = self._db.get(LATEST_KEY)
        return json.loads(raw) if raw else None

    def warnings(self, max_age_s: float = 3600) -> list[str]:
        """Finding texts for the briefing (from a recent check only)."""
        latest = self.latest()
        if not latest or self._clock() - latest["ts"] > max_age_s:
            return []
        return [str(f.get("text", "")) for f in latest["result"].get("findings", [])][:10]
