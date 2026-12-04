"""Orchestrator entry point: wires everything together and runs it in one process.

Components started here:

* **Public API** (``ALFRED_PUBLIC_PORT``, 8100): health, agent list, manual
  task dispatch; later the status page and voice endpoint. Published to
  ``127.0.0.1`` only in dev. Every route except ``/health`` needs
  ``STATUS_PAGE_TOKEN``, and requests from agent subnets are refused outright.
* **Gateway API** (``ALFRED_GATEWAY_PORT``, 8200): the LLM gateway, the only
  thing agents may call, authenticated with per-agent gateway tokens.
* **Discord bot**: owner-only DMs and slash commands (skipped if no token).
* **Health loop**: reloads the agent registry when regenerated, polls health.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from alfred_agent.logs import setup_logging
from alfred_agent.protocol import TaskResponse

from .agent_registry import AgentRegistry, DispatchError
from .audit import AuditLog
from .briefing import Briefing
from .config import Settings, load_owner, load_yaml
from .costs import BudgetExceeded, UsageTracker
from .db import Database
from .llm_gateway import (AnthropicBackend, CompletionRequest, GatewayUnavailable, LLMGateway, RateLimited,
                          TierNotAllowed)
from .actions import Actions
from .approvals import Approvals
from .inbox import InboxStore
from .memory import PreferenceStore
from .reminders import ReminderStore
from .router import Alfred
from .shopping import ShoppingList
from .scheduler import Scheduler

log = logging.getLogger("alfred")

HEALTH_INTERVAL_S = 30


def _bearer(authorization: str | None) -> str:
    """Extract a bearer token or raise 401."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="unauthorized")
    return authorization[len("Bearer "):]


class Notifier:
    """Delivers owner alerts. Discord sets ``sender`` once connected; until then alerts are only logged."""

    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit
        self.sender: Callable[[str], Awaitable[None]] | None = None

    async def __call__(self, text: str) -> None:
        self._audit.record("alert", "alfred", text=text[:300])
        if self.sender is not None:
            await self.sender(text)
        else:
            log.warning("alert not delivered (Discord not connected)", extra={"alert": text[:300]})


class ManualTask(BaseModel):
    """Body of ``POST /api/agents/{name}/task`` (owner/testing use)."""

    model_config = ConfigDict(extra="forbid")
    type: str = Field(max_length=41)
    payload: dict[str, Any] = Field(default_factory=dict)


class AskBody(BaseModel):
    """Body of ``POST /api/ask``: talk to Alfred without Discord (testing, voice later)."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    channel: str = Field(default="api", pattern=r"^[a-z_]{1,20}$")


def build_public_app(settings: Settings, registry: AgentRegistry, alfred: Alfred | None = None,
                     tracker: UsageTracker | None = None, reminders: ReminderStore | None = None) -> FastAPI:
    """Build the owner-facing API. See module docstring for the security model."""
    app = FastAPI(title="alfred", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def refuse_agent_networks(request: Request, call_next):  # type: ignore[no-untyped-def]
        # Defence in depth: agents are attached to the orchestrator, so make
        # sure nothing on an agent subnet can use the owner-facing API.
        pool = registry.agent_subnet_pool
        host = request.client.host if request.client else None
        if pool and host:
            with contextlib.suppress(ValueError):
                if ipaddress.ip_address(host) in ipaddress.ip_network(pool):
                    return JSONResponse({"detail": "forbidden"}, status_code=403)
        return await call_next(request)

    def require_owner(authorization: str | None = Header(default=None)) -> None:
        if not hmac.compare_digest(_bearer(authorization).encode(), settings.status_token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "alfred", "profile": settings.profile}

    @app.get("/api/agents", dependencies=[Depends(require_owner)])
    async def list_agents() -> list[dict[str, Any]]:
        return [a.public() for a in registry.agents.values()]

    @app.post("/api/agents/{name}/task", dependencies=[Depends(require_owner)])
    async def run_task(name: str, body: ManualTask) -> TaskResponse:
        try:
            return await registry.dispatch(name, body.type, body.payload)
        except DispatchError as exc:
            log.warning("manual dispatch failed", extra={"agent": name, "error": str(exc)})
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ask", dependencies=[Depends(require_owner)])
    async def ask(body: AskBody) -> dict[str, Any]:
        if alfred is None:
            raise HTTPException(status_code=503, detail="not available")
        reply = await alfred.respond(body.text, channel=body.channel)
        return {"reply": reply.text, "cards": [{"kind": c.kind, "ref": c.ref, "text": c.text} for c in reply.cards]}

    @app.get("/api/shopping", dependencies=[Depends(require_owner)])
    async def shopping_list() -> dict[str, Any]:
        if alfred is None or alfred.shopping is None:
            raise HTTPException(status_code=503, detail="not available")
        return {"text": alfred.shopping.render(),
                "items": [i.__dict__ for i in alfred.shopping.items()]}

    @app.get("/api/cost", dependencies=[Depends(require_owner)])
    async def cost() -> dict[str, Any]:
        if tracker is None:
            raise HTTPException(status_code=503, detail="not available")
        return tracker.summary()

    @app.get("/api/reminders", dependencies=[Depends(require_owner)])
    async def list_reminders() -> list[dict[str, Any]]:
        if reminders is None:
            raise HTTPException(status_code=503, detail="not available")
        return [{"id": r.id, "text": r.text, "due": r.local_due().isoformat(timespec="minutes"),
                 "repeat": r.repeat, "status": r.status} for r in reminders.recent()]

    return app


def build_gateway_app(registry: AgentRegistry, gateway: LLMGateway | None = None) -> FastAPI:
    """Build the agent-facing LLM gateway API."""
    app = FastAPI(title="alfred-gateway", docs_url=None, redoc_url=None, openapi_url=None)

    def require_agent(authorization: str | None = Header(default=None)) -> str:
        agent = registry.agent_for_gateway_token(_bearer(authorization))
        if agent is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        return agent

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "alfred-gateway"}

    @app.post("/v1/complete")
    async def complete(body: CompletionRequest, agent: str = Depends(require_agent)) -> JSONResponse:
        info = registry.agents.get(agent)
        if gateway is None or not gateway.enabled or info is None:
            return JSONResponse({"detail": "LLM gateway not available"}, status_code=503)
        if info.paused:
            return JSONResponse({"detail": "agent paused"}, status_code=403)
        try:
            tier = gateway.effective_tier(body.tier, info.model_tier)
            res = await gateway.complete(agent, tier=tier, system=body.system,
                                         messages=[m.model_dump() for m in body.messages],
                                         max_tokens=body.max_tokens, cache_key=body.cache_key,
                                         json_schema=body.json_schema)
        except TierNotAllowed:
            return JSONResponse({"detail": "model calls not allowed for this agent"}, status_code=403)
        except (BudgetExceeded, RateLimited) as exc:
            return JSONResponse({"detail": f"refused: {type(exc).__name__}"}, status_code=429)
        except GatewayUnavailable:
            return JSONResponse({"detail": "model unavailable"}, status_code=503)
        return JSONResponse(res.public())

    return app


def briefing_job(owner: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The optional scheduled text briefing from owner.yaml (off by default)."""
    cfg = owner.get("briefing") or {}
    if not cfg.get("scheduled_text_enabled"):
        return []
    try:
        hh, mm = (int(x) for x in str(cfg.get("scheduled_time", "07:30")).split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except (ValueError, AssertionError):
        log.error("briefing.scheduled_time must be HH:MM")
        return []
    return [("alfred", {"cron": f"{mm} {hh} * * *", "task_type": "briefing"})]


def _apply_paused(registry: AgentRegistry, db: Database) -> None:
    """Restore each agent's paused flag from the database."""
    for name, info in registry.agents.items():
        info.paused = db.get(f"paused:{name}") == "1"


async def _health_loop(registry: AgentRegistry, db: Database, settings: Settings) -> None:
    """Reload the registry when it changes and poll agent health forever."""
    reg_path = settings.runtime_dir / "registry.json"
    mtime_seen = 0.0
    while True:
        with contextlib.suppress(FileNotFoundError):
            mtime = reg_path.stat().st_mtime
            if mtime != mtime_seen:
                try:
                    registry.load()
                    _apply_paused(registry, db)
                    mtime_seen = mtime
                    log.info("registry loaded", extra={"agents": sorted(registry.agents)})
                except (ValueError, KeyError, FileNotFoundError) as exc:
                    log.error("registry reload failed", extra={"error": str(exc)})
        await registry.refresh_health()
        await asyncio.sleep(HEALTH_INTERVAL_S)


async def serve() -> None:
    """Build every component and run them until stopped."""
    setup_logging("orchestrator")
    settings = Settings.from_env()
    log.info("Alfred starting", extra={"profile": settings.profile, "backend": settings.llm_backend})

    models = load_yaml(settings.config_dir / "models.yaml")
    budget = load_yaml(settings.config_dir / "budget.yaml")
    owner = load_owner(settings.config_dir)
    persona_text = Path(os.environ.get("ALFRED_PERSONA_PATH", "/srv/skill.md")).read_text(encoding="utf-8")

    db = Database(settings.data_dir / "alfred.db")
    audit = AuditLog(db)
    notifier = Notifier(audit)
    tracker = UsageTracker(db, budget, models.get("prices_usd_per_mtok", {}),
                           owner.get("timezone", settings.timezone), notifier)
    backend = AnthropicBackend(settings.anthropic_api_key) if settings.anthropic_api_key else None
    if backend is None:
        log.warning("ANTHROPIC_API_KEY not set: model calls are disabled")
    gateway = LLMGateway(backend, models, tracker, audit, notifier,
                         rate_limit_per_minute=int(budget.get("rate_limit_per_minute", 10)))
    registry = AgentRegistry(settings.runtime_dir)
    reminders = ReminderStore(db)
    shopping = ShoppingList(db)
    prefs = PreferenceStore(db)
    approvals = Approvals(db, Actions(shopping, reminders, owner.get("timezone", settings.timezone)), audit)
    alfred = Alfred(gateway, registry, db, audit, owner, persona_text, tier=models.get("router_tier", "small"),
                    reminders=reminders, prefs=prefs, shopping=shopping, approvals=approvals,
                    inbox=InboxStore(db), notify=notifier)

    alfred.briefing = Briefing(alfred, registry, tracker, audit)

    def scheduled_jobs() -> list[tuple[str, dict[str, Any]]]:
        jobs = [(name, entry) for name, info in registry.agents.items() if not info.paused
                for entry in info.schedule]
        return jobs + briefing_job(owner)

    async def run_job(agent: str, task_type: str, payload: dict[str, Any]) -> None:
        if agent == "alfred" and task_type == "briefing":
            # Optional scheduled briefing: a Discord TEXT only, never audio (spec section 3).
            reply = await alfred.briefing_reply()
            await notifier("\n\n".join([reply.text, *(c.text for c in reply.cards)]))
        else:
            await alfred.run_scheduled(agent, task_type, payload)

    servers = [
        uvicorn.Server(uvicorn.Config(build_public_app(settings, registry, alfred, tracker, reminders), host="0.0.0.0",
                                      port=settings.public_port, log_config=None, server_header=False)),
        uvicorn.Server(uvicorn.Config(build_gateway_app(registry, gateway), host="0.0.0.0",
                                      port=settings.gateway_port, log_config=None, server_header=False)),
    ]
    tasks = [asyncio.create_task(_health_loop(registry, db, settings))]
    coros = [s.serve() for s in servers]

    if settings.discord_token and settings.owner_discord_id:
        from .discord_bot import AlfredBot  # imported lazily: tests needn't load discord

        def set_paused(name: str, paused: bool) -> None:
            db.put(f"paused:{name}", "1" if paused else "0")
            registry.agents[name].paused = paused
            audit.record("agent_paused" if paused else "agent_resumed", "owner", agent=name)

        bot = AlfredBot(settings.owner_discord_id, alfred, registry, tracker, audit, set_paused, reminders,
                        shopping, approvals)
        notifier.sender = bot.notify
        coros.append(bot.start(settings.discord_token))
        # Reminders go out only as Discord text; with no Discord they wait (stay pending).
        tasks.append(asyncio.create_task(Scheduler(
            reminders, bot.deliver_reminder, audit, jobs=scheduled_jobs, run_job=run_job,
            tz=owner.get("timezone", settings.timezone)).run()))
    else:
        log.warning("Discord not configured (DISCORD_BOT_TOKEN / OWNER_DISCORD_ID): bot disabled")

    try:
        await asyncio.gather(*coros)
    finally:
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(serve())
