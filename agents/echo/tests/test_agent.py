"""Tests for the echo agent. Run from the repo root: ``pytest agents/echo``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
    monkeypatch.setenv("AGENT_NAME", "echo")
    monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
    monkeypatch.syspath_prepend(str(AGENT_DIR))
    for mod in ("app.main", "app"):
        sys.modules.pop(mod, None)
    return TestClient(importlib.import_module("app.main").app)


def _task(type_: str, payload: dict | None = None) -> dict:
    return {"task_id": "t1", "type": type_, "payload": payload or {}}


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok", "agent": "echo", "version": 1}


def test_requires_secret(client: TestClient) -> None:
    assert client.post("/task", json=_task("echo", {"text": "hi"})).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert client.post("/task", json=_task("echo", {"text": "hi"}), headers=bad).status_code == 401


def test_echo(client: TestClient) -> None:
    r = client.post("/task", json=_task("echo", {"text": "Good evening"}), headers=AUTH).json()
    assert r["status"] == "ok"
    assert r["result"] == {"text": "Good evening", "length": 12}
    assert r["speakable"] == "Good evening"


def test_missing_text_needs_clarification(client: TestClient) -> None:
    r = client.post("/task", json=_task("echo"), headers=AUTH).json()
    assert r["status"] == "needs_clarification"


def test_unknown_task_is_out_of_scope(client: TestClient) -> None:
    r = client.post("/task", json=_task("delete_everything"), headers=AUTH).json()
    assert r["status"] == "out_of_scope"
