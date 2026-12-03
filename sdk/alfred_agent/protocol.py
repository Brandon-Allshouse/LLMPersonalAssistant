"""Wire format between Alfred and agents (spec section 7.5).

Both sides import these models, so a request or response that does not match
is rejected at the boundary instead of travelling further into the system.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class TaskStatus(str, Enum):
    """Outcome of a task, as reported by the agent."""

    OK = "ok"
    ERROR = "error"
    OUT_OF_SCOPE = "out_of_scope"
    NEEDS_CLARIFICATION = "needs_clarification"
    PROPOSES_ACTION = "proposes_action"


class TaskContext(BaseModel):
    """Context Alfred chooses to share with an agent for one task.

    ``owner`` holds relevant owner preferences; ``upstream`` holds data Alfred
    collected from *other* agents (agents never contact each other directly).
    """

    model_config = ConfigDict(extra="forbid")

    owner: dict[str, Any] = Field(default_factory=dict)
    upstream: dict[str, Any] = Field(default_factory=dict)


class TaskRequest(BaseModel):
    """``POST /task`` body sent by Alfred."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    type: str = Field(min_length=1, max_length=41, pattern=r"^[a-z][a-z0-9_]*$")
    payload: dict[str, Any] = Field(default_factory=dict)
    context: TaskContext = Field(default_factory=TaskContext)


class ProposedAction(BaseModel):
    """An action the agent suggests; Alfred runs it only after owner approval."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=41)
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=500)


class TaskResponse(BaseModel):
    """Response returned by an agent for a :class:`TaskRequest`."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    status: TaskStatus
    result: dict[str, Any] = Field(default_factory=dict)
    speakable: str = Field(default="", max_length=2000)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    proposed_action: ProposedAction | None = None


class TaskResult(BaseModel):
    """What an agent's task handler returns; the SDK wraps it in a TaskResponse."""

    model_config = ConfigDict(extra="forbid")

    status: TaskStatus = TaskStatus.OK
    result: dict[str, Any] = Field(default_factory=dict)
    speakable: str = Field(default="", max_length=2000)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    proposed_action: ProposedAction | None = None
