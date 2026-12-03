"""Orchestrator: registry discovery, dispatch validation, API auth."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent_registry import AgentRegistry, DispatchError
from app.config import Settings
from app.main import build_gateway_app, build_public_app

STATUS_TOKEN = "x" * 32
SCHEMA = {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}


@pytest.fixture()
def runtime(tmp_path: Path) -> Path:
    reg = {"agent_subnet_pool": "10.231.0.0/16", "agents": [{
        "name": "echo", "description": "echo agent for tests", "task_types": ["echo"],
        "url": "http://agent-echo:8000", "model_tier": "none", "output_schema": SCHEMA,
        "egress": [], "proposed_actions": [], "schedule": [],
    }]}
    (tmp_path / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
    (tmp_path / "tokens.json").write_text(json.dumps(
        {"echo": {"task_secret": "task-secret-echo", "gateway_token": "gw-token-echo"}}), encoding="utf-8")
    return tmp_path


def _registry(runtime: Path, handler) -> AgentRegistry:
    reg = AgentRegistry(runtime, transport=httpx.MockTransport(handler))
    reg.load()
    return reg


def _agent_reply(result: dict, status: str = "ok"):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer task-secret-echo"
        body = json.loads(request.content)
        return httpx.Response(200, json={"task_id": body["task_id"], "status": status, "result": result})
    return handler


def test_discovers_agents(runtime: Path) -> None:
    reg = _registry(runtime, _agent_reply({"text": "hi"}))
    assert list(reg.agents) == ["echo"]
    assert "task_secret" not in json.dumps(reg.agents["echo"].public())


def test_dispatch_ok(runtime: Path) -> None:
    resp = asyncio.run(_registry(runtime, _agent_reply({"text": "hi"})).dispatch("echo", "echo", {"text": "hi"}))
    assert resp.result == {"text": "hi"}


def test_dispatch_rejects_undeclared_task_type(runtime: Path) -> None:
    with pytest.raises(DispatchError, match="does not accept"):
        asyncio.run(_registry(runtime, _agent_reply({})).dispatch("echo", "shell"))


def test_dispatch_rejects_schema_violation(runtime: Path) -> None:
    with pytest.raises(DispatchError, match="output schema"):
        asyncio.run(_registry(runtime, _agent_reply({"text": 5})).dispatch("echo", "echo"))


def test_dispatch_rejects_wrong_task_id(runtime: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"task_id": "other", "status": "ok", "result": {"text": "x"}})
    with pytest.raises(DispatchError, match="different task"):
        asyncio.run(_registry(runtime, handler).dispatch("echo", "echo"))


def test_paused_agent_not_called(runtime: Path) -> None:
    reg = _registry(runtime, _agent_reply({"text": "hi"}))
    reg.agents["echo"].paused = True
    with pytest.raises(DispatchError, match="paused"):
        asyncio.run(reg.dispatch("echo", "echo"))


def test_gateway_token_lookup(runtime: Path) -> None:
    reg = _registry(runtime, _agent_reply({}))
    assert reg.agent_for_gateway_token("gw-token-echo") == "echo"
    assert reg.agent_for_gateway_token("task-secret-echo") is None


def test_settings_refuse_weak_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATUS_PAGE_TOKEN", "replace-with-a-long-random-string")
    with pytest.raises(RuntimeError):
        Settings.from_env()


def _settings(runtime: Path) -> Settings:
    return Settings(profile="dev", config_dir=runtime, runtime_dir=runtime, status_token=STATUS_TOKEN,
                    public_port=8100, gateway_port=8200)


def test_public_api_auth(runtime: Path) -> None:
    client = TestClient(build_public_app(_settings(runtime), _registry(runtime, _agent_reply({}))))
    assert client.get("/health").status_code == 200
    assert client.get("/api/agents").status_code == 401
    assert client.get("/api/agents", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/api/agents", headers={"Authorization": f"Bearer {STATUS_TOKEN}"})
    assert ok.status_code == 200 and ok.json()[0]["name"] == "echo"


def test_public_api_refuses_agent_subnet(runtime: Path) -> None:
    app = build_public_app(_settings(runtime), _registry(runtime, _agent_reply({})))
    client = TestClient(app, client=("10.231.1.5", 5000))
    assert client.get("/health").status_code == 403


def test_gateway_requires_agent_token(runtime: Path) -> None:
    client = TestClient(build_gateway_app(_registry(runtime, _agent_reply({}))))
    assert client.post("/v1/complete", json={}).status_code == 401
    assert client.post("/v1/complete", json={}, headers={"Authorization": f"Bearer {STATUS_TOKEN}"}).status_code == 401
    body = {"messages": [{"role": "user", "content": "hi"}]}
    # No backend configured -> 503, never a crash.
    assert client.post("/v1/complete", json=body, headers={"Authorization": "Bearer gw-token-echo"}).status_code == 503
