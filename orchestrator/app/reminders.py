"""Reminder storage and recurrence (Alfred owns reminders; agents only parse them).

Reminders live in SQLite, so they survive restarts. States:

    pending   -> waiting for its time
    delivered -> sent to Discord; the owner can mark Done or snooze it
    done      -> acknowledged
    cancelled -> removed by the owner

A repeating reminder, once delivered, schedules its next occurrence as a new
``pending`` row; snoozing always applies to the delivered copy.
"""

from __future__ import annotations

import calendar
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database

REPEATS = ("none", "daily", "weekdays", "weekly", "monthly", "yearly")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    due_at REAL NOT NULL,
    tz TEXT NOT NULL,
    repeat TEXT NOT NULL DEFAULT 'none',
    lead_time_min INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created REAL NOT NULL,
    delivered_at REAL,
    snoozes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(status, due_at);
"""


@dataclass
class Reminder:
    """One reminder row."""

    id: int
    text: str
    due_at: float
    tz: str
    repeat: str
    lead_time_min: int
    status: str

    def local_due(self) -> dt.datetime:
        """Due time in the reminder's timezone."""
        return dt.datetime.fromtimestamp(self.due_at, ZoneInfo(self.tz))

    def fire_at(self) -> float:
        """When to deliver: due time minus lead time."""
        return self.due_at - self.lead_time_min * 60


def next_occurrence(local: dt.datetime, repeat: str) -> dt.datetime | None:
    """The next due time after ``local`` for ``repeat`` (``None`` if one-off).

    Monthly/yearly keep the same day number, clamped to the month's length
    (a reminder on the 31st fires on the 30th in a 30-day month).
    """
    if repeat == "daily":
        return local + dt.timedelta(days=1)
    if repeat == "weekly":
        return local + dt.timedelta(weeks=1)
    if repeat == "weekdays":
        nxt = local + dt.timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += dt.timedelta(days=1)
        return nxt
    if repeat == "monthly":
        y, m = (local.year + (local.month // 12), local.month % 12 + 1)
        return local.replace(year=y, month=m, day=min(local.day, calendar.monthrange(y, m)[1]))
    if repeat == "yearly":
        y = local.year + 1
        return local.replace(year=y, day=min(local.day, calendar.monthrange(y, local.month)[1]))
    return None


class ReminderStore:
    """CRUD and scheduling queries for reminders.

    Args:
        db: Alfred's database (the table is created if missing).
        clock: Injectable time source (tests).
    """

    def __init__(self, db: Database, clock: Any = time.time) -> None:
        self._db = db
        self._clock = clock
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.execute(stmt)

    @staticmethod
    def _row(r: Any) -> Reminder:
        return Reminder(id=r["id"], text=r["text"], due_at=r["due_at"], tz=r["tz"], repeat=r["repeat"],
                        lead_time_min=r["lead_time_min"], status=r["status"])

    def add(self, text: str, due_at_iso: str, tz: str, repeat: str = "none", lead_time_min: int = 0) -> Reminder:
        """Store a new pending reminder.

        Raises:
            ValueError: Bad repeat value, missing offset in ``due_at_iso``, or empty text.
        """
        if repeat not in REPEATS:
            raise ValueError(f"bad repeat {repeat!r}")
        due = dt.datetime.fromisoformat(due_at_iso)
        if due.tzinfo is None:
            raise ValueError("due_at must include a UTC offset")
        text = text.strip()[:300]
        if not text:
            raise ValueError("empty reminder text")
        ZoneInfo(tz)  # validates the name
        # Idempotent: the same pending reminder (text, time, repeat) is never stored twice.
        dup = self._db.query("SELECT id FROM reminders WHERE status = 'pending' AND lower(text) = lower(?)"
                             " AND due_at = ? AND repeat = ?", (text, due.timestamp(), repeat))
        if dup:
            return self.get(dup[0]["id"])  # type: ignore[return-value]
        self._db.execute(
            "INSERT INTO reminders(text, due_at, tz, repeat, lead_time_min, status, created)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (text, due.timestamp(), tz, repeat, max(0, int(lead_time_min)), self._clock()))
        rid = self._db.query("SELECT last_insert_rowid() AS id")[0]["id"]
        return self.get(rid)  # type: ignore[return-value]

    def get(self, rid: int) -> Reminder | None:
        """One reminder by id."""
        rows = self._db.query("SELECT * FROM reminders WHERE id = ?", (rid,))
        return self._row(rows[0]) if rows else None

    def upcoming(self, limit: int = 20) -> list[Reminder]:
        """Pending reminders, soonest first."""
        rows = self._db.query("SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_at LIMIT ?", (limit,))
        return [self._row(r) for r in rows]

    def recent(self, limit: int = 50) -> list[Reminder]:
        """All reminders, newest first (any status), for the API and status page."""
        rows = self._db.query("SELECT * FROM reminders ORDER BY id DESC LIMIT ?", (limit,))
        return [self._row(r) for r in rows]

    def due(self) -> list[Reminder]:
        """Pending reminders whose fire time has arrived (including ones missed while down)."""
        rows = self._db.query("SELECT * FROM reminders WHERE status = 'pending' AND due_at - lead_time_min * 60 <= ?"
                              " ORDER BY due_at", (self._clock(),))
        return [self._row(r) for r in rows]

    def mark_delivered(self, rem: Reminder) -> Reminder | None:
        """Mark delivered; for repeating reminders, schedule and return the next occurrence."""
        self._db.execute("UPDATE reminders SET status = 'delivered', delivered_at = ? WHERE id = ?",
                         (self._clock(), rem.id))
        nxt = next_occurrence(rem.local_due(), rem.repeat)
        if nxt is None:
            return None
        # Skip occurrences already in the past (e.g. Alfred was off for days).
        while nxt.timestamp() <= self._clock():
            nxt = next_occurrence(nxt, rem.repeat)  # type: ignore[assignment]
        return self.add(rem.text, nxt.isoformat(), rem.tz, rem.repeat, rem.lead_time_min)

    def done(self, rid: int) -> bool:
        """Acknowledge a delivered reminder."""
        r = self.get(rid)
        if r is None or r.status in {"done", "cancelled"}:
            return False
        self._db.execute("UPDATE reminders SET status = 'done' WHERE id = ?", (rid,))
        return True

    def snooze(self, rid: int, seconds: int) -> Reminder | None:
        """Re-schedule a delivered reminder ``seconds`` from now (as a one-off)."""
        r = self.get(rid)
        if r is None or r.status in {"cancelled"}:
            return None
        self._db.execute("UPDATE reminders SET status = 'done' WHERE id = ?", (rid,))
        due = dt.datetime.fromtimestamp(self._clock() + seconds, ZoneInfo(r.tz))
        new = self.add(r.text, due.isoformat(), r.tz, "none", 0)
        # Carry the snooze count forward so repeated snoozing is visible later.
        self._db.execute("UPDATE reminders SET snoozes = (SELECT snoozes FROM reminders WHERE id = ?) + 1"
                         " WHERE id = ?", (rid, new.id))
        return new

    def snooze_tomorrow(self, rid: int, hour: int = 9) -> Reminder | None:
        """Snooze to tomorrow at ``hour``:00 local time."""
        r = self.get(rid)
        if r is None:
            return None
        now_local = dt.datetime.fromtimestamp(self._clock(), ZoneInfo(r.tz))
        target = (now_local + dt.timedelta(days=1)).replace(hour=hour, minute=0, second=0, microsecond=0)
        return self.snooze(rid, int(target.timestamp() - self._clock()))

    def cancel(self, rid: int) -> bool:
        """Cancel a pending reminder (stops a repeating series)."""
        r = self.get(rid)
        if r is None or r.status != "pending":
            return False
        self._db.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ?", (rid,))
        return True


def describe(rem: Reminder) -> str:
    """'#3 Call Mom: Sun 07 Dec 17:00 (weekly)' for lists."""
    when = rem.local_due().strftime("%a %d %b %H:%M")
    rep = "" if rem.repeat == "none" else f" ({rem.repeat})"
    return f"#{rem.id} {rem.text}: {when}{rep}"
