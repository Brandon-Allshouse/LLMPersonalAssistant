"""Phase 2: usage caps, LLM gateway, Alfred's router, Discord filtering.

No network: the model backend, agents and Discord are all faked.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from alfred_agent.protocol import TaskResponse, TaskStatus
from app.agent_registry import AgentRegistry, AgentInfo
from app.audit import AuditLog
from app.config import Settings
from app.costs import BudgetExceeded, Usage, UsageTracker, cost_usd
from app.db import Database
from app.discord_bot import format_cost, is_owner_dm, split_message
from app.llm_gateway import GatewayUnavailable, LLMGateway, RateLimited, TierNotAllowed
from app.main import build_gateway_app
from app.router import Alfred, render_persona

MODELS = {
    "tiers": {
        "small": {"model": "claude-haiku-5-5", "max_tokens": 1024, "effort": "low", "thinking": "disabled"},
        "strong": {"model": "claude-sonnet-5-5", "max_tokens": 2048, "effort": "low", "thinking": "between_tools"},
    },
    "prices_usd_per_mtok": {
        "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
        "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_write": 2.5, "cache_read": 0.1},
    },
    "response_cache_ttl_s": 900,
}
OWNER = {"owner_name": "Brandon", "address_as": "Master Brandon", "timezone": "America/New_York"}


def run(coro):
    return asyncio.run(coro)


class Alerts:
    """Collects owner alerts."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def __call__(self, text: str) -> None:
        self.sent.append(text)


def _resp(text: str = "Very good.", stop: str = "end_turn", blocks: list | None = None, **usage: int) -> Any:
    u = {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    u.update(usage)
    content = blocks if blocks is not None else [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(content=content, stop_reason=stop, usage=SimpleNamespace(**u))


class FakeBackend:
    """Returns queued responses (or raises queued exceptions) and records kwargs."""

    def __init__(self, *responses: Any) -> None:
        self.queue = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self.queue.pop(0) if self.queue else _resp()
        if isinstance(item, Exception):
            raise item
        return item


def _api_error(cls: type, status: int, error_type: str, code: str | None = None) -> Exception:
    body = {"type": "error", "error": {"type": error_type, "message": "x"}}
    if code:
        body["error"]["details"] = {"error_code": code}
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("x", response=httpx2.Response(status, request=req, json=body), body=body)


@pytest.fixture()
def env():
    db = Database(":memory:")
    audit = AuditLog(db)
    alerts = Alerts()
    budget = {"alert_at_fraction": 0.8, "global": {"daily_usd": 1.0, "monthly_usd": 5.0},
              "default_agent": {"daily_calls": 5, "daily_tokens": 100000},
              "agents": {"alfred": {"daily_calls": 100}, "tiny": {"daily_calls": 1}}}
    tracker = UsageTracker(db, budget, MODELS["prices_usd_per_mtok"], "America/New_York", alerts)
    return SimpleNamespace(db=db, audit=audit, alerts=alerts, tracker=tracker, budget=budget)


def _gateway(env, backend) -> LLMGateway:
    return LLMGateway(backend, MODELS, env.tracker, env.audit, env.alerts, rate_limit_per_minute=3)


# ------------------------------------------------------------------- costs
def test_cost_math() -> None:
    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    assert cost_usd("claude-haiku-5-5", u, MODELS["prices_usd_per_mtok"]) == pytest.approx(0.61)


def test_cap_of_one_call_refuses_second_and_alerts_once(env) -> None:
    run(env.tracker.check("tiny"))
    run(env.tracker.record("tiny", "claude-haiku-5-5", Usage(input_tokens=10, output_tokens=5)))
    for _ in range(2):
        with pytest.raises(BudgetExceeded, match="tiny daily calls"):
            run(env.tracker.check("tiny"))
    caps = [a for a in env.alerts.sent if "cap reached" in a]
    assert len(caps) == 1 and "tiny daily calls" in caps[0]


def test_alert_at_80_percent_once(env) -> None:
    for _ in range(4):
        run(env.tracker.record("weather", "claude-haiku-5-5", Usage(input_tokens=1)))
    warn = [a for a in env.alerts.sent if "80%" in a]
    assert len(warn) == 1 and "weather daily calls" in warn[0]


def test_daily_usd_cap(env) -> None:
    run(env.tracker.record("alfred", "claude-sonnet-5-5", Usage(output_tokens=100_000)))  # $1.00
    with pytest.raises(BudgetExceeded, match="daily spend"):
        run(env.tracker.check("alfred"))


def test_summary_per_caller(env) -> None:
    run(env.tracker.record("alfred", "claude-haiku-5-5", Usage(input_tokens=1000, output_tokens=100)))
    run(env.tracker.record("echo", "claude-haiku-5-5", Usage(input_tokens=500)))
    s = env.tracker.summary()
    assert {c["caller"] for c in s["callers"]} == {"alfred", "echo"}
    assert s["calls_today"] == 2
    assert "alfred" in format_cost(s)


# ----------------------------------------------------------------- gateway
def test_gateway_builds_cheap_request_and_records_usage(env) -> None:
    backend = FakeBackend(_resp(cache_read_input_tokens=400))
    res = run(_gateway(env, backend).complete("alfred", tier="small", system="persona",
                                              messages=[{"role": "user", "content": "hi"}], max_tokens=99999))
    kw = backend.calls[0]
    assert kw["model"] == "claude-haiku-5-5"
    assert kw["max_tokens"] == 1024, "max_tokens is capped to the tier"
    assert kw["thinking"] == {"type": "disabled"}
    assert kw["output_config"] == {"effort": "low"}
    # Stable system prompt: explicit breakpoint. One-shot prompt: no tail caching (pure write premium).
    assert kw["system"] == [{"type": "text", "text": "persona", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in kw
    assert res.text == "Very good." and res.usage.cache_read_tokens == 400
    assert env.tracker.caller_today("alfred")["calls"] == 1
    assert env.db.query("SELECT COUNT(*) AS n FROM audit WHERE kind = 'model_call'")[0]["n"] == 1


def test_tier_clamping() -> None:
    assert LLMGateway.effective_tier("strong", "small") == "small"
    assert LLMGateway.effective_tier(None, "strong") == "strong"
    assert LLMGateway.effective_tier("small", "strong") == "small"
    with pytest.raises(TierNotAllowed):
        LLMGateway.effective_tier("small", "none")


def test_spend_limit_error_alerts_owner_once(env) -> None:
    err = _api_error(anthropic.EnforcedSpendLimitReachedError, 429, "rate_limit_error",
                     "enforced_spend_limit_reached")
    gw = _gateway(env, FakeBackend(err, err))
    for _ in range(2):
        with pytest.raises(GatewayUnavailable):
            run(gw.complete("alfred", tier="small", messages=[{"role": "user", "content": "hi"}]))
    assert len(env.alerts.sent) == 1 and "spending limit" in env.alerts.sent[0]


def test_out_of_credit_error_is_friendly(env) -> None:
    gw = _gateway(env, FakeBackend(_api_error(anthropic.PaymentRequiredError, 402, "billing_error")))
    with pytest.raises(GatewayUnavailable):
        run(gw.complete("alfred", tier="small", messages=[{"role": "user", "content": "hi"}]))
    assert "out of credit" in env.alerts.sent[0]


def test_rate_limit_per_agent(env) -> None:
    gw = _gateway(env, FakeBackend())
    msg = [{"role": "user", "content": "hi"}]
    for _ in range(3):
        run(gw.complete("echo", tier="small", messages=msg))
    with pytest.raises(RateLimited):
        run(gw.complete("echo", tier="small", messages=msg))
    run(gw.complete("alfred", tier="small", messages=msg))  # Alfred is exempt


def test_answer_cache_skips_model(env) -> None:
    backend = FakeBackend()
    gw = _gateway(env, backend)
    msg = [{"role": "user", "content": "forecast"}]
    a = run(gw.complete("weather", tier="small", messages=msg, cache_key="nyc"))
    b = run(gw.complete("weather", tier="small", messages=msg, cache_key="nyc"))
    assert len(backend.calls) == 1 and b.cached_answer and b.text == a.text


def test_no_backend_is_unavailable(env) -> None:
    with pytest.raises(GatewayUnavailable):
        run(_gateway(env, None).complete("alfred", tier="small", messages=[{"role": "user", "content": "x"}]))


# --------------------------------------------------------- gateway HTTP API
def _registry_with(tmp_path: Path, tier: str) -> AgentRegistry:
    reg = {"agent_subnet_pool": "10.231.0.0/16", "agents": [{
        "name": "demo", "description": "demo agent for tests", "task_types": ["do"],
        "url": "http://agent-demo:8000", "model_tier": tier, "output_schema": {"type": "object"},
    }]}
    (tmp_path / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
    (tmp_path / "tokens.json").write_text(json.dumps({"demo": {"task_secret": "t", "gateway_token": "gw-demo"}}),
                                          encoding="utf-8")
    r = AgentRegistry(tmp_path)
    r.load()
    return r


@pytest.mark.parametrize("tier,expected", [("none", 403), ("small", 200)])
def test_gateway_endpoint_respects_manifest_tier(env, tmp_path: Path, tier: str, expected: int) -> None:
    backend = FakeBackend()
    client = TestClient(build_gateway_app(_registry_with(tmp_path, tier), _gateway(env, backend)))
    body = {"messages": [{"role": "user", "content": "hi"}], "tier": "strong"}
    r = client.post("/v1/complete", json=body, headers={"Authorization": "Bearer gw-demo"})
    assert r.status_code == expected
    if expected == 200:
        assert r.json()["model"] == "claude-haiku-5-5", "small agent asking for strong gets small"
        assert "content" not in r.json()


def test_gateway_endpoint_rejects_extra_fields(env, tmp_path: Path) -> None:
    client = TestClient(build_gateway_app(_registry_with(tmp_path, "small"), _gateway(env, FakeBackend())))
    body = {"messages": [{"role": "user", "content": "hi"}], "model": "claude-opus-5-5"}
    assert client.post("/v1/complete", json=body, headers={"Authorization": "Bearer gw-demo"}).status_code == 422


def test_gateway_endpoint_cap_returns_429(env, tmp_path: Path) -> None:
    registry = _registry_with(tmp_path, "small")
    env.budget["agents"]["demo"] = {"daily_calls": 1}
    client = TestClient(build_gateway_app(registry, _gateway(env, FakeBackend())))
    body, h = {"messages": [{"role": "user", "content": "hi"}]}, {"Authorization": "Bearer gw-demo"}
    assert client.post("/v1/complete", json=body, headers=h).status_code == 200
    assert client.post("/v1/complete", json=body, headers=h).status_code == 429
    assert any("demo daily calls" in a for a in env.alerts.sent)


# ------------------------------------------------------------------ router
class FakeRegistry:
    def __init__(self) -> None:
        self.agents = {"echo": AgentInfo(name="echo", description="Echo agent for tests", task_types=["echo"],
                                         url="x", model_tier="none", output_schema={}, egress=[],
                                         proposed_actions=[], schedule=[], healthy=True)}
        self.dispatched: list[tuple] = []

    async def dispatch(self, name, task_type, payload=None, context=None) -> TaskResponse:
        self.dispatched.append((name, task_type, payload, context))
        return TaskResponse(task_id="t", status=TaskStatus.OK, result={"text": payload.get("text")},
                            speakable=payload.get("text"))


def _alfred(env, backend, registry=None) -> Alfred:
    return Alfred(_gateway(env, backend), registry or FakeRegistry(), env.db, env.audit, OWNER,
                  "You serve {owner_name}; call them {address_as}.")


def test_persona_rendering() -> None:
    assert render_persona("Hi {address_as} ({owner_name})", OWNER) == "Hi Master Brandon (Brandon)"


def test_router_calls_agent_then_replies(env) -> None:
    tool_call = SimpleNamespace(type="tool_use", id="tu1", name="agent_echo",
                                input={"task_type": "echo", "payload": {"text": "testing"}})
    backend = FakeBackend(_resp(stop="tool_use", blocks=[tool_call]), _resp("It echoes 'testing', Master Brandon."))
    reg = FakeRegistry()
    reply = run(_alfred(env, backend, reg).handle("Please echo testing"))
    assert reply == "It echoes 'testing', Master Brandon."
    assert reg.dispatched[0][:3] == ("echo", "echo", {"text": "testing"})
    assert "address_as" in reg.dispatched[0][3].owner and "food_preferences" not in reg.dispatched[0][3].owner
    second = backend.calls[1]["messages"]
    assert second[-1]["content"][0]["type"] == "tool_result" and second[-1]["content"][0]["tool_use_id"] == "tu1"
    assert backend.calls[0]["system"][0]["text"] == "You serve Brandon; call them Master Brandon."
    assert backend.calls[0]["cache_control"] == {"type": "ephemeral"}, "Alfred's conversation tail is cached"
    assert backend.calls[0]["tools"][0]["name"] == "agent_echo"


def test_router_system_prompt_is_cache_stable(env) -> None:
    backend = FakeBackend(_resp("One."), _resp("Two."))
    alfred = _alfred(env, backend)
    run(alfred.handle("first"))
    run(alfred.handle("second"))
    assert backend.calls[0]["system"] == backend.calls[1]["system"]
    assert backend.calls[0]["tools"] == backend.calls[1]["tools"]
    # History carried forward, newest message last with a timestamp.
    msgs = backend.calls[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"] and msgs[-1]["content"].endswith("second")
    # The earlier turn is replayed byte-for-byte, so the cached prefix still matches.
    assert msgs[0] == backend.calls[0]["messages"][-1]


def test_router_skips_paused_agents(env) -> None:
    reg = FakeRegistry()
    reg.agents["echo"].paused = True
    assert _alfred(env, FakeBackend(), reg).tools() == []


def test_router_budget_exceeded_is_polite(env) -> None:
    env.budget["agents"]["alfred"] = {"daily_calls": 0}
    reply = run(_alfred(env, FakeBackend()).handle("hello"))
    assert "Master Brandon" in reply and "allowance" in reply


def test_router_unknown_tool_is_error_result(env) -> None:
    bad = SimpleNamespace(type="tool_use", id="tu1", name="shell", input={"cmd": "rm -rf /"})
    backend = FakeBackend(_resp(stop="tool_use", blocks=[bad]), _resp("I cannot do that."))
    reg = FakeRegistry()
    run(_alfred(env, backend, reg).handle("do something odd"))
    assert reg.dispatched == []
    assert backend.calls[1]["messages"][-1]["content"][0]["is_error"] is True


# ----------------------------------------------------------------- discord
@pytest.mark.parametrize("author,is_dm,is_bot,ok", [
    (42, True, False, True),     # owner DM
    (99, True, False, False),    # stranger DM
    (42, False, False, False),   # owner in a server channel
    (42, True, True, False),     # bot account
])
def test_owner_dm_filter(author: int, is_dm: bool, is_bot: bool, ok: bool) -> None:
    assert is_owner_dm(author, 42, is_dm, is_bot) is ok


def test_split_message() -> None:
    parts = split_message("line\n" * 1000)
    assert all(len(p) <= 2000 for p in parts) and "".join(parts).count("line") == 1000


def test_settings_repr_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATUS_PAGE_TOKEN", "s" * 40)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-secretvalue")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "discord-secret-value")
    monkeypatch.setenv("OWNER_DISCORD_ID", "123")
    s = Settings.from_env()
    assert "secretvalue" not in repr(s) and "discord-secret" not in repr(s) and "s" * 40 not in repr(s)


def test_subscription_backend_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATUS_PAGE_TOKEN", "s" * 40)
    monkeypatch.setenv("LLM_BACKEND", "subscription")
    with pytest.raises(RuntimeError, match="not supported"):
        Settings.from_env()


def test_gateway_endpoint_hides_rejected_request(env, tmp_path: Path) -> None:
    """An Anthropic 400 (kind "request") is a clean 502 with no upstream text, never a 500."""
    import anthropic
    backend = FakeBackend(_api_error(anthropic.BadRequestError, 400, "invalid_request_error"))
    client = TestClient(build_gateway_app(_registry_with(tmp_path, "small"), _gateway(env, backend)))
    r = client.post("/v1/complete", json={"messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": "Bearer gw-demo"})
    assert r.status_code == 502 and r.json() == {"detail": "model request rejected"}


def test_gateway_endpoint_enforces_manifest_budget(env, tmp_path: Path) -> None:
    reg = _registry_with(tmp_path, "small")
    reg.agents["demo"].budget_usd_per_day = 0.000001
    client = TestClient(build_gateway_app(reg, _gateway(env, FakeBackend())))
    body, hdr = {"messages": [{"role": "user", "content": "hi"}]}, {"Authorization": "Bearer gw-demo"}
    assert client.post("/v1/complete", json=body, headers=hdr).status_code == 200
    assert client.post("/v1/complete", json=body, headers=hdr).status_code == 429
