"""Alfred's scheduler: delivers due reminders and runs agents' manifest ``schedule`` entries.

**Never produces audio** (spec section 3). It only sends Discord text through
the ``deliver`` callback; there is deliberately no voice/TTS import here, and a
test asserts that stays true.

Reminders are read from SQLite on every tick, so anything that came due while
Alfred was stopped is delivered (late) after a restart.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .audit import AuditLog
from .cron import CronError, matches
from .reminders import Reminder, ReminderStore

log = logging.getLogger("alfred.scheduler")

TICK_S = 15

Deliver = Callable[[Reminder], Awaitable[bool]]
# Returns [(agent, schedule_entry), ...] for unpaused agents.
JobSource = Callable[[], list[tuple[str, dict[str, Any]]]]
RunJob = Callable[[str, str, dict[str, Any]], Awaitable[None]]


class Scheduler:
    """Periodic jobs, run in the orchestrator's event loop.

    Args:
        reminders: Reminder store.
        deliver: Sends one reminder to the owner as text; returns True on success.
        audit: Audit log.
        jobs: Source of agents' cron schedule entries (optional).
        run_job: Runs one scheduled agent task (optional).
        tz: Owner's timezone; cron times are local.
        clock: Injectable "now" (tests).
    """

    def __init__(self, reminders: ReminderStore, deliver: Deliver, audit: AuditLog,
                 jobs: JobSource | None = None, run_job: RunJob | None = None, tz: str = "UTC",
                 clock: Callable[[], dt.datetime] | None = None) -> None:
        self._reminders = reminders
        self._deliver = deliver
        self._audit = audit
        self._jobs = jobs
        self._run_job = run_job
        self._tz = ZoneInfo(tz)
        self._clock = clock or (lambda: dt.datetime.now(self._tz))
        self._ran: set[str] = set()
        # Running background jobs by (agent, task_type): a job still running when
        # its next slot comes round is skipped, not stacked (no duplicate IMAP
        # checks, and no duplicate model calls to pay for).
        self._running: dict[tuple[str, str], asyncio.Task] = {}

    def due_jobs(self) -> list[tuple[str, str, dict[str, Any]]]:
        """Schedule entries matching the current local minute that haven't run this minute."""
        if self._jobs is None:
            return []
        now = self._clock().astimezone(self._tz)
        minute = now.strftime("%Y%m%d%H%M")
        self._ran = {k for k in self._ran if k.endswith(minute)}  # forget earlier minutes
        out = []
        for agent, entry in self._jobs():
            try:
                hit = matches(entry["cron"], now)
            except (CronError, KeyError):
                log.error("bad cron entry", extra={"agent": agent})
                continue
            key = f"{agent}:{entry.get('task_type')}:{entry['cron']}:{minute}"
            if hit and key not in self._ran:
                self._ran.add(key)
                out.append((agent, entry["task_type"], dict(entry.get("payload") or {})))
        return out

    def start_jobs(self) -> int:
        """Launch due jobs in the background (a slow IMAP check must not delay reminders).

        Returns:
            How many jobs were started (due jobs whose previous run is still
            going are skipped and logged).
        """
        if self._run_job is None:
            return 0
        started = 0
        for agent, task_type, payload in self.due_jobs():
            key = (agent, task_type)
            if key in self._running:
                log.warning("scheduled job still running; skipping this slot",
                            extra={"agent": agent, "type": task_type})
                continue
            t = asyncio.create_task(self._run_job(agent, task_type, payload))
            self._running[key] = t
            t.add_done_callback(lambda done, k=key: self._job_done(k, done))
            started += 1
        return started

    def _job_done(self, key: tuple[str, str], task: asyncio.Task) -> None:
        """Forget a finished job and log (never re-raise) any exception it ended with."""
        if self._running.get(key) is task:
            del self._running[key]
        if not task.cancelled() and task.exception() is not None:
            log.error("scheduled job failed", extra={"agent": key[0], "type": key[1],
                                                      "error": type(task.exception()).__name__})

    async def tick(self) -> int:
        """Deliver every due reminder once. Returns how many were delivered."""
        sent = 0
        for rem in self._reminders.due():
            try:
                ok = await self._deliver(rem)
            except Exception:  # noqa: BLE001 - keep the loop alive; retry next tick
                log.exception("reminder delivery failed", extra={"reminder": rem.id})
                ok = False
            if not ok:
                continue  # stays pending; retried next tick
            nxt = self._reminders.mark_delivered(rem)
            self._audit.record("reminder_delivered", "alfred", id=rem.id, next_id=nxt.id if nxt else None)
            sent += 1
        return sent

    async def run(self) -> None:
        """Tick forever."""
        while True:
            try:
                await self.tick()
                self.start_jobs()
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(TICK_S)
