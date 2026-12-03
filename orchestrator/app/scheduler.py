"""Alfred's scheduler: delivers due reminders (later: email checks, caretaker checks).

**Never produces audio** (spec section 3). It only sends Discord text through
the ``deliver`` callback; there is deliberately no voice/TTS import here, and a
test asserts that stays true.

Reminders are read from SQLite on every tick, so anything that came due while
Alfred was stopped is delivered (late) after a restart.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from .audit import AuditLog
from .reminders import Reminder, ReminderStore

log = logging.getLogger("alfred.scheduler")

TICK_S = 15

Deliver = Callable[[Reminder], Awaitable[bool]]


class Scheduler:
    """Periodic jobs, run in the orchestrator's event loop.

    Args:
        reminders: Reminder store.
        deliver: Sends one reminder to the owner as text; returns True on success.
        audit: Audit log.
    """

    def __init__(self, reminders: ReminderStore, deliver: Deliver, audit: AuditLog) -> None:
        self._reminders = reminders
        self._deliver = deliver
        self._audit = audit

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
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(TICK_S)
