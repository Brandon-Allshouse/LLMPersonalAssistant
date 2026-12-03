"""Alfred's conversation loop: understand the owner, call agents, reply in persona.

Flow for one owner message:

1. Build a request with Alfred's persona (``orchestrator/skill.md``, kept
   byte-stable so it stays in the prompt cache), one tool per enabled agent
   (generated from the registry), a few recent chat turns, and the new message
   prefixed with the current local time (volatile data goes last).
2. Call the model through the gateway (as caller ``alfred``, router tier).
3. For each ``agent_<name>`` tool call, dispatch the task to that agent and
   return its validated result as a tool result. Repeat, up to a small limit.
4. Return the final text and store both turns as short-term history.

Agents only ever see the task Alfred builds; they never see the chat.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from typing import Any
from zoneinfo import ZoneInfo

from alfred_agent.protocol import TaskContext

from .agent_registry import AgentRegistry, DispatchError
from .audit import AuditLog
from .costs import BudgetExceeded
from .db import Database
from .llm_gateway import GatewayUnavailable, LLMGateway
from .reminders import ReminderStore, describe

log = logging.getLogger("alfred.router")

MAX_MODEL_ROUNDS = 4
MAX_INPUT_CHARS = 4000
TOOL_PREFIX = "agent_"

# Alfred's own tools: they act on his own database, so no agent (and no extra
# model call) is involved. Kept after agent tools and byte-stable for caching.
BUILTIN_TOOLS = [
    {"name": "list_reminders", "description": "List the owner's upcoming reminders (id, text, due time, repeat).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "cancel_reminder", "description": "Cancel one upcoming reminder by its id (from list_reminders).",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]


def render_persona(template: str, owner: dict[str, Any]) -> str:
    """Fill ``{owner_name}`` / ``{address_as}`` in skill.md (plain replace, no format())."""
    return (template.replace("{owner_name}", str(owner.get("owner_name", "the owner")))
            .replace("{address_as}", str(owner.get("address_as", "Sir"))))


class Alfred:
    """The orchestrator's conversational core.

    Args:
        gateway: LLM gateway.
        registry: Agent registry (discovery + dispatch).
        db: Database (chat history).
        audit: Audit log.
        owner: Parsed ``config/owner.yaml``.
        persona_template: Contents of ``orchestrator/skill.md``.
        tier: Model tier for routing and replies (``router_tier`` in models.yaml).
        history_turns: How many recent messages to include as context.
        history_window_s: Ignore history older than this.
        reminders: Reminder store; enables storing parsed reminders and the
            list/cancel built-in tools.
    """

    def __init__(self, gateway: LLMGateway, registry: AgentRegistry, db: Database, audit: AuditLog,
                 owner: dict[str, Any], persona_template: str, tier: str = "small",
                 history_turns: int = 6, history_window_s: int = 3 * 3600,
                 reminders: ReminderStore | None = None) -> None:
        self.reminders = reminders
        self._gateway = gateway
        self._registry = registry
        self._db = db
        self._audit = audit
        self.owner = owner
        self._system = render_persona(persona_template, owner)
        self._tier = tier
        self._history_turns = history_turns
        self._history_window_s = history_window_s
        self._tz = ZoneInfo(owner.get("timezone", "UTC"))

    @property
    def address(self) -> str:
        """How to address the owner."""
        return str(self.owner.get("address_as", "Sir"))

    # ------------------------------------------------------------------ tools
    def tools(self) -> list[dict[str, Any]]:
        """One tool per healthy-or-unknown, unpaused agent, in stable (sorted) order."""
        out = []
        for name in sorted(self._registry.agents):
            info = self._registry.agents[name]
            if info.paused or info.healthy is False:
                continue
            out.append({
                "name": f"{TOOL_PREFIX}{name}",
                "description": info.description,
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "task_type": {"type": "string", "enum": list(info.task_types)},
                        "payload": info.payload_schema or {"type": "object",
                                                           "description": "Details the agent needs for this task."},
                    },
                    "required": ["task_type"],
                },
            })
        if self.reminders is not None:
            out.extend(BUILTIN_TOOLS)
        return out

    @property
    def timezone(self) -> str:
        """Owner's timezone name."""
        return str(self.owner.get("timezone", "UTC"))

    def task_context(self) -> TaskContext:
        """What agents get: minimal owner facts, plus the current local time."""
        keep = ("address_as", "timezone", "location", "units")
        now = dt.datetime.now(self._tz).isoformat(timespec="minutes")
        return TaskContext(owner={k: self.owner[k] for k in keep if k in self.owner},
                           upstream={"now": now, "timezone": self.timezone})

    def _builtin(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run one of Alfred's own tools."""
        assert self.reminders is not None
        if name == "list_reminders":
            items = [describe(r) for r in self.reminders.upcoming()]
            return json.dumps({"reminders": items or "none"}, ensure_ascii=False), False
        rid = args.get("id")
        if not isinstance(rid, int):
            return "id must be an integer from list_reminders.", True
        ok = self.reminders.cancel(rid)
        self._audit.record("reminder_cancelled" if ok else "reminder_cancel_failed", "owner", id=rid)
        return json.dumps({"cancelled": ok, "id": rid}), not ok

    def _store_reminder(self, result: dict[str, Any]) -> dict[str, Any]:
        """Persist a parsed reminder; returns facts for the tool result."""
        assert self.reminders is not None
        rem = self.reminders.add(result["text"], result["due_at"], self.timezone, result.get("repeat", "none"),
                                 int(result.get("lead_time_min", 0)))
        self._audit.record("reminder_created", "owner", id=rem.id, repeat=rem.repeat)
        return {"stored": True, "id": rem.id, "due": rem.local_due().strftime("%A %d %B, %H:%M")}

    async def _run_tool(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Dispatch one tool call; return (tool_result text, is_error)."""
        if self.reminders is not None and name in {t["name"] for t in BUILTIN_TOOLS}:
            return self._builtin(name, args)
        if not name.startswith(TOOL_PREFIX):
            return "Unknown tool.", True
        agent = name[len(TOOL_PREFIX):]
        task_type = args.get("task_type")
        payload = args.get("payload") or {}
        if not isinstance(task_type, str) or not isinstance(payload, dict):
            return "task_type must be a string and payload an object.", True
        try:
            resp = await self._registry.dispatch(agent, task_type, payload, self.task_context())
        except DispatchError as exc:
            self._audit.record("task_failed", agent, type=task_type, error=str(exc))
            return f"The {agent} agent could not do that: {exc}", True
        self._audit.record("task", agent, type=task_type, status=resp.status.value)
        body = {"status": resp.status.value, "result": resp.result, "speakable": resp.speakable,
                "confidence": resp.confidence}
        if resp.proposed_action:
            body["proposed_action"] = resp.proposed_action.model_dump()
        if agent == "reminders" and task_type == "parse" and resp.status.value == "ok" and self.reminders:
            try:
                body["alfred"] = self._store_reminder(resp.result)
            except ValueError as exc:
                return f"The reminder could not be saved: {exc}", True
        return json.dumps(body, ensure_ascii=False), False

    # ---------------------------------------------------------------- history
    def _history(self) -> list[dict[str, Any]]:
        since = time.time() - self._history_window_s
        rows = self._db.query("SELECT role, content FROM chat WHERE ts >= ? ORDER BY id DESC LIMIT ?",
                              (since, self._history_turns))
        msgs = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        return msgs

    def _remember(self, role: str, content: str) -> None:
        self._db.execute("INSERT INTO chat(ts, role, content) VALUES (?, ?, ?)", (time.time(), role, content[:4200]))
        # Keep the table small: history beyond a day is never used.
        self._db.execute("DELETE FROM chat WHERE ts < ?", (time.time() - 86400,))

    # ------------------------------------------------------------------- main
    async def handle(self, text: str, channel: str = "discord_text") -> str:
        """Answer one owner message. Never raises; failures become polite replies."""
        text = text.strip()[:MAX_INPUT_CHARS]
        if not text:
            return f"Yes, {self.address}?"
        now = dt.datetime.now(self._tz).strftime("%A %d %B %Y, %H:%M %Z")
        # Stored in history exactly as sent, so the next turn's prefix matches the cache.
        stamped = f"[{now} · via {channel}]\n{text}"
        messages: list[dict[str, Any]] = [*self._history(), {"role": "user", "content": stamped}]
        tools = self.tools()
        reply = ""
        try:
            for _ in range(MAX_MODEL_ROUNDS):
                res = await self._gateway.complete("alfred", tier=self._tier, system=self._system,
                                                   messages=messages, tools=tools or None)
                calls = [b for b in res.content if b.get("type") == "tool_use"]
                if res.stop_reason != "tool_use" or not calls:
                    reply = res.text.strip()
                    break
                messages.append({"role": "assistant", "content": res.content})
                results = []
                for call in calls:
                    out, is_error = await self._run_tool(call["name"], call.get("input") or {})
                    results.append({"type": "tool_result", "tool_use_id": call["id"], "content": out,
                                    "is_error": is_error})
                messages.append({"role": "user", "content": results})
            else:
                reply = f"I'm going round in circles on that one, {self.address}. Could you put it another way?"
        except BudgetExceeded:
            reply = (f"I'm afraid I've reached today's allowance for thinking, {self.address}. "
                     "Simple commands still work; the rest resumes when the budget resets.")
        except GatewayUnavailable:
            reply = (f"I can't reach my reasoning faculties at the moment, {self.address}. "
                     "I'll be myself again shortly.")
        except Exception:  # noqa: BLE001 - the owner gets a polite reply, details go to the log
            log.exception("alfred failed to handle message")
            reply = f"Something went awry on my end, {self.address}. I've noted it in the log."

        if not reply:
            reply = f"I'm not sure what to say to that, {self.address}."
        self._remember("user", stamped)
        self._remember("assistant", reply)
        return reply
