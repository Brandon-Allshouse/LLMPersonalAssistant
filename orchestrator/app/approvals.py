"""Pending approvals: an agent's proposed action waits here for the owner's ✅ or ❌.

Approvals expire after 24 hours (spec section 8). Decisions are recorded in
the audit log. An approval can only be decided once: it is claimed with a
single conditional UPDATE before anything runs, so two quick taps on the same
button can't run the action twice.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from .actions import ActionError, Actions
from .audit import AuditLog
from .db import Database

TTL_S = 24 * 3600
log = logging.getLogger("alfred.approvals")


@dataclass
class Approval:
    """One proposed action awaiting a decision."""

    id: int
    action: str
    params: dict[str, Any]
    reason: str
    requested_by: str
    created: float
    status: str  # pending | running | approved | denied | expired | failed


class Approvals:
    """Create, list and decide approvals.

    Args:
        db: Alfred's database (table created if missing).
        actions: The action allowlist.
        audit: Audit log.
        clock: Injectable time source (tests).
    """

    def __init__(self, db: Database, actions: Actions, audit: AuditLog, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._actions = actions
        self._audit = audit
        self._clock = clock
        db.execute("CREATE TABLE IF NOT EXISTS approvals (id INTEGER PRIMARY KEY, action TEXT NOT NULL,"
                   " params TEXT NOT NULL, reason TEXT NOT NULL, requested_by TEXT NOT NULL, created REAL NOT NULL,"
                   " status TEXT NOT NULL DEFAULT 'pending', decided REAL)")

    @staticmethod
    def _row(r: Any) -> Approval:
        """Build an :class:`Approval` from a database row (params are stored as JSON)."""
        return Approval(id=r["id"], action=r["action"], params=json.loads(r["params"]), reason=r["reason"],
                        requested_by=r["requested_by"], created=r["created"], status=r["status"])

    def create(self, action: str, params: dict[str, Any], reason: str, requested_by: str) -> Approval:
        """Record a proposal after validating it against the allowlist.

        Raises:
            ActionError: Unknown action or bad params (nothing is stored).
        """
        self._actions.validate(action, params)
        self._db.execute("INSERT INTO approvals(action, params, reason, requested_by, created) VALUES (?, ?, ?, ?, ?)",
                         (action, json.dumps(params), reason[:500], requested_by, self._clock()))
        aid = self._db.query("SELECT last_insert_rowid() AS id")[0]["id"]
        self._audit.record("approval_requested", requested_by, id=aid, action=action)
        return self.get(aid)  # type: ignore[return-value]

    def get(self, aid: int) -> Approval | None:
        """One approval by id, marking it expired if past its TTL."""
        rows = self._db.query("SELECT * FROM approvals WHERE id = ?", (aid,))
        if not rows:
            return None
        a = self._row(rows[0])
        if a.status == "pending" and self._clock() - a.created > TTL_S:
            self._db.execute("UPDATE approvals SET status = 'expired' WHERE id = ?", (aid,))
            a.status = "expired"
        return a

    def find_pending(self, action: str, params: dict[str, Any]) -> Approval | None:
        """An identical proposal still awaiting a decision (so it isn't asked twice)."""
        return next((a for a in self.pending() if a.action == action and a.params == params), None)

    def pending(self) -> list[Approval]:
        """Pending, unexpired approvals (for the status page and de-duplication).

        Two statements regardless of how many are pending: expire the stale
        ones in bulk, then read the rest.
        """
        self._db.execute("UPDATE approvals SET status = 'expired' WHERE status = 'pending' AND created < ?",
                         (self._clock() - TTL_S,))
        rows = self._db.query("SELECT * FROM approvals WHERE status = 'pending' ORDER BY id")
        return [self._row(r) for r in rows]

    def describe(self, a: Approval) -> str:
        """Human description of the proposed action."""
        return self._actions.describe(a.action, a.params)

    async def decide(self, aid: int, approve: bool) -> str:
        """Approve (and run) or deny.

        Security: the caller must already have checked that the owner pressed
        the button. Params are re-validated against the allowlist when run.

        Returns:
            A short message for the owner; never exception details.
        """
        a = self.get(aid)
        if a is None:
            return "That request no longer exists."
        if a.status != "pending":
            return f"That request was already {'being handled' if a.status == 'running' else a.status}."
        claim = "denied" if not approve else "running"
        if not self._db.execute_count("UPDATE approvals SET status = ?, decided = ? WHERE id = ? AND status = 'pending'",
                                      (claim, self._clock(), aid)):
            return "That request is already being handled."
        if not approve:
            self._audit.record("approval_denied", "owner", id=aid, action=a.action)
            return "Declined. Nothing was changed."
        try:
            result = await self._actions.run(a.action, a.params)
            status = "approved"
        except ActionError as exc:
            result, status = f"It couldn't be done: {exc}", "failed"
        except Exception:  # noqa: BLE001 - never leave an approval stuck in "running"; details go to the log
            log.exception("approved action crashed", extra={"approval": aid, "action": a.action})
            result, status = "It couldn't be done: something went wrong (noted in the log).", "failed"
        self._db.execute("UPDATE approvals SET status = ?, decided = ? WHERE id = ?", (status, self._clock(), aid))
        self._audit.record(f"approval_{status}", "owner", id=aid, action=a.action)
        return result
