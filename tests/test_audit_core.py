"""Audit of the orchestrator core: prompt-caching layout, answer cache, untrusted-input
hardening, bulk approvals, concurrent health checks and scheduler overlap.

No network and no secrets: the model backend, agents and Discord are faked.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from alfred_agent.protocol import TaskResponse, TaskStatus
from app import llm_gateway
from app.actions import Actions
from app.agent_registry import AgentInfo, AgentRegistry, DispatchError
from app.approvals import TTL_S, Approvals
from app.audit import AuditLog
from app.config import Settings
from app.costs import UsageTracker
from app.db import Database
from app.inbox import alert_text, plain
from app.llm_gateway import LLMGateway, RateLimited
from app.reminders import ReminderStore
from app.router import Alfred
from app.scheduler import Scheduler
from app.shopping import ShoppingList

MODELS = {
    "tiers": {"small": {"model": "claude-haiku-5-5", "max_tokens": 1024, "effort": "low", "thinking": "disabled"}},
    "prices_usd_per_mtok": {"claude-haiku-5-5": {"input": 0.1, "output": 0.5, "cache_write": 0.125,
                                                 "cache_read": 0.01}},
    "response_cache_ttl_s": 900,
}
OWNER = {"owner_name": "Owner", "address_as": "Sir", "timezone": "UTC"}
USER = [{"role": "user", "content": "hi"}]


def run(coro):
    return asyncio.run(coro)


async def _no_alert(_: str) -> None:
    return None


def _resp(text: str = "ok", stop: str = "end_turn", blocks: list | None = None) -> Any:
    usage = SimpleNamespace(input_tokens=10, output_tokens=2, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    return SimpleNamespace(content=blocks or [SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=usage)


class FakeBackend:
    """Records kwargs; returns queued responses."""

    def __init__(self, *responses: Any) -> None:
        self.queue, self.calls = list(responses), []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.queue.pop(0) if self.queue else _resp()


@pytest.fixture()
def db() -> Database:
    return Database(":memory:")


def _gateway(db: Database, backend: FakeBackend, rate: int = 100) -> LLMGateway:
    budget = {"global": {"daily_usd": 10.0}, "default_agent": {"daily_calls": 1000}}
    tracker = UsageTracker(db, budget, MODELS["prices_usd_per_mtok"], "UTC", _no_alert)
    return LLMGateway(backend, MODELS, tracker, AuditLog(db), _no_alert, rate_limit_per_minute=rate)


# ------------------------------------------------------------ prompt caching
def test_system_prompt_gets_explicit_cache_breakpoint(db) -> None:
    backend = FakeBackend()
    run(_gateway(db, backend).complete("email", tier="small", system="stable rules", messages=USER))
    kw = backend.calls[0]
    assert kw["system"] == [{"type": "text", "text": "stable rules", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in kw, "one-shot prompt: caching the unique tail only pays the write premium"


@pytest.mark.parametrize("messages,tools,expected", [
    (USER, [{"name": "t", "input_schema": {"type": "object"}}], True),       # tool loop continues
    ([*USER, {"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}], None, True),  # history
    (USER, None, False),
])
def test_tail_caching_only_when_conversation_continues(db, messages, tools, expected) -> None:
    backend = FakeBackend()
    run(_gateway(db, backend).complete("email", tier="small", messages=messages, tools=tools))
    assert ("cache_control" in backend.calls[0]) is expected


def test_explicit_cache_tail_overrides_default(db) -> None:
    backend = FakeBackend()
    run(_gateway(db, backend).complete("alfred", tier="small", messages=USER, cache_tail=True))
    assert backend.calls[0]["cache_control"] == {"type": "ephemeral"}


def test_no_system_means_no_system_block(db) -> None:
    backend = FakeBackend()
    run(_gateway(db, backend).complete("alfred", tier="small", messages=USER))
    assert "system" not in backend.calls[0]


# --------------------------------------------------------------- answer cache
def test_cached_answers_do_not_use_rate_limit(db) -> None:
    backend = FakeBackend()
    gw = _gateway(db, backend, rate=1)
    run(gw.complete("weather", tier="small", messages=USER, cache_key="k"))
    for _ in range(3):  # served from cache: no model call, no rate-limit hit
        assert run(gw.complete("weather", tier="small", messages=USER, cache_key="k")).cached_answer
    assert len(backend.calls) == 1
    with pytest.raises(RateLimited):
        run(gw.complete("weather", tier="small", messages=USER, cache_key="other"))


def test_answer_cache_is_bounded_and_evicts_expired(db, monkeypatch) -> None:
    monkeypatch.setattr(llm_gateway, "MAX_ANSWER_CACHE", 3)
    gw = _gateway(db, FakeBackend())
    for i in range(6):
        run(gw.complete("weather", tier="small", messages=USER, cache_key=f"k{i}"))
    assert len(gw._answer_cache) <= 3
    for key in gw._answer_cache:  # force-expire everything
        gw._answer_cache[key] = (time.time() - 1, gw._answer_cache[key][1])
    run(gw.complete("weather", tier="small", messages=USER, cache_key="fresh"))
    assert len(gw._answer_cache) == 1


# --------------------------------------------------------------------- router
class StateRegistry:
    """One email agent that echoes back the payload it received."""

    def __init__(self) -> None:
        self.agents = {"email": AgentInfo(name="email", description="mail", task_types=["check"], url="x",
                                          model_tier="small", output_schema={}, egress=[], proposed_actions=[],
                                          schedule=[], healthy=True)}
        self.payloads: list[dict[str, Any]] = []

    async def dispatch(self, name, task_type, payload=None, context=None) -> TaskResponse:
        self.payloads.append(payload)
        return TaskResponse(task_id="t", status=TaskStatus.OK, result={})


def _alfred(db: Database, registry: Any, backend: FakeBackend | None = None, **kw: Any) -> Alfred:
    return Alfred(_gateway(db, backend or FakeBackend()), registry, db, AuditLog(db), OWNER, "persona", **kw)


def test_model_cannot_supply_agent_state(db) -> None:
    reg = StateRegistry()
    alfred = _alfred(db, reg)
    run(alfred._run_agent("email", {"task_type": "check", "payload": {"state": {"last_uid": 0}}}, []))
    assert "state" not in reg.payloads[0], "a model-supplied state is dropped"
    db.put("state:email:check", json.dumps({"last_uid": 104}))
    run(alfred._run_agent("email", {"task_type": "check", "payload": {"state": {"last_uid": 0}}}, []))
    assert reg.payloads[1]["state"] == {"last_uid": 104}, "only Alfred's saved state is passed"


def test_bool_is_not_an_id(db) -> None:
    alfred = _alfred(db, StateRegistry(), reminders=ReminderStore(db))
    out, is_error = alfred._builtin("cancel_reminder", {"id": True})
    assert is_error and "integer" in out


def test_router_requests_tail_caching(db) -> None:
    backend = FakeBackend()
    run(_alfred(db, StateRegistry(), backend).respond("hello"))
    assert backend.calls[0]["cache_control"] == {"type": "ephemeral"}
    assert backend.calls[0]["system"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------- inbox
def test_email_alert_escapes_markdown_and_links() -> None:
    item = {"category": "urgent", "from": "evil_[x]", "subject": "s",
            "summary": "Pay now [your bank](https://evil.example)\n# HEADER **bold**"}
    text = alert_text(item)
    assert "](" not in text and "\n" not in text.split("**Urgent email**", 1)[1]
    assert r"\[your bank\]\(https://evil.example\)" in text and r"\*\*bold\*\*" in text
    assert text.startswith("📧 **Urgent email**"), "Alfred's own formatting is kept"


def test_plain_caps_length() -> None:
    assert len(plain("a" * 1000, 50)) == 50 and plain(None) == ""


# ------------------------------------------------------------------- shopping
@pytest.mark.parametrize("qty", [float("nan"), float("inf"), -1, 10**9, True])
def test_shopping_rejects_bad_quantities(db, qty) -> None:
    sl = ShoppingList(db)
    with pytest.raises((ValueError, TypeError)):
        sl.add("eggs", qty)
    assert sl.add_many([{"name": "eggs", "quantity": qty}, {"name": "milk", "quantity": 1}])[0].name == "Milk"


# ------------------------------------------------------------------ approvals
def test_pending_expires_in_bulk(db) -> None:
    now = [1000.0]
    ap = Approvals(db, Actions(ShoppingList(db), ReminderStore(db), "UTC"), AuditLog(db), clock=lambda: now[0])
    old = ap.create("add_to_shopping_list", {"items": [{"name": "eggs"}]}, "", "recipes")
    now[0] += TTL_S + 1
    fresh = ap.create("add_to_shopping_list", {"items": [{"name": "milk"}]}, "", "recipes")
    assert [a.id for a in ap.pending()] == [fresh.id]
    assert ap.get(old.id).status == "expired"
    assert ap.find_pending("add_to_shopping_list", {"items": [{"name": "milk"}]}).id == fresh.id


# ------------------------------------------------------------------- registry
def _registry(tmp_path: Path, handler, tokens: dict | None = None) -> AgentRegistry:
    agents = [{"name": n, "description": n, "task_types": ["do"], "url": f"http://agent-{n}:8000",
               "model_tier": "none", "output_schema": {"type": "object"}} for n in ("a", "b", "c")]
    (tmp_path / "registry.json").write_text(json.dumps({"agents": agents}), encoding="utf-8")
    toks = tokens if tokens is not None else {n: {"task_secret": f"s-{n}", "gateway_token": f"g-{n}"}
                                              for n in ("a", "b", "c")}
    (tmp_path / "tokens.json").write_text(json.dumps(toks), encoding="utf-8")
    r = AgentRegistry(tmp_path, transport=httpx.MockTransport(handler))
    r.load()
    return r


def test_health_checks_are_concurrent_and_tolerate_odd_bodies(tmp_path) -> None:
    in_flight, peak = [0], [0]

    async def handler(request: httpx.Request) -> httpx.Response:
        in_flight[0] += 1
        peak[0] = max(peak[0], in_flight[0])
        await asyncio.sleep(0.05)
        in_flight[0] -= 1
        host = request.url.host
        if host == "agent-b":
            return httpx.Response(200, json=["not", "a", "dict"])
        return httpx.Response(200, json={"agent": host.removeprefix("agent-")})

    reg = _registry(tmp_path, handler)
    run(reg.refresh_health())
    assert peak[0] == 3, "all agents polled at once"
    assert reg.agents["a"].healthy and reg.agents["c"].healthy and reg.agents["b"].healthy is False


def test_empty_gateway_token_never_authenticates(tmp_path) -> None:
    reg = _registry(tmp_path, lambda r: httpx.Response(200), tokens={"a": {"task_secret": "", "gateway_token": ""}})
    assert reg.agent_for_gateway_token("") is None
    with pytest.raises(DispatchError, match="no task secret"):
        run(reg.dispatch("a", "do", {}))


# ------------------------------------------------------------------ scheduler
def test_overlapping_scheduled_job_is_skipped(db) -> None:
    import datetime as dt

    async def scenario() -> tuple[int, int, int]:
        release = asyncio.Event()
        started: list[str] = []

        async def job(agent: str, task_type: str, payload: dict) -> None:
            started.append(agent)
            await release.wait()

        minute = [dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.timezone.utc)]
        sched = Scheduler(ReminderStore(db), _deliver, AuditLog(db), jobs=lambda: [("email", {
            "cron": "* * * * *", "task_type": "check"})], run_job=job, clock=lambda: minute[0])
        first = sched.start_jobs()
        await asyncio.sleep(0)
        minute[0] += dt.timedelta(minutes=1)
        second = sched.start_jobs()            # previous run still going: skipped
        release.set()
        await asyncio.sleep(0.01)
        minute[0] += dt.timedelta(minutes=1)
        third = sched.start_jobs()             # finished: runs again
        release.set()
        await asyncio.sleep(0.01)
        return first, second, third

    assert run(scenario()) == (1, 0, 1)


def test_failed_scheduled_job_frees_its_slot(db) -> None:
    import datetime as dt

    async def scenario() -> int:
        async def boom(agent: str, task_type: str, payload: dict) -> None:
            raise RuntimeError("agent exploded")

        minute = [dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.timezone.utc)]
        sched = Scheduler(ReminderStore(db), _deliver, AuditLog(db), jobs=lambda: [("email", {
            "cron": "* * * * *", "task_type": "check"})], run_job=boom, clock=lambda: minute[0])
        sched.start_jobs()
        await asyncio.sleep(0.01)
        minute[0] += dt.timedelta(minutes=1)
        return sched.start_jobs()

    assert run(scenario()) == 1


async def _deliver(_: Any) -> bool:
    return True


# -------------------------------------------------------------------- db/config
def test_hot_queries_have_indexes(db) -> None:
    ShoppingList(db)
    from app.inbox import InboxStore
    InboxStore(db)
    names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"chat_ts", "audit_actor", "audit_kind_actor", "email_items_seen"} <= names


def test_docker_url_from_env(monkeypatch) -> None:
    monkeypatch.setenv("STATUS_PAGE_TOKEN", "x" * 32)
    monkeypatch.setenv("ALFRED_DOCKER_URL", "http://docker-proxy:9999")
    assert Settings.from_env().docker_url == "http://docker-proxy:9999"


# ------------------------------------------------------------ per-agent dollar cap (manifest)
def test_manifest_daily_usd_cap_is_enforced(db: Database) -> None:
    """budget_usd_per_day from agent.yaml refuses that agent's calls once today's spend reaches it."""
    from app.costs import BudgetExceeded
    gw = _gateway(db, FakeBackend())
    run(gw.complete("email", tier="small", messages=USER, daily_usd=0.000001))  # first call: under the cap
    with pytest.raises(BudgetExceeded, match="email daily spend"):
        run(gw.complete("email", tier="small", messages=USER, daily_usd=0.000001))
    # 0 means no per-agent dollar cap; another agent is unaffected by email's spend.
    run(gw.complete("email", tier="small", messages=USER, daily_usd=0.0))
    run(gw.complete("recipes", tier="small", messages=USER, daily_usd=0.000001))


def test_registry_reads_manifest_budget(tmp_path: Path) -> None:
    agent = {"name": "a", "description": "d", "task_types": ["t"], "url": "http://agent-a:8000",
             "model_tier": "small", "output_schema": {}, "budget_usd_per_day": 0.05}
    bad = dict(agent, name="b", url="http://agent-b:8000", budget_usd_per_day=-3)
    (tmp_path / "registry.json").write_text(json.dumps({"agent_subnet_pool": "10.231.0.0/16",
                                                        "agents": [agent, bad]}))
    (tmp_path / "tokens.json").write_text("{}")
    reg = AgentRegistry(tmp_path)
    reg.load()
    assert reg.agents["a"].budget_usd_per_day == 0.05
    assert reg.agents["b"].budget_usd_per_day == 0.0, "negative caps are clamped, never 'unlimited credit'"
