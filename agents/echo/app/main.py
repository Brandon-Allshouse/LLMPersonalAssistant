"""echo agent: a diagnostic agent that returns its input unchanged.

Exists to prove the framework end to end (spec Phase 1): discovery by Alfred,
authenticated dispatch, tool registration against the manifest, and output
schema validation. It makes no model calls.
"""

from __future__ import annotations

from alfred_agent import Agent, TaskRequest, TaskResult, TaskStatus, setup_logging

MAX_LEN = 2000

setup_logging("agent-echo")
agent = Agent.from_env()


@agent.tool("echo_text", description="Return the given text unchanged.",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                          "required": ["text"]})
def echo_text(text: str) -> str:
    """Return ``text`` unchanged."""
    return text


@agent.task("echo")
async def echo(req: TaskRequest) -> TaskResult:
    """Echo ``payload.text``; ask for clarification if it is missing or too long."""
    text = req.payload.get("text")
    if not isinstance(text, str) or not text or len(text) > MAX_LEN:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION,
                          result={"question": f"What text should I echo (1-{MAX_LEN} characters)?"},
                          confidence=1.0)
    out = await agent.tools.call("echo_text", {"text": text})
    return TaskResult(result={"text": out, "length": len(out)}, speakable=out, confidence=1.0)


app = agent.app
