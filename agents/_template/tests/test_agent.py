"""Tests for the __AGENT_NAME__ agent. Run from the repo root: ``pytest agents/__AGENT_NAME__``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
    monkeypatch.setenv("AGENT_NAME", "__AGENT_NAME__")
    monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
    monkeypatch.syspath_prepend(str(AGENT_DIR))
    sys.modules.pop("app.main", None)
    sys.modules.pop("app", None)
    module = importlib.import_module("app.main")
    return TestClient(module.app)


def _task(type_: str, payload: dict | None = None) -> dict:
    return {"task_id": "t1", "type": type_, "payload": payload or {}}


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["agent"] == "__AGENT_NAME__"


def test_requires_secret(client: TestClient) -> None:
    assert client.post("/task", json=_task("example")).status_code == 401


def test_unknown_task_is_out_of_scope(client: TestClient) -> None:
    r = client.post("/task", json=_task("nope"), headers={"Authorization": f"Bearer {SECRET}"})
    assert r.json()["status"] == "out_of_scope"
