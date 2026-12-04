"""Alfred's conversation loop: understand the owner, call agents, reply in persona.

Flow for one owner message:

1. Build a request with Alfred's persona (``orchestrator/skill.md``, kept
   byte-stable so it stays in the prompt cache), one tool per enabled agent
   (from the registry) plus Alfred's built-in tools, a few recent chat turns,
   and the new message prefixed with the current local time (volatile data last).
2. Call the model through the gateway (caller ``alfred``, router tier).
3. Run each tool call: agent tools dispatch a task (the agent only sees the
   owner facts its manifest's ``owner_context`` allows); built-in tools act on
   Alfred's own data (reminders, preferences, shopping list). Repeat, bounded.
4. Return the reply text plus any **cards**: things rendered by code rather
   than retyped by the model (a recipe, an approval request). This keeps
   output tokens, and cost, low.

Agents never see the chat, and never act: proposed actions become approval cards.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from alfred_agent.protocol import TaskContext, TaskResponse

from .actions import ActionError
from .agent_registry import AgentRegistry, DispatchError
from .approvals import Approvals
from .briefing import BriefingError
from .audit import AuditLog
from .costs import BudgetExceeded
from .db import Database
from .inbox import InboxStore, alert_text
from .llm_gateway import GatewayUnavailable, LLMGateway
from .memory import PreferenceStore
from .reminders import ReminderStore, describe
from .shopping import SECTIONS, ShoppingList, render_recipe

log = logging.getLogger("alfred.router")

MAX_MODEL_ROUNDS = 5
MAX_INPUT_CHARS = 4000
TOOL_PREFIX = "agent_"
DEFAULT_OWNER_CONTEXT = ["address_as", "timezone"]

# Alfred's own tools, grouped by the service they need. Definitions are
# constants so the tool list stays byte-stable (prompt caching).
_REMINDER_TOOLS = [
    {"name": "list_reminders", "description": "List the owner's upcoming reminders (id, text, due time, repeat).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "cancel_reminder", "description": "Cancel one upcoming reminder by its id (from list_reminders).",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]
_PREFERENCE_TOOLS = [
    {"name": "remember_preference",
     "description": "Remember a lasting preference the owner states, e.g. 'I don't eat mushrooms' -> text "
                    "'no mushrooms', category food. Use for food likes/dislikes, allergies, diets.",
     "input_schema": {"type": "object", "required": ["text", "category"], "properties": {
         "text": {"type": "string"}, "category": {"type": "string", "enum": ["food", "general"]}}}},
    {"name": "list_preferences", "description": "List remembered preferences with their ids.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "forget_preference", "description": "Forget one remembered preference by id.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]
_EMAIL_TOOLS = [
    {"name": "email_digest",
     "description": "Summaries of email already checked (no new fetch): urgent, needs_reply, packages, bills, fyi. "
                    "Use for 'any important email?'. To look for brand-new mail, use the email agent's check task; "
                    "to find mail from a sender or about a subject, its search task.",
     "input_schema": {"type": "object", "properties": {"hours": {"type": "integer", "description": "Default 24."}}}},
]
_BRIEFING_TOOLS = [
    {"name": "daily_briefing",
     "description": "The owner's full daily briefing (weather, schedule, reminders, email, packages, bills, headlines, "
                    "plan). Use for 'what does my day look like?' and similar. Shown to the owner automatically.",
     "input_schema": {"type": "object", "properties": {}}},
]
# "Good morning", "Morning, Alfred", "Brief me", "briefing please": answered without a router model call.
BRIEFING_TRIGGER = re.compile(r"^\s*(good\s+morning|morning|brief\s+me|(my\s+|daily\s+|the\s+)?briefing)"
                              r"(\s*,?\s*alfred)?(\s+please)?\s*[.!?]*\s*$", re.I)
_SHOPPING_TOOLS = [
    {"name": "shopping_list_add", "description": "Add items to the shopping list. Same item + unit merges.",
     "input_schema": {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
         "type": "object", "required": ["name"], "properties": {
             "name": {"type": "string"}, "quantity": {"type": "number"}, "unit": {"type": "string"},
             "section": {"type": "string", "enum": SECTIONS}}}}}}},
    {"name": "shopping_list_remove", "description": "Remove items from the shopping list by name.",
     "input_schema": {"type": "object", "required": ["names"],
                      "properties": {"names": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "shopping_list_show", "description": "Show the shopping list grouped by store section.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "shopping_list_clear", "description": "Empty the whole shopping list (only when explicitly asked).",
     "input_schema": {"type": "object", "properties": {}}},
]


def _is_int(value: Any) -> bool:
    """True for a real integer from tool input (``bool`` is an ``int`` subclass, so it is excluded)."""
    return isinstance(value, int) and not isinstance(value, bool)


def render_persona(template: str, owner: dict[str, Any]) -> str:
    """Fill ``{owner_name}`` / ``{address_as}`` in skill.md (plain replace, no format())."""
    return (template.replace("{owner_name}", str(owner.get("owner_name", "the owner")))
            .replace("{address_as}", str(owner.get("address_as", "Sir"))))


@dataclass
class Card:
    """Something shown to the owner by code, alongside Alfred's words.

    kind ``recipe``: ``ref`` is a saved recipe id (add-to-list buttons).
    kind ``approval``: ``ref`` is an approval id (✅/❌ buttons).
    kind ``briefing``: the briefing text (no buttons).
    """

    kind: str
    ref: int
    text: str


@dataclass
class Reply:
    """Alfred's answer: his words plus any cards."""

    text: str
    cards: list[Card] = field(default_factory=list)
    speakable: str = ""  # what to say aloud, when the reply is spoken (Phase 7)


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
        reminders, prefs, shopping, approvals, inbox: Optional services; each
            enables its built-in tools and agent post-processing.
        notify: Sends a text alert to the owner (urgent mail, deliveries).
    """

    def __init__(self, gateway: LLMGateway, registry: AgentRegistry, db: Database, audit: AuditLog,
                 owner: dict[str, Any], persona_template: str, tier: str = "small",
                 history_turns: int = 6, history_window_s: int = 30 * 60,
                 reminders: ReminderStore | None = None, prefs: PreferenceStore | None = None,
                 shopping: ShoppingList | None = None, approvals: Approvals | None = None,
                 inbox: InboxStore | None = None, notify: Callable[[str], Awaitable[None]] | None = None) -> None:
        self.inbox = inbox
        self._notify = notify
        self.briefing: Any = None  # set by main once built (it needs this object)
        self.health: Any = None    # HealthStore, set by main (caretaker results)
        # Live data Alfred adds to an agent's context.upstream before each task
        # (e.g. container status for the caretaker, fetched via the Docker proxy).
        self.upstream_providers: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {}
        # Delivers cards (approval buttons) produced by scheduled tasks, which have no reply to attach to.
        self.card_sender: Callable[[Card], Awaitable[None]] | None = None
        self._gateway = gateway
        self._registry = registry
        self._db = db
        self._audit = audit
        self.owner = owner
        self.reminders = reminders
        self.prefs = prefs
        self.shopping = shopping
        self.approvals = approvals
        self._system = render_persona(persona_template, owner)
        self._tier = tier
        self._history_turns = history_turns
        self._history_window_s = history_window_s
        self._tz = ZoneInfo(owner.get("timezone", "UTC"))

    @property
    def address(self) -> str:
        """How to address the owner."""
        return str(self.owner.get("address_as", "Sir"))

    @property
    def timezone(self) -> str:
        """Owner's timezone name."""
        return str(self.owner.get("timezone", "UTC"))

    # ----------------------------------------------------------------- tools
    def _builtin_tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.reminders is not None:
            out += _REMINDER_TOOLS
        if self.prefs is not None:
            out += _PREFERENCE_TOOLS
        if self.shopping is not None:
            out += _SHOPPING_TOOLS
        if self.inbox is not None:
            out += _EMAIL_TOOLS
        if self.briefing is not None:
            out += _BRIEFING_TOOLS
        return out

    def tools(self) -> list[dict[str, Any]]:
        """Agent tools (healthy-or-unknown, unpaused, sorted) then built-ins, in stable order."""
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
        return out + self._builtin_tools()

    # --------------------------------------------------------------- context
    def owner_facts(self) -> dict[str, Any]:
        """Every owner fact an agent might be allowed to see."""
        facts = {k: self.owner[k] for k in ("owner_name", "address_as", "timezone", "location", "units", "rss_feeds")
                 if k in self.owner}
        static_food = list(self.owner.get("food_preferences") or [])
        facts["food_preferences"] = self.prefs.food(static_food) if self.prefs else static_food
        facts["default_servings"] = (self.owner.get("recipes") or {}).get("default_servings", 2)
        return facts

    def task_context(self, agent: str | None = None) -> TaskContext:
        """Context for one agent: only the owner facts its manifest allows, plus the time."""
        info = self._registry.agents.get(agent) if agent else None
        allowed = list(info.owner_context) if info is not None else DEFAULT_OWNER_CONTEXT
        facts = self.owner_facts()
        now = dt.datetime.now(self._tz).isoformat(timespec="minutes")
        return TaskContext(owner={k: facts[k] for k in allowed if k in facts},
                           upstream={"now": now, "timezone": self.timezone})

    # ------------------------------------------------------------- built-ins
    def _builtin(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run one of Alfred's own tools. Returns (result text, is_error)."""
        def ok(obj: Any) -> tuple[str, bool]:
            return json.dumps(obj, ensure_ascii=False), False

        if name == "list_reminders" and self.reminders:
            return ok({"reminders": [describe(r) for r in self.reminders.upcoming()] or "none"})
        if name == "cancel_reminder" and self.reminders:
            rid = args.get("id")
            if not _is_int(rid):
                return "id must be an integer from list_reminders.", True
            done = self.reminders.cancel(rid)
            self._audit.record("reminder_cancelled" if done else "reminder_cancel_failed", "owner", id=rid)
            return json.dumps({"cancelled": done, "id": rid}), not done
        if name == "remember_preference" and self.prefs:
            try:
                p = self.prefs.add(str(args.get("text", "")), str(args.get("category", "food")))
            except ValueError as exc:
                return str(exc), True
            self._audit.record("preference_saved", "owner", id=p["id"], category=p["category"])
            return ok({"remembered": p})
        if name == "list_preferences" and self.prefs:
            return ok({"preferences": self.prefs.all() or "none",
                       "from_config": list(self.owner.get("food_preferences") or [])})
        if name == "forget_preference" and self.prefs:
            pid = args.get("id")
            if not _is_int(pid):
                return "id must be an integer from list_preferences.", True
            return ok({"forgotten": self.prefs.remove(pid), "id": pid})
        if name == "email_digest" and self.inbox:
            hours = args.get("hours", 24)
            hours = hours if _is_int(hours) and 1 <= hours <= 336 else 24
            return ok(self.inbox.digest(hours))
        if name == "shopping_list_add" and self.shopping:
            items = args.get("items")
            if not isinstance(items, list) or not items:
                return "items must be a non-empty list.", True
            added = self.shopping.add_many([i for i in items if isinstance(i, dict)][:60])
            self._audit.record("shopping_add", "owner", count=len(added))
            return ok({"now_on_list": [i.line() for i in added]})
        if name == "shopping_list_remove" and self.shopping:
            names = [str(n) for n in (args.get("names") or []) if str(n).strip()][:60]
            removed = {n: self.shopping.remove(n) for n in names}
            self._audit.record("shopping_remove", "owner", count=sum(removed.values()))
            return ok({"removed": removed})
        if name == "shopping_list_show" and self.shopping:
            return ok({"list": self.shopping.render()})
        if name == "shopping_list_clear" and self.shopping:
            n = self.shopping.clear()
            self._audit.record("shopping_clear", "owner", count=n)
            return ok({"cleared": n})
        return "Unknown tool.", True

    # ----------------------------------------------------------- agent calls
    async def _run_agent(self, agent: str, args: dict[str, Any], cards: list[Card]) -> tuple[str, bool]:
        task_type = args.get("task_type")
        payload = args.get("payload") or {}
        if not isinstance(task_type, str) or not isinstance(payload, dict):
            return "task_type must be a string and payload an object.", True
        # Agents are stateless; Alfred keeps any state they hand back (e.g. the
        # email agent's last-seen UID) and passes it in next time. State is
        # Alfred's alone: a "state" the model put in the payload is dropped, so
        # injected text can't rewind the email agent into re-reading (and
        # re-paying to triage) old mail.
        payload = {k: v for k, v in payload.items() if k != "state"}
        state_key = f"state:{agent}:{task_type}"
        saved = self._db.get(state_key)
        if saved:
            payload["state"] = json.loads(saved)
        ctx = self.task_context(agent)
        provider = self.upstream_providers.get(agent)
        if provider is not None:
            ctx.upstream.update(await provider())
        try:
            resp = await self._registry.dispatch(agent, task_type, payload, ctx)
        except DispatchError as exc:
            self._audit.record("task_failed", agent, type=task_type, error=str(exc))
            return f"The {agent} agent could not do that: {exc}", True
        self._audit.record("task", agent, type=task_type, status=resp.status.value)
        if resp.status.value == "ok" and isinstance(resp.result.get("state"), dict):
            self._db.put(state_key, json.dumps(resp.result["state"]))
        return await self._post_process(agent, task_type, resp, cards)

    async def run_scheduled(self, agent: str, task_type: str, payload: dict[str, Any] | None = None) -> None:
        """Run a manifest ``schedule`` entry (called by the scheduler). Results only ever produce text alerts."""
        cards: list[Card] = []
        out, is_error = await self._run_agent(agent, {"task_type": task_type, "payload": payload or {}}, cards=cards)
        self._audit.record("scheduled_task", agent, type=task_type, ok=not is_error)
        for card in cards:   # e.g. a caretaker approval request: delivered as a text with buttons
            if self.card_sender is not None:
                await self.card_sender(card)
            elif self._notify is not None:
                await self._notify(card.text)

    async def _post_process(self, agent: str, task_type: str, resp: TaskResponse, cards: list[Card]) -> tuple[str, bool]:
        """Turn an agent response into the tool result the model sees, acting on Alfred's side as needed."""
        body: dict[str, Any] = {"status": resp.status.value, "result": resp.result, "speakable": resp.speakable,
                                "confidence": resp.confidence}
        ok = resp.status.value == "ok"

        if agent == "reminders" and task_type == "parse" and ok and self.reminders:
            r = resp.result
            try:
                rem = self.reminders.add(r["text"], r["due_at"], self.timezone, r.get("repeat", "none"),
                                         int(r.get("lead_time_min", 0)))
            except (ValueError, KeyError) as exc:
                return f"The reminder could not be saved: {exc}", True
            self._audit.record("reminder_created", "owner", id=rem.id, repeat=rem.repeat)
            body["alfred"] = {"stored": True, "id": rem.id, "due": rem.local_due().strftime("%A %d %B, %H:%M")}

        if agent == "recipes" and task_type == "recipe" and ok and self.shopping and "recipe" in resp.result:
            recipe = resp.result["recipe"]
            rid = self.shopping.save_recipe(recipe)
            cards.append(Card("recipe", rid, render_recipe(recipe)))
            # The model gets a summary only: the card shows the full recipe, so
            # the model needn't spend output tokens retyping it.
            body["result"] = {"title": recipe["title"], "servings": recipe["servings"],
                              "ingredients": len(recipe["ingredients"]),
                              "pantry_staples": sum(1 for i in recipe["ingredients"] if i.get("pantry_staple")),
                              "substitutions": recipe.get("substitutions", []),
                              "preference_conflicts": recipe.get("preference_conflicts", []),
                              # Published (found) vs written by the model, so the reply can say which.
                              "published_by": (recipe.get("source") or {}).get("name"),
                              "rating": recipe.get("rating")}
            body["alfred"] = {"shown_to_owner": True,
                              "instruction": "The full recipe card with add-to-list buttons is displayed below "
                                             "your reply. Do not repeat it; reply in one or two sentences."}

        if agent == "email" and task_type == "check" and ok and self.inbox:
            new = self.inbox.save(resp.result)
            for item in new:
                text = alert_text(item)
                if text and self._notify:
                    await self._notify(text)  # silent text alert; never audio
            body["result"] = {"checked": resp.result.get("checked", 0), "ignored": resp.result.get("ignored", 0),
                              "new_items": [{"from": e["from"], "subject": e["subject"], "category": e["category"],
                                             "summary": e["summary"], "package": e["package"], "bill": e["bill"]}
                                            for e in new][:20]}

        if agent == "caretaker" and task_type == "check" and ok and self.health is not None:
            for finding in self.health.save(resp.result):
                if self._notify:
                    await self._notify(f"🛠 **System:** {finding['text']}")  # silent text; never audio

        if resp.proposed_action is not None:
            if self.approvals is None:
                return "Actions are not available.", True
            pa = resp.proposed_action
            existing = self.approvals.find_pending(pa.action, pa.params)
            if existing is not None:
                # Already asked (e.g. by the previous 15-minute check): don't ask again.
                body["alfred"] = {"awaiting_owner_approval": True, "approval_id": existing.id,
                                  "instruction": "This was already sent to the owner for approval earlier."}
                return json.dumps(body, ensure_ascii=False), False
            try:
                ap = self.approvals.create(pa.action, pa.params, pa.reason, agent)
            except ActionError as exc:
                self._audit.record("proposal_rejected", agent, action=pa.action, error=str(exc))
                return f"The {agent} agent proposed something that can't be run: {exc}", True
            cards.append(Card("approval", ap.id, f"**Approval needed** ({agent}): {self.approvals.describe(ap)}"
                                                 + (f"\n_{pa.reason}_" if pa.reason else "")))
            body["alfred"] = {"awaiting_owner_approval": True, "approval_id": ap.id,
                              "instruction": "Approve/decline buttons are shown below your reply. Nothing has "
                                             "happened yet."}
        return json.dumps(body, ensure_ascii=False), False

    # -------------------------------------------------------------- briefing
    def _greeting(self) -> str:
        hour = dt.datetime.now(self._tz).hour
        part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
        return f"Good {part}, {self.address}."

    async def briefing_reply(self) -> Reply:
        """The briefing as a reply: a short greeting, the full text as a card, and the spoken version."""
        if self.briefing is None:
            return Reply(f"The briefing isn't available yet, {self.address}.")
        try:
            r = await self.briefing.run()
        except BriefingError:
            log.exception("briefing failed")
            return Reply(f"I couldn't assemble the briefing just now, {self.address}. My apologies.")
        return Reply(f"{self._greeting()} Your briefing:", [Card("briefing", 0, r["text"])], speakable=r["speakable"])

    async def _run_tool(self, name: str, args: dict[str, Any], cards: list[Card]) -> tuple[str, bool]:
        """Dispatch one tool call; return (tool_result text, is_error)."""
        if name == "daily_briefing" and self.briefing is not None:
            b = await self.briefing_reply()
            cards.extend(b.cards)
            return json.dumps({"shown_to_owner": bool(b.cards), "instruction": "The briefing is displayed below "
                               "your reply. Do not repeat it; reply in one short sentence."}), not b.cards
        if name in {t["name"] for t in self._builtin_tools()}:
            return self._builtin(name, args)
        if not name.startswith(TOOL_PREFIX):
            return "Unknown tool.", True
        return await self._run_agent(name[len(TOOL_PREFIX):], args, cards)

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
        """Answer one owner message with text only (cards appended as text)."""
        reply = await self.respond(text, channel)
        return "\n\n".join([reply.text, *(c.text for c in reply.cards)])

    async def respond(self, text: str, channel: str = "discord_text") -> Reply:
        """Answer one owner message. Never raises; failures become polite replies."""
        text = text.strip()[:MAX_INPUT_CHARS]
        if not text:
            return Reply(f"Yes, {self.address}?")
        if self.briefing is not None and BRIEFING_TRIGGER.match(text):
            # Simple command: skip the router model entirely.
            reply = await self.briefing_reply()
            self._audit.record("command", "owner", command="briefing", via=channel)
            return reply
        now = dt.datetime.now(self._tz).strftime("%A %d %B %Y, %H:%M %Z")
        # Stored in history exactly as sent, so the next turn's prefix matches the cache.
        stamped = f"[{now} · via {channel}]\n{text}"
        messages: list[dict[str, Any]] = [*self._history(), {"role": "user", "content": stamped}]
        tools = self.tools()
        cards: list[Card] = []
        reply = ""
        try:
            for _ in range(MAX_MODEL_ROUNDS):
                # cache_tail: the next tool round, and the owner's next message,
                # replay this exact prefix, so caching the tail pays for itself.
                res = await self._gateway.complete("alfred", tier=self._tier, system=self._system,
                                                   messages=messages, tools=tools or None, cache_tail=True)
                calls = [b for b in res.content if b.get("type") == "tool_use"]
                if res.stop_reason != "tool_use" or not calls:
                    reply = res.text.strip()
                    break
                messages.append({"role": "assistant", "content": res.content})
                results = []
                for call in calls:
                    out, is_error = await self._run_tool(call["name"], call.get("input") or {}, cards)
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
            reply = f"Very good, {self.address}." if cards else f"I'm not sure what to say to that, {self.address}."
        self._remember("user", stamped)
        # History notes that a card was shown, without storing the whole recipe.
        shown = "".join(f"\n[shown: {c.kind} card]" for c in cards)
        self._remember("assistant", reply + shown)
        return Reply(reply, cards)
