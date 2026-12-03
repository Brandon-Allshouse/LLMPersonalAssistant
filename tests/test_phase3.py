"""Phase 3: reminder storage, recurrence, scheduler delivery, router integration, Discord buttons."""

from __future__ import annotations

import ast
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
from app.db import Database
from app.discord_bot import format_weather, parse_reminder_button
from app.reminders import ReminderStore, describe, next_occurrence
from app.router import Alfred
from app.scheduler import Scheduler

TZ = "America/New_York"
NY = ZoneInfo(TZ)
ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, start: dt.datetime) -> None:
        self.t = start.timestamp()

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def clock() -> Clock:
    return Clock(dt.datetime(2026, 12, 3, 15, 20, tzinfo=NY))


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "alfred.db")


# ------------------------------------------------------------- recurrence
@pytest.mark.parametrize("start,repeat,expected", [
    (dt.datetime(2026, 12, 4, 9, 0), "daily", dt.datetime(2026, 12, 5, 9, 0)),
    (dt.datetime(2026, 12, 4, 9, 0), "weekdays", dt.datetime(2026, 12, 7, 9, 0)),  # Fri -> Mon
    (dt.datetime(2026, 12, 6, 17, 0), "weekly", dt.datetime(2026, 12, 13, 17, 0)),
    (dt.datetime(2026, 1, 31, 9, 0), "monthly", dt.datetime(2026, 2, 28, 9, 0)),  # clamped
    (dt.datetime(2026, 12, 1, 9, 0), "monthly", dt.datetime(2027, 1, 1, 9, 0)),
    (dt.datetime(2028, 2, 29, 9, 0), "yearly", dt.datetime(2029, 2, 28, 9, 0)),
])
def test_next_occurrence(start, repeat, expected) -> None:
    assert next_occurrence(start.replace(tzinfo=NY), repeat) == expected.replace(tzinfo=NY)


def test_next_occurrence_one_off() -> None:
    assert next_occurrence(dt.datetime(2026, 1, 1, tzinfo=NY), "none") is None


# ------------------------------------------------------------------ store
def test_add_validates(db, clock) -> None:
    store = ReminderStore(db, clock)
    with pytest.raises(ValueError):
        store.add("x", "2026-12-03T15:22", TZ)  # no offset
    with pytest.raises(ValueError):
        store.add("x", "2026-12-03T15:22-05:00", TZ, repeat="hourly")
    with pytest.raises(ValueError):
        store.add("   ", "2026-12-03T15:22-05:00", TZ)


def test_due_respects_lead_time(db, clock) -> None:
    store = ReminderStore(db, clock)
    store.add("Meeting", "2026-12-03T16:00-05:00", TZ, lead_time_min=30)
    clock.advance(5 * 60)  # 15:25, fires at 15:30
    assert store.due() == []
    clock.advance(6 * 60)  # 15:31
    assert [r.text for r in store.due()] == ["Meeting"]


# -------------------------------------------------------------- scheduler
class Outbox:
    def __init__(self, ok: bool = True) -> None:
        self.sent: list = []
        self.ok = ok

    async def __call__(self, rem) -> bool:
        if self.ok:
            self.sent.append(rem)
        return self.ok


def test_stretch_in_two_minutes_delivered_once(db, clock) -> None:
    store = ReminderStore(db, clock)
    store.add("Stretch", "2026-12-03T15:22-05:00", TZ)
    out = Outbox()
    sched = Scheduler(store, out, AuditLog(db))
    assert run(sched.tick()) == 0
    clock.advance(120)
    assert run(sched.tick()) == 1 and out.sent[0].text == "Stretch"
    assert run(sched.tick()) == 0, "never delivered twice"


def test_reminder_survives_restart(tmp_path: Path, clock) -> None:
    ReminderStore(Database(tmp_path / "a.db"), clock).add("Stretch", "2026-12-03T15:22-05:00", TZ)
    clock.advance(600)  # Alfred was down past the due time
    db2 = Database(tmp_path / "a.db")  # "restart": new connection to the same file
    out = Outbox()
    run(Scheduler(ReminderStore(db2, clock), out, AuditLog(db2)).tick())
    assert [r.text for r in out.sent] == ["Stretch"]


def test_failed_delivery_stays_pending(db, clock) -> None:
    store = ReminderStore(db, clock)
    store.add("Stretch", "2026-12-03T15:21-05:00", TZ)
    clock.advance(120)
    run(Scheduler(store, Outbox(ok=False), AuditLog(db)).tick())
    assert len(store.due()) == 1


def test_repeating_reminder_schedules_next(db, clock) -> None:
    store = ReminderStore(db, clock)
    store.add("Pills", "2026-12-03T15:21-05:00", TZ, repeat="daily")
    clock.advance(120)
    run(Scheduler(store, Outbox(), AuditLog(db)).tick())
    up = store.upcoming()
    assert len(up) == 1 and up[0].local_due() == dt.datetime(2026, 12, 4, 15, 21, tzinfo=NY)


def test_repeating_skips_missed_occurrences(db, clock) -> None:
    store = ReminderStore(db, clock)
    store.add("Pills", "2026-12-01T09:00-05:00", TZ, repeat="daily")  # 2 days overdue
    run(Scheduler(store, Outbox(), AuditLog(db)).tick())
    assert store.upcoming()[0].local_due() == dt.datetime(2026, 12, 4, 9, 0, tzinfo=NY)


def test_snooze_and_done(db, clock) -> None:
    store = ReminderStore(db, clock)
    r = store.add("Stretch", "2026-12-03T15:21-05:00", TZ)
    clock.advance(120)
    run(Scheduler(store, Outbox(), AuditLog(db)).tick())
    new = store.snooze(r.id, 600)
    assert new and new.local_due() == dt.datetime(2026, 12, 3, 15, 32, tzinfo=NY)
    tmrw = store.snooze_tomorrow(new.id)
    assert tmrw.local_due() == dt.datetime(2026, 12, 4, 9, 0, tzinfo=NY)
    assert store.done(tmrw.id) and not store.done(tmrw.id)


def test_cancel(db, clock) -> None:
    store = ReminderStore(db, clock)
    r = store.add("Rent", "2027-01-01T09:00-05:00", TZ, repeat="monthly")
    assert "monthly" in describe(r)
    assert store.cancel(r.id) and store.upcoming() == [] and not store.cancel(r.id)


def test_scheduler_never_imports_audio() -> None:
    """Spec section 3: the scheduler path must not be able to speak."""
    tree = ast.parse((ROOT / "orchestrator" / "app" / "scheduler.py").read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    banned = ("tts", "voice", "piper", "sounddevice", "audio")
    assert not any(b in x.lower() for x in names | mods for b in banned)


# ----------------------------------------------------------------- router
class RemindersRegistry:
    def __init__(self) -> None:
        self.agents = {"reminders": AgentInfo(name="reminders", description="Reminder parser for tests",
                                              task_types=["parse"], url="x", model_tier="small", output_schema={},
                                              egress=[], proposed_actions=[], schedule=[], healthy=True)}
        self.contexts: list = []

    async def dispatch(self, name, task_type, payload=None, context=None) -> TaskResponse:
        self.contexts.append(context)
        return TaskResponse(task_id="t", status=TaskStatus.OK,
                            result={"text": "Stretch", "due_at": "2026-12-03T15:22-05:00", "repeat": "none",
                                    "lead_time_min": 0})


class ToolThenText:
    """Fake gateway: first a tool call, then a text reply."""

    def __init__(self, tool_name: str, tool_input: dict) -> None:
        self.calls: list = []
        self.enabled = True
        self._tool = (tool_name, tool_input)

    async def complete(self, caller, **kw):
        self.calls.append(kw)
        if len(self.calls) == 1:
            block = {"type": "tool_use", "id": "tu1", "name": self._tool[0], "input": self._tool[1]}
            return SimpleNamespace(content=[block], stop_reason="tool_use", text="")
        return SimpleNamespace(content=[{"type": "text", "text": "Noted."}], stop_reason="end_turn", text="Noted.")


def _alfred(db, gw, registry, store) -> Alfred:
    return Alfred(gw, registry, db, AuditLog(db), {"address_as": "Master Brandon", "timezone": TZ}, "persona",
                  reminders=store)


def test_router_stores_parsed_reminder(db, clock) -> None:
    store, reg = ReminderStore(db, clock), RemindersRegistry()
    gw = ToolThenText("agent_reminders", {"task_type": "parse", "payload": {"text": "stretch in 2 minutes"}})
    run(_alfred(db, gw, reg, store).handle("Remind me to stretch in 2 minutes"))
    assert [r.text for r in store.upcoming()] == ["Stretch"]
    assert reg.contexts[0].upstream["timezone"] == TZ and "now" in reg.contexts[0].upstream
    tool_result = json.loads(gw.calls[1]["messages"][-1]["content"][0]["content"])
    assert tool_result["alfred"]["stored"] is True


def test_router_builtin_list_and_cancel(db, clock) -> None:
    store = ReminderStore(db, clock)
    r = store.add("Rent", "2027-01-01T09:00-05:00", TZ)
    gw = ToolThenText("cancel_reminder", {"id": r.id})
    alfred = _alfred(db, gw, RemindersRegistry(), store)
    assert {"list_reminders", "cancel_reminder"} <= {t["name"] for t in alfred.tools()}
    run(alfred.handle("cancel the rent reminder"))
    assert store.upcoming() == []


# ---------------------------------------------------------------- discord
@pytest.mark.parametrize("cid,expected", [
    ("rem:12:10m", (12, "10m")), ("rem:3:done", (3, "done")), ("rem:3:tmrw", (3, "tmrw")),
    ("rem:x:done", None), ("rem:3:delete", None), ("other:1:done", None), ("rem:1", None),
])
def test_parse_reminder_button(cid, expected) -> None:
    assert parse_reminder_button(cid) == expected


def test_format_weather() -> None:
    text = format_weather({"location": "Testville", "summary": "Overcast, 48°F."},
                          {"summary": "Today: light rain."}, "Master Brandon")
    assert "Testville" in text and "Overcast" in text and "light rain" in text


def test_router_uses_manifest_payload_schema(db, clock) -> None:
    reg = RemindersRegistry()
    schema = {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}
    reg.agents["reminders"].payload_schema = schema
    alfred = _alfred(db, ToolThenText("x", {}), reg, ReminderStore(db, clock))
    tool = next(t for t in alfred.tools() if t["name"] == "agent_reminders")
    assert tool["input_schema"]["properties"]["payload"] == schema


def test_identical_pending_reminder_not_duplicated(db, clock) -> None:
    store = ReminderStore(db, clock)
    a = store.add("Call Mom", "2026-12-06T17:00-05:00", TZ, repeat="weekly")
    b = store.add("call mom", "2026-12-06T17:00-05:00", TZ, repeat="weekly")
    assert a.id == b.id and len(store.upcoming()) == 1
    assert store.add("Call Mom", "2026-12-06T18:00-05:00", TZ, repeat="weekly").id != a.id
