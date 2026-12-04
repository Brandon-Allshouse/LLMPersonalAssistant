"""Phase 6: briefing gathering, trigger fast path, scheduled text briefing (off by default)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from alfred_agent.protocol import TaskResponse, TaskStatus
from app.agent_registry import AgentInfo
from app.audit import AuditLog
from app.briefing import Briefing
from app.costs import UsageTracker
from app.db import Database
from app.inbox import InboxStore
from app.main import briefing_job
from app.reminders import ReminderStore
from app.router import BRIEFING_TRIGGER, Alfred
from app.shopping import ShoppingList

TZ = "America/New_York"


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("text,ok", [
    ("Good morning, Alfred", True), ("good morning", True), ("Morning!", True), ("Brief me", True),
    ("briefing please", True), ("My briefing", True), ("Good morning Alfred.", True),
    ("Good morning, remind me to call Mom at 5", False), ("what's in the briefing about rain?", False),
])
def test_briefing_trigger(text, ok) -> None:
    assert bool(BRIEFING_TRIGGER.match(text)) is ok


def test_scheduled_briefing_off_by_default() -> None:
    assert briefing_job({}) == [] and briefing_job({"briefing": {"scheduled_text_enabled": False}}) == []
    assert briefing_job({"briefing": {"scheduled_text_enabled": True, "scheduled_time": "07:30"}}) == [
        ("alfred", {"cron": "30 7 * * *", "task_type": "briefing"})]
    assert briefing_job({"briefing": {"scheduled_text_enabled": True, "scheduled_time": "25:99"}}) == []


def _info(name, task_types, ctx):
    return AgentInfo(name=name, description=f"{name} for tests", task_types=task_types, url="x",
                     model_tier="small", output_schema={}, egress=[], proposed_actions=[], schedule=[],
                     healthy=True, owner_context=ctx)


class Registry:
    def __init__(self) -> None:
        self.agents = {"weather": _info("weather", ["forecast", "will_it_rain"], ["location", "units", "timezone"]),
                       "briefing": _info("briefing", ["brief"], ["address_as", "timezone", "rss_feeds"])}
        self.calls: list = []

    async def dispatch(self, name, task_type, payload=None, context=None):
        self.calls.append((name, task_type, context))
        if name == "weather":
            return TaskResponse(task_id="t", status=TaskStatus.OK,
                                result={"summary": f"{task_type} summary"})
        return TaskResponse(task_id="t", status=TaskStatus.OK,
                            result={"speakable": "Good morning, Master Brandon.", "text": "FULL BRIEFING TEXT",
                                    "plan": [], "headlines": [], "events": []})


@pytest.fixture()
def setup(tmp_path: Path):
    db = Database(tmp_path / "a.db")
    audit = AuditLog(db)

    async def notify(_):
        pass

    tracker = UsageTracker(db, {}, {}, TZ, notify)
    reminders, inbox, shopping = ReminderStore(db), InboxStore(db), ShoppingList(db)
    reg = Registry()
    gw = SimpleNamespace(calls=[])
    owner = {"owner_name": "Brandon", "address_as": "Master Brandon", "timezone": TZ,
             "rss_feeds": ["https://feeds.npr.org/1001/rss.xml"], "location": {"name": "New Castle, PA"}}
    alfred = Alfred(gw, reg, db, audit, owner, "p", reminders=reminders, inbox=inbox, shopping=shopping)
    alfred.briefing = Briefing(alfred, reg, tracker, audit)
    return SimpleNamespace(alfred=alfred, reg=reg, reminders=reminders, inbox=inbox, shopping=shopping, db=db)


def test_gather_and_pass_upstream(setup) -> None:
    now = dt.datetime.now(ZoneInfo(TZ))
    later_today = now.replace(hour=23, minute=59, second=0, microsecond=0)
    if later_today > now:
        setup.reminders.add("Call Mom", later_today.isoformat(), TZ)
    setup.reminders.add("Next week", (now + dt.timedelta(days=7)).isoformat(), TZ)
    setup.inbox.save({"account": "a", "state": {"uidvalidity": 1}, "emails": [
        {"uid": 1, "from": "Bank", "subject": "s", "date": "d", "category": "urgent", "summary": "Card locked.",
         "package": None, "bill": None}]})
    setup.shopping.add("eggs", 2)
    reply = run(setup.alfred.respond("Good morning, Alfred"))
    assert reply.cards[0].kind == "briefing" and reply.cards[0].text == "FULL BRIEFING TEXT"
    assert reply.speakable == "Good morning, Master Brandon."
    name, task, ctx = setup.reg.calls[-1]
    assert (name, task) == ("briefing", "brief")
    up = ctx.upstream
    assert up["weather"] == {"today": "forecast summary", "rain": "will_it_rain summary"}
    assert [r["text"] for r in up["reminders"]] == (["Call Mom"] if later_today > now else [])
    assert up["email"]["urgent"][0]["summary"] == "Card locked." and up["shopping_items"] == 1
    assert up["health"] == [] and "cost_yesterday" in up
    assert set(ctx.owner) == {"address_as", "timezone", "rss_feeds"}, "least privilege: no location for briefing"
    assert setup.alfred._gateway.calls == [], "fast path: no router model call"


def test_briefing_survives_missing_weather(setup) -> None:
    setup.reg.agents["weather"].paused = True
    reply = run(setup.alfred.briefing_reply())
    assert reply.cards and setup.reg.calls[-1][2].upstream["weather"] is None
