"""SDK enforcement: tool allowlist, auth, output schema, proposed actions."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from alfred_agent import (Agent, ManifestError, ProposedAction, TaskRequest, TaskResult, TaskStatus,
                          ToolNotAllowedError)

SECRET = "s3cret-for-tests"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def _agent(make_agent) -> Agent:
    return Agent(make_agent(), name="demo", task_secret=SECRET)


def test_empty_secret_refused(make_agent) -> None:
    with pytest.raises(ValueError):
        Agent(make_agent(), name="demo", task_secret="")


def test_tool_not_in_manifest_cannot_register(make_agent) -> None:
    agent = _agent(make_agent)
    with pytest.raises(ToolNotAllowedError):
        @agent.tool("rogue_tool", description="not in the manifest")
        def rogue() -> None:  # pragma: no cover - never registered
            pass


def test_unregistered_tool_call_rejected(make_agent) -> None:
    agent = _agent(make_agent)

    @agent.tool("allowed_tool", description="fine")
    def ok() -> int:
        return 1

    assert asyncio.run(agent.tools.call("allowed_tool", {})) == 1
    with pytest.raises(ToolNotAllowedError):
        asyncio.run(agent.tools.call("rm_rf", {}))


def test_undeclared_task_type_handler_refused(make_agent) -> None:
    agent = _agent(make_agent)
    with pytest.raises(ManifestError):
        agent.task("not_declared")


def _client_with(agent: Agent, handler) -> TestClient:
    agent.task("do")(handler)
    return TestClient(agent.app)


def _body(type_: str = "do") -> dict:
    return {"task_id": "abc", "type": type_, "payload": {}}


def test_auth_required_before_body_parsing(make_agent) -> None:
    client = _client_with(_agent(make_agent), lambda r: TaskResult(result={"value": 1}))
    assert client.post("/task", json={"garbage": True}).status_code == 401
    assert client.post("/task", json=_body(), headers={"Authorization": "Bearer nope"}).status_code == 401


def test_ok_result_passes(make_agent) -> None:
    client = _client_with(_agent(make_agent), lambda r: TaskResult(result={"value": 7}, speakable="seven"))
    r = client.post("/task", json=_body(), headers=AUTH).json()
    assert r["status"] == "ok" and r["result"] == {"value": 7} and r["task_id"] == "abc"


def test_result_violating_schema_becomes_error(make_agent) -> None:
    client = _client_with(_agent(make_agent), lambda r: TaskResult(result={"value": "not an int", "x": 1}))
    r = client.post("/task", json=_body(), headers=AUTH).json()
    assert r["status"] == "error"
    assert "x" not in r["result"]


def test_out_of_scope(make_agent) -> None:
    client = _client_with(_agent(make_agent), lambda r: TaskResult(result={"value": 1}))
    r = client.post("/task", json=_body("format_disk"), headers=AUTH)
    assert r.status_code == 200 and r.json()["status"] == "out_of_scope"


def test_handler_exception_does_not_leak(make_agent) -> None:
    def boom(_: TaskRequest) -> TaskResult:
        raise RuntimeError("password=hunter2 at /secret/path")

    r = _client_with(_agent(make_agent), boom).post("/task", json=_body(), headers=AUTH).json()
    assert r["status"] == "error"
    assert "hunter2" not in str(r) and "/secret/path" not in str(r)


def test_proposed_action_must_be_in_manifest(make_agent) -> None:
    def propose(_: TaskRequest) -> TaskResult:
        return TaskResult(status=TaskStatus.PROPOSES_ACTION,
                          proposed_action=ProposedAction(action="restart_container"))

    r = _client_with(_agent(make_agent), propose).post("/task", json=_body(), headers=AUTH).json()
    assert r["status"] == "error"


def test_allowed_proposed_action_passes(make_agent) -> None:
    def propose(_: TaskRequest) -> TaskResult:
        return TaskResult(status=TaskStatus.PROPOSES_ACTION,
                          proposed_action=ProposedAction(action="create_reminder", params={"text": "x"}))

    r = _client_with(_agent(make_agent), propose).post("/task", json=_body(), headers=AUTH).json()
    assert r["status"] == "proposes_action"
    assert r["proposed_action"]["action"] == "create_reminder"


def test_extra_fields_in_request_rejected(make_agent) -> None:
    client = _client_with(_agent(make_agent), lambda r: TaskResult(result={"value": 1}))
    r = client.post("/task", json={**_body(), "run_as": "root"}, headers=AUTH)
    assert r.status_code == 422
