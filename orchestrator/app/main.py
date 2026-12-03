"""Orchestrator entry point: runs two HTTP servers in one process.

* **Public API** (``ALFRED_PUBLIC_PORT``, 8100): health, agent list, manual
  task dispatch; later the status page and the voice service's endpoint.
  Published to ``127.0.0.1`` only in dev. Every route except ``/health``
  requires ``STATUS_PAGE_TOKEN``, and requests from agent subnets are refused
  outright so an agent can never reach it.
* **Gateway API** (``ALFRED_GATEWAY_PORT``, 8200): the LLM gateway, the only
  thing agents may call. Authenticated with per-agent gateway tokens. The
  model backend arrives in Phase 2; until then it answers 501.

Discord, the scheduler and the real gateway are added in later phases.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import logging
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from alfred_agent.logs import setup_logging
from alfred_agent.protocol import TaskResponse

from .agent_registry import AgentRegistry, DispatchError
from .config import Settings

log = logging.getLogger("alfred")

HEALTH_INTERVAL_S = 30


def _bearer(authorization: str | None) -> str:
    """Extract a bearer token or raise 401."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="unauthorized")
    return authorization[len("Bearer "):]


class ManualTask(BaseModel):
    """Body of ``POST /api/agents/{name}/task`` (owner/testing use)."""

    model_config = ConfigDict(extra="forbid")
    type: str = Field(max_length=41)
    payload: dict[str, Any] = Field(default_factory=dict)


def build_public_app(settings: Settings, registry: AgentRegistry) -> FastAPI:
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

    return app


def build_gateway_app(registry: AgentRegistry) -> FastAPI:
    """Build the agent-facing LLM gateway API (model backend added in Phase 2)."""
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
    async def complete(agent: str = Depends(require_agent)) -> JSONResponse:
        log.info("model call refused: gateway backend not built yet", extra={"agent": agent})
        return JSONResponse({"detail": "LLM gateway not enabled yet"}, status_code=501)

    return app


async def _health_loop(registry: AgentRegistry, runtime_mtime: list[float], settings: Settings) -> None:
    """Reload the registry when it changes and poll agent health forever."""
    reg_path = settings.runtime_dir / "registry.json"
    while True:
        with contextlib.suppress(FileNotFoundError):
            mtime = reg_path.stat().st_mtime
            if mtime != runtime_mtime[0]:
                try:
                    registry.load()
                    runtime_mtime[0] = mtime
                    log.info("registry loaded", extra={"agents": sorted(registry.agents)})
                except (ValueError, KeyError, FileNotFoundError) as exc:
                    log.error("registry reload failed", extra={"error": str(exc)})
        await registry.refresh_health()
        await asyncio.sleep(HEALTH_INTERVAL_S)


async def serve() -> None:
    """Start both servers and the background health loop."""
    setup_logging("orchestrator")
    settings = Settings.from_env()
    registry = AgentRegistry(settings.runtime_dir)
    log.info("Alfred starting", extra={"profile": settings.profile})

    servers = [
        uvicorn.Server(uvicorn.Config(build_public_app(settings, registry), host="0.0.0.0",
                                      port=settings.public_port, log_config=None, server_header=False)),
        uvicorn.Server(uvicorn.Config(build_gateway_app(registry), host="0.0.0.0",
                                      port=settings.gateway_port, log_config=None, server_header=False)),
    ]
    health = asyncio.create_task(_health_loop(registry, [0.0], settings))
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        health.cancel()


if __name__ == "__main__":
    asyncio.run(serve())
