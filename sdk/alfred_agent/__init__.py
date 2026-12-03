"""alfred_agent: the shared library every Alfred agent is built on.

Agents stay small: they declare tools and task handlers, and the SDK handles
the HTTP server, authentication, manifest enforcement, output validation, model
calls through Alfred's gateway, and structured logging.

Typical agent ``app/main.py``::

    from alfred_agent import Agent, TaskRequest, TaskResult, setup_logging

    setup_logging("agent-weather")
    agent = Agent.from_env()

    @agent.tool("get_forecast", description="...")
    def get_forecast(...): ...

    @agent.task("forecast")
    async def forecast(req: TaskRequest) -> TaskResult: ...

    app = agent.app
"""

from .agent import Agent
from .gateway import GatewayClient, GatewayError
from .logs import redact, setup_logging
from .manifest import Manifest, ManifestError, load_manifest
from .protocol import ProposedAction, TaskContext, TaskRequest, TaskResponse, TaskResult, TaskStatus
from .tools import ToolNotAllowedError, ToolRegistry

__all__ = [
    "Agent", "GatewayClient", "GatewayError", "Manifest", "ManifestError", "ProposedAction",
    "TaskContext", "TaskRequest", "TaskResponse", "TaskResult", "TaskStatus", "ToolNotAllowedError",
    "ToolRegistry", "load_manifest", "redact", "setup_logging",
]
