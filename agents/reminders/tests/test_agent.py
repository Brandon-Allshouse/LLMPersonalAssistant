"""Tests for the reminders agent. The gateway is faked; no model is called."""

from __future__ import annotations

import datetime as dt
import importlib
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
TZ = "America/New_York"
NOW = "2026-12-03T15:20-05:00"  # a Thursday


@pytest.fixture()
def agent_mod(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
    monkeypatch.setenv("AGENT_NAME", "reminders")
    monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
    monkeypatch.syspath_prepend(str(AGENT_DIR))
    for mod in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        sys.modules.pop(mod)
    return importlib.import_module("app.main")


def _ask(mod, text: str) -> dict:
    body = {"task_id": "t1", "type": "parse", "payload": {"text": text},
            "context": {"owner": {"timezone": TZ}, "upstream": {"now": NOW, "timezone": TZ}}}
    return TestClient(mod.app).post("/task", json=body, headers=AUTH).json()


def _fake_model(mod, monkeypatch, out: dict) -> list:
    calls = []

    async def complete(messages, **kw):
        calls.append((messages, kw))
        return {"text": json.dumps(out)}

    monkeypatch.setattr(mod.agent.gateway, "complete", complete)
    return calls


def test_fast_path_needs_no_model(agent_mod, monkeypatch) -> None:
    calls = _fake_model(agent_mod, monkeypatch, {})
    r = _ask(agent_mod, "Remind me to stretch in 2 minutes")
    assert r["status"] == "ok" and not calls
    assert r["result"] == {"text": "Stretch", "due_at": "2026-12-03T15:22-05:00", "repeat": "none",
                           "lead_time_min": 0, "parsed_by": "rules"}


@pytest.mark.parametrize("text,due", [
    ("remind me in an hour to call the bank", "2026-12-03T16:20-05:00"),
    ("Remind me to check the oven in half an hour", "2026-12-03T15:50-05:00"),
    ("remind me to water plants in 3 days", "2026-12-06T15:20-05:00"),
])
def test_fast_path_variants(agent_mod, monkeypatch, text: str, due: str) -> None:
    _fake_model(agent_mod, monkeypatch, {})
    assert _ask(agent_mod, text)["result"]["due_at"] == due


def test_model_path_with_structured_output(agent_mod, monkeypatch) -> None:
    calls = _fake_model(agent_mod, monkeypatch, {
        "status": "ok", "text": "Call Mom", "due_local": "2026-12-06T17:00", "repeat": "weekly",
        "lead_time_min": 0, "question": "", "confidence": 0.9})
    r = _ask(agent_mod, "Remind me to call Mom every Sunday at 5")
    assert r["status"] == "ok"
    assert r["result"]["due_at"] == "2026-12-06T17:00-05:00" and r["result"]["repeat"] == "weekly"
    messages, kw = calls[0]
    assert kw["tier"] == "small" and kw["json_schema"]["required"]
    assert "Thursday 2026-12-03 15:20" in messages[0]["content"]


def test_model_past_time_asks(agent_mod, monkeypatch) -> None:
    _fake_model(agent_mod, monkeypatch, {"status": "ok", "text": "Lunch", "due_local": "2026-12-03T12:00",
                                         "repeat": "none", "lead_time_min": 0, "question": "", "confidence": 0.9})
    assert _ask(agent_mod, "remind me about lunch at noon today")["status"] == "needs_clarification"


def test_model_clarification(agent_mod, monkeypatch) -> None:
    _fake_model(agent_mod, monkeypatch, {"status": "needs_clarification", "text": "", "due_local": "",
                                         "repeat": "none", "lead_time_min": 0,
                                         "question": "When should I remind you?", "confidence": 0.3})
    r = _ask(agent_mod, "remind me later")
    assert r["status"] == "needs_clarification" and r["result"]["question"] == "When should I remind you?"


def test_model_garbage_time_asks(agent_mod, monkeypatch) -> None:
    _fake_model(agent_mod, monkeypatch, {"status": "ok", "text": "x", "due_local": "next tuesday-ish",
                                         "repeat": "none", "lead_time_min": 0, "question": "", "confidence": 0.9})
    assert _ask(agent_mod, "remind me to x on tuesday at 3")["status"] == "needs_clarification"


def test_empty_text_asks(agent_mod) -> None:
    assert _ask(agent_mod, "")["status"] == "needs_clarification"


def test_parse_helpers(agent_mod) -> None:
    parse = importlib.import_module("app.parse")
    now = dt.datetime(2026, 12, 3, 15, 20, tzinfo=ZoneInfo(TZ))
    assert parse.fast_parse("remind me every day in 2 minutes", now) is None, "recurring goes to the model"
    assert parse.fast_parse("remind me at 5 in 2 minutes", now) is None
    assert parse.fast_parse("Remind me in 1 minute: voice test", now)["text"] == "Voice test", "no stray colon"
    assert parse.fast_parse("in 1 minute: voice test", now)["text"] == "Voice test"
    assert parse.local_to_iso("2026-07-01T09:00", TZ) == "2026-07-01T09:00-04:00"  # DST offset
    with pytest.raises(ValueError):
        parse.local_to_iso("tomorrow", TZ)


def test_other_payload_field_names_still_work(agent_mod) -> None:
    body = {"task_id": "t1", "type": "parse", "payload": {"task": "stretch", "when": "in 2 minutes"},
            "context": {"owner": {"timezone": TZ}, "upstream": {"now": NOW, "timezone": TZ}}}
    r = TestClient(agent_mod.app).post("/task", json=body, headers=AUTH).json()
    assert r["status"] == "ok" and r["result"]["text"] == "Stretch"


def _ask_ctx(mod, text: str, upstream: dict) -> dict:
    body = {"task_id": "t1", "type": "parse", "payload": {"text": text},
            "context": {"owner": {}, "upstream": upstream}}
    return TestClient(mod.app).post("/task", json=body, headers=AUTH).json()


def test_now_in_utc_is_shown_to_model_in_owner_time(agent_mod, monkeypatch) -> None:
    """Alfred might send UTC; the model must see the owner's wall clock, and no naive/aware crash."""
    calls = _fake_model(agent_mod, monkeypatch, {"status": "ok", "text": "Call Mom", "due_local": "2026-12-03T17:00",
                                                 "repeat": "none", "lead_time_min": 0, "question": "",
                                                 "confidence": 0.9})
    r = _ask_ctx(agent_mod, "remind me to call Mom at 5pm", {"now": "2026-12-03T20:20+00:00", "timezone": TZ})
    assert r["status"] == "ok", r
    assert "2026-12-03 15:20" in calls[0][0][0]["content"]
    assert r["result"]["due_at"] == "2026-12-03T17:00-05:00"


def test_naive_now_and_unknown_zone_do_not_crash(agent_mod, monkeypatch) -> None:
    calls = _fake_model(agent_mod, monkeypatch, {"status": "ok", "text": "Call Mom", "due_local": "2026-12-03T17:00",
                                                 "repeat": "none", "lead_time_min": 0, "question": "",
                                                 "confidence": 0.9})
    r = _ask_ctx(agent_mod, "remind me to call Mom at 5pm", {"now": "2026-12-03T15:20", "timezone": TZ})
    assert r["status"] == "ok" and r["result"]["due_at"] == "2026-12-03T17:00-05:00"
    r = _ask_ctx(agent_mod, "remind me to call Mom at 5pm", {"now": "2026-12-03T15:20", "timezone": "Mars/Base"})
    assert r["status"] == "ok" and r["result"]["due_at"].endswith("+00:00") and len(calls) == 2


def test_fast_path_hours_across_dst_is_elapsed_time(agent_mod) -> None:
    """1:30 EDT + 1 hour on the fall-back night is 1:30 EST (60 real minutes later), not 2:30."""
    parse = importlib.import_module("app.parse")
    now = dt.datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo(TZ))  # fold=0: EDT, -04:00
    due = dt.datetime.fromisoformat(parse.fast_parse("stretch in 1 hour", now)["due_at"])
    assert (due - now).total_seconds() == 3600 and due.utcoffset() == dt.timedelta(hours=-5)
    day = dt.datetime.fromisoformat(parse.fast_parse("stretch in 1 day", now)["due_at"])
    assert day.hour == 1 and day.minute == 30, "days keep the wall-clock time"
