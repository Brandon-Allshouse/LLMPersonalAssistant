"""The :class:`Agent` object every agent builds on.

It loads the manifest and ``skill.md``, owns the tool registry, and serves the
two HTTP endpoints Alfred uses (spec section 7.5):

* ``GET /health``: liveness, no secrets.
* ``POST /task``: run one task. Requires Alfred's per-agent task secret.

Boundaries enforced here (not just in the prompt):

* task types not listed in the manifest return ``out_of_scope``;
* a ``payload`` whose fields break the manifest's ``payload_schema`` (wrong
  type, value outside an enum or limit) is rejected with
  ``needs_clarification`` before any handler code runs;
* tools not listed in the manifest cannot be registered;
* ``result`` must satisfy the agent's output schema, else ``error``;
* a proposed action must be listed in ``proposed_actions``, else ``error``.
"""

from __future__ import annotations

import hmac
import inspect
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

import jsonschema
from fastapi import Depends, FastAPI, Header, HTTPException

from .gateway import GatewayClient
from .manifest import Manifest, ManifestError, load_manifest
from .protocol import TaskRequest, TaskResponse, TaskResult, TaskStatus
from .tools import ToolRegistry

log = logging.getLogger("alfred_agent")

TaskHandler = Callable[[TaskRequest], "TaskResult | Awaitable[TaskResult]"]


def payload_errors(validator: jsonschema.Draft202012Validator, payload: dict[str, Any]) -> list[str]:
    """Names of payload fields that break the manifest's ``payload_schema``.

    Types, enums, lengths and ranges are enforced. ``required`` is not: the
    router (a model) sometimes names a field differently, and every handler
    already asks for clarification when something it needs is missing.

    Args:
        validator: Validator for the manifest's ``payload_schema``.
        payload: The task payload from Alfred.

    Returns:
        Sorted, de-duplicated field paths (e.g. ``["day"]``); empty if valid.
    """
    return sorted({"/".join(map(str, e.path)) or "payload"
                   for e in validator.iter_errors(payload) if e.validator != "required"})


class Agent:
    """One agent: manifest, skill prompt, tools, task handlers and HTTP app.

    Args:
        agent_dir: Folder with ``agent.yaml``, ``skill.md`` and the output schema.
        name: Expected agent name (must match the manifest).
        task_secret: Shared secret Alfred presents on ``POST /task``.
        gateway_url: LLM gateway base URL.
        gateway_token: This agent's gateway token.

    Raises:
        ManifestError: If the manifest is invalid or names another agent.
        ValueError: If ``task_secret`` is empty (an agent must never run open).
    """

    def __init__(
        self,
        agent_dir: str | Path,
        *,
        name: str,
        task_secret: str,
        gateway_url: str = "http://alfred:8200",
        gateway_token: str = "",
    ) -> None:
        if not task_secret:
            raise ValueError("task secret is empty; refusing to start an unauthenticated agent")
        self.dir = Path(agent_dir)
        self.manifest: Manifest = load_manifest(self.dir, expected_name=name)
        self.skill: str = (self.dir / "skill.md").read_text(encoding="utf-8")
        self.tools = ToolRegistry(self.manifest.tools)
        self.gateway = GatewayClient(gateway_url, gateway_token, self.manifest.name)
        self._task_secret = task_secret.encode()
        self._handlers: dict[str, TaskHandler] = {}
        self._output_validator = jsonschema.Draft202012Validator(self.manifest.output_schema)
        self._payload_validator = (jsonschema.Draft202012Validator(self.manifest.payload_schema)
                                   if self.manifest.payload_schema else None)
        self._app: FastAPI | None = None

    @classmethod
    def from_env(cls) -> "Agent":
        """Build an agent from the container environment set by ``gen_compose.py``.

        Reads ``AGENT_DIR`` (default ``/agent``), ``AGENT_NAME``,
        ``ALFRED_TASK_SECRET``, ``ALFRED_GATEWAY_URL`` and ``ALFRED_GATEWAY_TOKEN``.
        """
        return cls(
            os.environ.get("AGENT_DIR", "/agent"),
            name=os.environ["AGENT_NAME"],
            task_secret=os.environ.get("ALFRED_TASK_SECRET", ""),
            gateway_url=os.environ.get("ALFRED_GATEWAY_URL", "http://alfred:8200"),
            gateway_token=os.environ.get("ALFRED_GATEWAY_TOKEN", ""),
        )

    # ------------------------------------------------------------ registration
    def tool(
        self, name: str, *, description: str, input_schema: dict[str, Any] | None = None
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator registering a tool. Fails at import time if not in the manifest."""

        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.tools.register(name, fn, description=description, input_schema=input_schema)
            return fn

        return deco

    def task(self, *task_types: str) -> Callable[[TaskHandler], TaskHandler]:
        """Decorator registering a handler for one or more manifest task types.

        Raises:
            ManifestError: If a task type is not declared in the manifest.
        """
        undeclared = set(task_types) - set(self.manifest.task_types)
        if undeclared:
            raise ManifestError(f"task types {sorted(undeclared)} are not declared in agent.yaml")

        def deco(fn: TaskHandler) -> TaskHandler:
            for t in task_types:
                self._handlers[t] = fn
            return fn

        return deco

    # --------------------------------------------------------------- execution
    async def run_task(self, req: TaskRequest) -> TaskResponse:
        """Run ``req`` through its handler and enforce the manifest on the result.

        Args:
            req: An authenticated, pydantic-validated task request.

        Returns:
            The :class:`TaskResponse` to send to Alfred. Never raises: handler
            failures become ``status: error`` with a generic message, so no
            internals (paths, server replies, secrets) leave the container.
        """
        handler = self._handlers.get(req.type)
        if req.type not in self.manifest.task_types or handler is None:
            log.info("out of scope task", extra={"task_id": req.task_id, "type": req.type})
            return TaskResponse(task_id=req.task_id, status=TaskStatus.OUT_OF_SCOPE)

        if self._payload_validator is not None:
            # Reject a malformed payload at the boundary (CLAUDE.md: validate every
            # external input). The reply names only the offending fields, never
            # the values received.
            bad = payload_errors(self._payload_validator, req.payload)
            if bad:
                log.warning("payload failed payload_schema",
                            extra={"task_id": req.task_id, "type": req.type, "fields": bad[:5]})
                return TaskResponse(task_id=req.task_id, status=TaskStatus.NEEDS_CLARIFICATION,
                                    result={"question": f"The request had an invalid "
                                                        f"{', '.join(bad[:5])}."},
                                    confidence=1.0)

        try:
            out = handler(req)
            if inspect.isawaitable(out):
                out = await out
            if not isinstance(out, TaskResult):
                raise TypeError("task handler must return TaskResult")
        except Exception:  # noqa: BLE001 - never leak internals to the caller
            log.exception("task handler failed", extra={"task_id": req.task_id, "type": req.type})
            return TaskResponse(task_id=req.task_id, status=TaskStatus.ERROR,
                                result={"error": "internal error"}, confidence=0.0)

        if out.status == TaskStatus.OK:
            errors = list(self._output_validator.iter_errors(out.result))
            if errors:
                log.error("result failed output schema",
                          extra={"task_id": req.task_id, "errors": [e.message for e in errors][:5]})
                return TaskResponse(task_id=req.task_id, status=TaskStatus.ERROR,
                                    result={"error": "result did not match output schema"}, confidence=0.0)

        if out.proposed_action is not None and out.proposed_action.action not in self.manifest.proposed_actions:
            log.error("proposed action not allowed by manifest",
                      extra={"task_id": req.task_id, "action": out.proposed_action.action})
            return TaskResponse(task_id=req.task_id, status=TaskStatus.ERROR,
                                result={"error": "proposed action not permitted"}, confidence=0.0)

        return TaskResponse(task_id=req.task_id, **out.model_dump())

    def _check_auth(self, authorization: str | None = Header(default=None)) -> None:
        """Constant-time check of ``Authorization: Bearer <task secret>``.

        Used as a FastAPI dependency so it runs *before* the body is parsed:
        unauthenticated callers get 401 and learn nothing about the schema.
        """
        prefix = "Bearer "
        if not authorization or not authorization.startswith(prefix):
            raise HTTPException(status_code=401, detail="unauthorized")
        if not hmac.compare_digest(authorization[len(prefix):].encode(), self._task_secret):
            raise HTTPException(status_code=401, detail="unauthorized")

    @property
    def app(self) -> FastAPI:
        """The FastAPI app serving ``/health`` and ``/task`` (built once)."""
        if self._app is not None:
            return self._app
        app = FastAPI(title=f"alfred-agent-{self.manifest.name}", docs_url=None, redoc_url=None,
                      openapi_url=None)

        @app.get("/health")
        async def health() -> dict[str, Any]:
            return {"status": "ok", "agent": self.manifest.name, "version": self.manifest.version}

        @app.post("/task", response_model=TaskResponse, dependencies=[Depends(self._check_auth)])
        async def task(req: TaskRequest) -> TaskResponse:
            return await self.run_task(req)

        self._app = app
        return app
