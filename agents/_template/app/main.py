"""__AGENT_NAME__ agent: entry point served by uvicorn as ``app.main:app``.

Register tools with ``@agent.tool`` (each must be listed in ``agent.yaml``) and
task handlers with ``@agent.task``. Return a ``TaskResult``; the SDK validates
it against ``schema.json`` before it leaves the container.
"""

from __future__ import annotations

from alfred_agent import Agent, TaskRequest, TaskResult, setup_logging

setup_logging("agent-__AGENT_NAME__")
agent = Agent.from_env()


@agent.task("example")
async def example(req: TaskRequest) -> TaskResult:
    """Placeholder handler. Replace with the agent's real work."""
    return TaskResult(result={"message": "not implemented yet"}, speakable="Not implemented yet.",
                      confidence=1.0)


app = agent.app
