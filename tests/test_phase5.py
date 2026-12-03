"""Phase 5: cron, scheduled agent jobs, inbox store and alerts, agent state round-trip."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from alfred_agent.protocol import TaskResponse, TaskStatus
from app.agent_registry import AgentInfo
from app.audit import AuditLog
from app.cron import CronError, matches
from app.db import Database
from app.inbox import InboxStore, alert_text
from app.reminders import ReminderStore
from app.router import Alfred
from app.scheduler import Scheduler

NY = ZoneInfo("America/New_York")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "a.db")


# -------------------------------------------------------------------- cron
@pytest.mark.parametrize("when,ok", [
    (dt.datetime(2026, 12, 3, 7, 0), True), (dt.datetime(2026, 12, 3, 22, 30), True),
    (dt.datetime(2026, 12, 3, 6, 30), False), (dt.datetime(2026, 12, 3, 23, 0), False),
    (dt.datetime(2026, 12, 3, 9, 15), False),
])
def test_email_schedule(when, ok) -> None:
    assert matches("*/30 7-22 * * *", when) is ok


def test_cron_fields() -> None:
    sunday = dt.datetime(2026, 12, 6, 17, 0)
    assert matches("0 17 * * 0", sunday) and matches("0 17 * * 7", sunday) and not matches("0 17 * * 1-5", sunday)
    assert matches("0 9 1 * *", dt.datetime(2027, 1, 1, 9, 0))
    for bad in ["* * * *", "61 * * * *", "*/0 * * * *", "a * * * *"]:
        with pytest.raises(CronError):
            matches(bad, sunday)


def test_scheduler_runs_each_job_once_per_minute(db) -> None:
    now = SimpleNamespace(t=dt.datetime(2026, 12, 3, 7, 0, 5, tzinfo=NY))
    sched = Scheduler(ReminderStore(db), None, AuditLog(db),  # type: ignore[arg-type]
                      jobs=lambda: [("email", {"cron": "*/30 7-22 * * *", "task_type": "check"}),
                                    ("bad", {"cron": "nonsense", "task_type": "x"})],
                      tz="America/New_York", clock=lambda: now.t)
    assert sched.due_jobs() == [("email", "check", {})]
    now.t = now.t.replace(second=40)
    assert sched.due_jobs() == [], "same minute: not again"
    now.t = now.t.replace(minute=1)
    assert sched.due_jobs() == []
    now.t = now.t.replace(minute=30)
    assert sched.due_jobs() == [("email", "check", {})]


# ------------------------------------------------------------------- inbox
def _result(*emails, validity=7) -> dict:
    return {"kind": "check", "account": "me@example.com", "checked": len(emails), "ignored": 0,
            "state": {"uidvalidity": validity, "last_uid": max([e["uid"] for e in emails] or [0])},
            "emails": list(emails)}


def _email(uid, category="fyi", package=None, bill=None):
    return {"uid": uid, "from": "X <x@example.com>", "subject": f"s{uid}", "date": "d", "category": category,
            "summary": f"summary {uid}", "package": package, "bill": bill}


PKG = {"carrier": "UPS", "item": "kettle", "status": "out_for_delivery", "expected_date": "today"}
BILL = {"payee": "Electric Co", "amount": 82.5, "currency": "USD", "due_date": "Dec 15"}


def test_inbox_dedupes_and_digests(db) -> None:
    inbox = InboxStore(db)
    new = inbox.save(_result(_email(1, "urgent"), _email(2, package=PKG), _email(3, bill=BILL)))
    assert len(new) == 3 and inbox.save(_result(_email(1, "urgent"))) == []
    d = inbox.digest()
    assert len(d["urgent"]) == 1 and d["packages"][0]["carrier"] == "UPS" and d["bills"][0]["amount"] == 82.5


def test_alert_policy() -> None:
    assert "Urgent" in alert_text(_email(1, "urgent"))
    assert "Out for delivery" in alert_text(_email(2, package=PKG))
    assert alert_text(_email(3, "needs_reply")) is None
    assert alert_text(_email(4, package={**PKG, "status": "shipped"})) is None


# -------------------------------------------------- router + agent state
class EmailRegistry:
    def __init__(self, results: list[dict]) -> None:
        self.agents = {"email": AgentInfo(name="email", description="email agent for tests", task_types=["check"],
                                          url="x", model_tier="small", output_schema={}, egress=[],
                                          proposed_actions=[], schedule=[], healthy=True, owner_context=["timezone"])}
        self.results = results
        self.payloads: list[dict] = []

    async def dispatch(self, name, task_type, payload=None, context=None):
        self.payloads.append(payload)
        return TaskResponse(task_id="t", status=TaskStatus.OK, result=self.results.pop(0))


def test_scheduled_check_alerts_once_and_keeps_state(db) -> None:
    alerts: list[str] = []

    async def notify(text: str) -> None:
        alerts.append(text)

    reg = EmailRegistry([_result(_email(10, "urgent"), _email(11, package=PKG), _email(12, "needs_reply")),
                         _result(_email(10, "urgent"), _email(13))])
    alfred = Alfred(SimpleNamespace(), reg, db, AuditLog(db), {"timezone": "America/New_York"}, "p",
                    inbox=InboxStore(db), notify=notify)
    run(alfred.run_scheduled("email", "check"))
    assert len(alerts) == 2 and "Urgent" in alerts[0] and "Out for delivery" in alerts[1]
    assert reg.payloads[0] == {}, "first run has no state"
    run(alfred.run_scheduled("email", "check"))
    assert reg.payloads[1] == {"state": {"uidvalidity": 7, "last_uid": 12}}, "Alfred passes the state back"
    assert len(alerts) == 2, "already-seen urgent mail is not re-alerted"
    assert json.loads(db.get("state:email:check")) == {"uidvalidity": 7, "last_uid": 13}
