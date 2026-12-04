"""Agent discovery, health tracking and task dispatch.

``tools/gen_compose.py`` writes two files that are mounted read-only at
``/run/alfred``:

* ``registry.json``: each agent's manifest fields, URL and output schema;
* ``tokens.json``: each agent's task secret (Alfred -> agent) and gateway
  token (agent -> Alfred).

Alfred finds agents from these files, so adding an agent needs no code change
here. Dispatch enforces the manifest from Alfred's side too: only declared
task types are sent, and every ``ok`` response is validated against the
agent's output schema before anything else sees it.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import jsonschema
from pydantic import ValidationError

from alfred_agent.protocol import TaskContext, TaskRequest, TaskResponse, TaskStatus

log = logging.getLogger("alfred.registry")


class DispatchError(RuntimeError):
    """Raised when a task cannot be sent or the response is unacceptable."""


@dataclass
class AgentInfo:
    """What Alfred knows about one agent, plus live health state."""

    name: str
    description: str
    task_types: list[str]
    url: str
    model_tier: str
    output_schema: dict[str, Any]
    egress: list[str]
    proposed_actions: list[str]
    schedule: list[dict[str, Any]]
    escalation_allowed: bool = False
    payload_schema: dict[str, Any] | None = None
    owner_context: list[str] = field(default_factory=lambda: ["address_as", "timezone"])
    #: The manifest's daily model-spend cap in USD; 0 means no per-agent dollar cap
    #: (agents with model_tier none can't call the model at all).
    budget_usd_per_day: float = 0.0
    healthy: bool | None = None
    last_seen: float | None = None
    last_error: str | None = None
    paused: bool = False
    _validator: jsonschema.Draft202012Validator | None = field(default=None, repr=False)

    def validator(self) -> jsonschema.Draft202012Validator:
        """Cached validator for this agent's output schema."""
        if self._validator is None:
            self._validator = jsonschema.Draft202012Validator(self.output_schema)
        return self._validator

    def public(self) -> dict[str, Any]:
        """A JSON-safe summary with no secrets, for the API and status page."""
        return {
            "name": self.name, "description": self.description, "task_types": self.task_types,
            "model_tier": self.model_tier, "egress": self.egress, "healthy": self.healthy,
            "last_seen": self.last_seen, "last_error": self.last_error, "paused": self.paused,
        }


class AgentRegistry:
    """Loads the generated registry and talks to agents.

    Args:
        runtime_dir: Folder containing ``registry.json`` and ``tokens.json``.
        timeout: Per-request timeout for agent calls, in seconds.
        transport: Optional httpx transport (tests inject a mock here).
    """

    def __init__(self, runtime_dir: Path, timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._dir = runtime_dir
        self._timeout = timeout
        self._transport = transport
        self.agents: dict[str, AgentInfo] = {}
        self._task_secrets: dict[str, str] = {}
        self._gateway_tokens: dict[str, str] = {}
        self.agent_subnet_pool: str | None = None

    # ------------------------------------------------------------------ load
    def load(self) -> None:
        """(Re)load registry and tokens. Keeps health/pause state of known agents.

        Raises:
            FileNotFoundError / ValueError: If the generated files are missing or malformed.
        """
        reg = json.loads((self._dir / "registry.json").read_text(encoding="utf-8"))
        tokens = json.loads((self._dir / "tokens.json").read_text(encoding="utf-8"))
        if not isinstance(reg, dict) or not isinstance(reg.get("agents"), list):
            raise ValueError("registry.json: expected {'agents': [...]}")

        new: dict[str, AgentInfo] = {}
        for a in reg["agents"]:
            name = a["name"]
            old = self.agents.get(name)
            info = AgentInfo(
                name=name, description=a["description"], task_types=list(a["task_types"]),
                url=a["url"], model_tier=a["model_tier"], output_schema=a["output_schema"],
                egress=list(a.get("egress", [])), proposed_actions=list(a.get("proposed_actions", [])),
                schedule=list(a.get("schedule", [])), escalation_allowed=bool(a.get("escalation_allowed")),
                payload_schema=a.get("payload_schema"),
                owner_context=list(a.get("owner_context", ["address_as", "timezone"])),
                budget_usd_per_day=max(0.0, float(a.get("budget_usd_per_day") or 0.0)),
            )
            if old is not None:
                info.healthy, info.last_seen, info.last_error, info.paused = (
                    old.healthy, old.last_seen, old.last_error, old.paused)
            else:
                log.info("discovered agent", extra={"agent": name, "task_types": info.task_types})
            new[name] = info

        self.agents = new
        self.agent_subnet_pool = reg.get("agent_subnet_pool")
        self._task_secrets = {n: t["task_secret"] for n, t in tokens.items() if n in new}
        # Empty tokens are dropped so they can never authenticate anyone.
        self._gateway_tokens = {n: t["gateway_token"] for n, t in tokens.items() if n in new and t.get("gateway_token")}

    # ---------------------------------------------------------------- tokens
    def agent_for_gateway_token(self, token: str) -> str | None:
        """Return the agent owning ``token``, comparing every token in constant time.

        Security: every stored token is compared (no early exit) with
        :func:`hmac.compare_digest`, and an empty token never matches.
        """
        if not token:
            return None
        match = None
        for name, expected in self._gateway_tokens.items():
            if hmac.compare_digest(token.encode(), expected.encode()):
                match = name
        return match

    # ---------------------------------------------------------------- health
    async def refresh_health(self) -> None:
        """Poll ``GET /health`` on every agent, concurrently, and record the result.

        Concurrent so one hung agent (5 s timeout) doesn't delay the others' status.
        """
        async with httpx.AsyncClient(timeout=5.0, trust_env=False, transport=self._transport) as client:
            await asyncio.gather(*(self._check_one(client, info) for info in list(self.agents.values())))

    @staticmethod
    async def _check_one(client: httpx.AsyncClient, info: AgentInfo) -> None:
        """Poll one agent's ``/health``; never raises (failures mark it unhealthy)."""
        try:
            r = await client.get(f"{info.url}/health")
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body, dict) and body.get("agent") == info.name
            if ok and info.healthy is not True:
                log.info("agent healthy", extra={"agent": info.name})
            info.healthy, info.last_error = ok, None if ok else f"HTTP {r.status_code}"
            if ok:
                info.last_seen = time.time()
        except (httpx.HTTPError, ValueError) as exc:
            if info.healthy is not False:
                log.warning("agent unreachable", extra={"agent": info.name, "error": type(exc).__name__})
            info.healthy, info.last_error = False, type(exc).__name__

    # -------------------------------------------------------------- dispatch
    async def dispatch(
        self,
        name: str,
        task_type: str,
        payload: dict[str, Any] | None = None,
        context: TaskContext | None = None,
    ) -> TaskResponse:
        """Send one task to agent ``name`` and return its validated response.

        Raises:
            DispatchError: Unknown/paused agent, undeclared task type, transport
                failure, malformed response, or a result that fails the schema.
        """
        info = self.agents.get(name)
        if info is None:
            raise DispatchError(f"unknown agent {name!r}")
        if info.paused:
            raise DispatchError(f"agent {name!r} is paused")
        if task_type not in info.task_types:
            raise DispatchError(f"agent {name!r} does not accept task type {task_type!r}")

        req = TaskRequest(task_id=uuid.uuid4().hex, type=task_type, payload=payload or {},
                          context=context or TaskContext())
        secret = self._task_secrets.get(name)
        if not secret:
            # registry.json lists the agent but tokens.json has no secret: regenerate with gen_compose.
            raise DispatchError(f"agent {name!r} has no task secret")
        headers = {"Authorization": f"Bearer {secret}"}
        async with httpx.AsyncClient(timeout=self._timeout, trust_env=False, transport=self._transport) as client:
            try:
                r = await client.post(f"{info.url}/task", json=req.model_dump(), headers=headers)
            except httpx.HTTPError as exc:
                raise DispatchError(f"agent {name!r} unreachable: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise DispatchError(f"agent {name!r} returned HTTP {r.status_code}")
        try:
            resp = TaskResponse.model_validate(r.json())
        except (ValidationError, ValueError) as exc:
            raise DispatchError(f"agent {name!r} sent a malformed response") from exc
        if resp.task_id != req.task_id:
            raise DispatchError(f"agent {name!r} answered a different task")
        if resp.status == TaskStatus.OK:
            errors = list(info.validator().iter_errors(resp.result))
            if errors:
                raise DispatchError(f"agent {name!r} result failed its output schema")
        if resp.proposed_action and resp.proposed_action.action not in info.proposed_actions:
            raise DispatchError(f"agent {name!r} proposed an action outside its manifest")
        log.info("task done", extra={"agent": name, "type": task_type, "task_id": req.task_id,
                                     "status": resp.status.value})
        return resp
