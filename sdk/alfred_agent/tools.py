"""Tool registry with a hard manifest allowlist.

An agent's ``skill.md`` says which tools it may use, but a prompt can be
ignored. This registry is the code-level enforcement: a tool whose name is not
in the manifest's ``tools`` list cannot be registered (the agent fails to
start), and a model-issued call to an unregistered tool is refused and logged.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable

log = logging.getLogger("alfred_agent.tools")


class ToolNotAllowedError(PermissionError):
    """Raised when registering or calling a tool the manifest does not list."""


@dataclass(frozen=True)
class Tool:
    """A registered tool: its name, description, JSON input schema and function."""

    name: str
    description: str
    input_schema: dict[str, Any]
    fn: Callable[..., Any]


class ToolRegistry:
    """Holds the tools an agent may call, restricted to ``allowed`` names.

    Args:
        allowed: Tool names from the manifest. Nothing else can be registered.
    """

    def __init__(self, allowed: tuple[str, ...] | list[str]) -> None:
        self._allowed = frozenset(allowed)
        self._tools: dict[str, Tool] = {}

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        description: str,
        input_schema: dict[str, Any] | None = None,
    ) -> Tool:
        """Register ``fn`` as tool ``name``.

        Raises:
            ToolNotAllowedError: If ``name`` is not in the manifest's tools.
            ValueError: If ``name`` is already registered.
        """
        if name not in self._allowed:
            log.error("refused to register tool not in manifest", extra={"tool": name})
            raise ToolNotAllowedError(f"tool {name!r} is not listed in agent.yaml 'tools'")
        if name in self._tools:
            raise ValueError(f"tool {name!r} registered twice")
        tool = Tool(name, description, input_schema or {"type": "object"}, fn)
        self._tools[name] = tool
        return tool

    def get(self, name: str) -> Tool:
        """Return the registered tool ``name``.

        Raises:
            ToolNotAllowedError: If it is not registered (e.g. a model asked
                for a tool that does not exist or is not permitted).
        """
        tool = self._tools.get(name)
        if tool is None:
            log.warning("rejected call to unregistered tool", extra={"tool": name})
            raise ToolNotAllowedError(f"tool {name!r} is not registered")
        return tool

    async def call(self, name: str, args: dict[str, Any]) -> Any:
        """Run tool ``name`` with keyword ``args``; supports sync and async tools."""
        tool = self.get(name)
        log.info("tool call", extra={"tool": name})
        result = tool.fn(**args)
        if inspect.isawaitable(result):
            result = await result
        return result

    @property
    def names(self) -> list[str]:
        """Names of the registered tools."""
        return sorted(self._tools)

    def definitions(self) -> list[dict[str, Any]]:
        """Tool definitions in the shape the LLM gateway expects."""
        return [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in self._tools.values()
        ]
