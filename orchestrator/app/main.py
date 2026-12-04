"""Orchestrator entry point: wires everything together and runs it in one process.

Components started here:

* **Public API** (``ALFRED_PUBLIC_PORT``, 8100): health, agent list, manual
  task dispatch, ``/api/voice`` for the native mic listener, and the private
  status page at ``/status`` (see :mod:`app.status`). Published to
  ``127.0.0.1`` only in dev. Also the "Talk to Alfred" page at ``/talk``
  (see :mod:`app.talk`). Every route except ``/health`` needs a token:
  ``STATUS_PAGE_TOKEN``, or for ``/api/voice`` only, ``VOICE_API_TOKEN``.
  Requests from agent subnets are refused outright.
* **Gateway API** (``ALFRED_GATEWAY_PORT``, 8200): the LLM gateway, the only
  thing agents may call, authenticated with per-agent gateway tokens.
* **Discord bot**: owner-only DMs and slash commands (skipped if no token).
* **Health loop**: reloads the agent registry when regenerated, polls health.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import hmac
import ipaddress
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

import anthropic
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
from .reminders import describe as describe_reminder
from .router import Alfred
from .shopping import ShoppingList
from .scheduler import Scheduler
from .docker_client import DockerClient, DockerUnavailable
from .health import HealthStore
from .status import build_status_router, declared_length, make_authenticator, make_gather
from .talk import build_talk_router
from .speech import SpeechClient, speech_allowed
from .voice import VoiceHandler

log = logging.getLogger("alfred")

HEALTH_INTERVAL_S = 30
MAX_MIC_BYTES = 2 * 1024 * 1024   # 15 s of 16 kHz 16-bit mono is under 0.5 MB
# Added to every public-API response that doesn't set its own (owner data must not be cached or sniffed).
BASELINE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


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
                     tracker: UsageTracker | None = None, reminders: ReminderStore | None = None,
                     voice: VoiceHandler | None = None, status_gather: Any = None,
                     timezone: str = "UTC") -> FastAPI:
    """Build the owner-facing API. See module docstring for the security model.

    Args:
        settings: Tokens and ports. ``status_token`` guards the owner routes,
            ``voice_api_token`` only ``/api/voice*``.
        registry: Agent registry (also gives the agent subnet pool to refuse).
        alfred, tracker, reminders, voice: Optional components; routes that need
            a missing one answer 503 (``voice`` missing: no ``/talk`` page at all).
        status_gather: Data source for ``/status``; None leaves the page out.
        timezone: Owner's timezone for the status page.

    Returns:
        The FastAPI app (no OpenAPI/docs endpoints). Every response carries
        :data:`BASELINE_HEADERS` unless the route set stricter ones.
    """
    app = FastAPI(title="alfred", docs_url=None, redoc_url=None, openapi_url=None)
    if status_gather is not None:
        app.include_router(build_status_router(settings.status_token, status_gather, timezone))
    if voice is not None:
        # The talk page: same owner login as the status page (see app.talk for its security model).
        app.include_router(build_talk_router(make_authenticator(settings.status_token), voice))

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
        response = await call_next(request)
        # Baseline headers on every response (JSON API, errors, 404s); pages set stricter ones themselves.
        for name, value in BASELINE_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    def require_owner(authorization: str | None = Header(default=None)) -> None:
        if not hmac.compare_digest(_bearer(authorization).encode(), settings.status_token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    def require_voice(authorization: str | None = Header(default=None)) -> None:
        # A separate token: the laptop listener can talk to Alfred, but can't read the API.
        if not settings.voice_api_token or not hmac.compare_digest(
                _bearer(authorization).encode(), settings.voice_api_token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "alfred", "profile": settings.profile}

    @app.post("/api/voice/listening", dependencies=[Depends(require_voice)])
    async def listening(x_selftest: str = Header(default="")) -> dict[str, Any]:
        """The wake word fired on a machine with no speaker (the Pi): say so in Discord instead of a chime."""
        if x_selftest != "1" and voice is not None and voice.discord is not None:
            await voice.discord.send_text("🎙 Listening…")
        return {"ok": True}

    @app.post("/api/voice", dependencies=[Depends(require_voice)])
    async def mic_request(request: Request, x_has_speaker: str = Header(default="1")) -> dict[str, Any]:
        """One spoken request from the native listener: WAV in, text (and maybe WAV) out."""
        if voice is None:
            raise HTTPException(status_code=503, detail="not available")
        if declared_length(request) > MAX_MIC_BYTES:
            raise HTTPException(status_code=413, detail="too large")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_MIC_BYTES:
                raise HTTPException(status_code=413, detail="too large")
        with speech_allowed():   # the owner just spoke to Alfred: a spoken reply is allowed
            res = await voice.handle_mic(bytes(body), has_speaker=x_has_speaker == "1")
        return {"heard": res.heard, "reply": res.reply, "follow_up": res.follow_up,
                "audio_wav_b64": base64.b64encode(res.wav).decode() if res.wav else None}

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
    """Build the agent-facing LLM gateway API.

    Args:
        registry: Maps each per-agent gateway token to its agent (constant-time lookup there).
        gateway: The LLM gateway; None (or disabled) answers 503.

    Returns:
        The FastAPI app. Each call is attributed to the agent its token belongs
        to, never to anything the request body claims; refusals name only the reason class.
    """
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
                                         json_schema=body.json_schema, daily_usd=info.budget_usd_per_day)
        except TierNotAllowed:
            return JSONResponse({"detail": "model calls not allowed for this agent"}, status_code=403)
        except (BudgetExceeded, RateLimited) as exc:
            return JSONResponse({"detail": f"refused: {type(exc).__name__}"}, status_code=429)
        except GatewayUnavailable:
            return JSONResponse({"detail": "model unavailable"}, status_code=503)
        except anthropic.APIError as exc:
            # A rejected request (our bug or a bad agent payload): already audited by the
            # gateway; the agent gets a generic answer, never the upstream error text.
            log.warning("model request rejected", extra={"agent": agent, "error": type(exc).__name__})
            return JSONResponse({"detail": "model request rejected"}, status_code=502)
        return JSONResponse(res.public())

    return app


def briefing_job(owner: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The optional scheduled text briefing from owner.yaml (off by default)."""
    cfg = owner.get("briefing") or {}
    if not cfg.get("scheduled_text_enabled"):
        return []
    try:
        hh, mm = (int(x) for x in str(cfg.get("scheduled_time", "07:30")).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError("out of range")
    except ValueError:
        log.error("briefing.scheduled_time must be HH:MM")
        return []
    return [("alfred", {"cron": f"{mm} {hh} * * *", "task_type": "briefing"})]


def _service_token(settings: Settings, name: str, key: str) -> str:
    """A core service's generated token from ``/run/alfred/<name>.json`` ("" if absent)."""
    try:
        return str(json.loads((settings.runtime_dir / f"{name}.json").read_text(encoding="utf-8")).get(key, ""))
    except (FileNotFoundError, ValueError):
        return ""


def _voice_handler(settings: Settings, alfred: Alfred, audit: AuditLog) -> VoiceHandler | None:
    """The voice handler, if ``tools/gen_compose.py`` has generated the voice container's token."""
    path = settings.runtime_dir / "voice.json"
    try:
        token = json.loads(path.read_text(encoding="utf-8")).get("voice_service_token", "")
    except (FileNotFoundError, ValueError):
        token = ""
    if len(token) < 24:
        log.warning("voice disabled: no voice service token (run tools/gen_compose.py)")
        return None
    return VoiceHandler(SpeechClient(settings.voice_url, token), alfred, settings.audio_output, audit)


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
    docker_token = _service_token(settings, "docker", "docker_proxy_token")
    docker = DockerClient(settings.docker_url, docker_token) if len(docker_token) >= 24 else None
    if docker is None:
        log.warning("Docker proxy token missing (run tools/gen_compose.py): container actions disabled")
    approvals = Approvals(db, Actions(shopping, reminders, owner.get("timezone", settings.timezone), docker), audit)
    alfred = Alfred(gateway, registry, db, audit, owner, persona_text, tier=models.get("router_tier", "small"),
                    reminders=reminders, prefs=prefs, shopping=shopping, approvals=approvals,
                    inbox=InboxStore(db), notify=notifier)

    alfred.briefing = Briefing(alfred, registry, tracker, audit)
    alfred.health = HealthStore(db)

    async def caretaker_upstream() -> dict[str, Any]:
        # The caretaker has no Docker access; Alfred reads status via the proxy and passes it in.
        out: dict[str, Any] = {}
        if docker is not None:
            for key, call in (("containers", docker.containers), ("docker", docker.disk)):
                try:
                    out[key] = await call()
                except DockerUnavailable as exc:
                    log.warning("docker proxy unavailable", extra={"error": str(exc)})
        return out

    alfred.upstream_providers["caretaker"] = caretaker_upstream
    status_gather = make_gather(settings.profile, registry, tracker, audit, alfred.health, approvals, reminders,
                                shopping, docker, describe_reminder)
    voice = _voice_handler(settings, alfred, audit)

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
        uvicorn.Server(uvicorn.Config(build_public_app(settings, registry, alfred, tracker, reminders, voice,
                                                       status_gather, owner.get("timezone", settings.timezone)),
                                      host="0.0.0.0",  # nosec B104 - see compose: 8100 published to 127.0.0.1 only, 8200 on internal nets
                                      port=settings.public_port, log_config=None, server_header=False)),
        uvicorn.Server(uvicorn.Config(build_gateway_app(registry, gateway), host="0.0.0.0",  # nosec B104 - see compose: 8100 published to 127.0.0.1 only, 8200 on internal nets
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
                        shopping, approvals, voice)
        notifier.sender = bot.notify
        alfred.card_sender = bot.send_card
        if voice is not None:
            voice.discord = bot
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
        if voice is not None and voice.speech is not None:
            await voice.speech.aclose()  # release pooled connections to the voice container


if __name__ == "__main__":
    asyncio.run(serve())
