"""Alfred's side of the briefing: gather from every source, then hand it to the briefing agent.

Spec 10.2: Alfred gathers first and passes the data in. The briefing agent
never contacts other agents. Gathering is all plain code (weather is no-model,
the rest is Alfred's own database), plus a fresh email check when the email
agent is available, so a briefing costs about one small model call.

Nothing here produces audio: the scheduled briefing is a Discord text only
(spec section 3), and it is off unless ``briefing.scheduled_text_enabled`` is set.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any
from zoneinfo import ZoneInfo

from .agent_registry import AgentRegistry, DispatchError
from .audit import AuditLog
from .costs import UsageTracker

log = logging.getLogger("alfred.briefing")

EMAIL_CHECK_TIMEOUT_S = 45


class BriefingError(RuntimeError):
    """The briefing agent is unavailable or failed."""


class Briefing:
    """Builds the owner's briefing.

    Args:
        alfred: The router (task contexts, reminders, inbox, shopping, email check).
        registry: Agent registry.
        tracker: Usage tracker (yesterday's spend).
        audit: Audit log.
    """

    def __init__(self, alfred: Any, registry: AgentRegistry, tracker: UsageTracker, audit: AuditLog) -> None:
        self._alfred = alfred
        self._registry = registry
        self._tracker = tracker
        self._audit = audit

    def _available(self, agent: str) -> bool:
        info = self._registry.agents.get(agent)
        return info is not None and not info.paused and info.healthy is not False

    async def _weather(self) -> dict[str, str] | None:
        if not self._available("weather"):
            return None
        ctx = self._alfred.task_context("weather")
        try:
            today, rain = await asyncio.gather(
                self._registry.dispatch("weather", "forecast", {"day": "today"}, ctx),
                self._registry.dispatch("weather", "will_it_rain", {"day": "today"}, ctx))
        except DispatchError:
            log.warning("briefing: weather unavailable")
            return None
        return {"today": today.result.get("summary", ""), "rain": rain.result.get("summary", "")}

    def _reminders_today(self, now: dt.datetime) -> list[dict[str, str]]:
        store = self._alfred.reminders
        if store is None:
            return []
        return [{"time": r.local_due().strftime("%H:%M"), "text": r.text}
                for r in store.upcoming(limit=50) if r.local_due().date() == now.date()]

    async def _email(self) -> dict[str, Any] | None:
        inbox = self._alfred.inbox
        if inbox is None:
            return None
        checked = False
        if self._available("email"):
            try:  # fresh check so overnight mail is included (no model call if nothing new)
                await asyncio.wait_for(self._alfred.run_scheduled("email", "check"), EMAIL_CHECK_TIMEOUT_S)
                checked = True
            except asyncio.TimeoutError:
                log.warning("briefing: email check timed out")
            except Exception:  # noqa: BLE001 - the stored digest is still worth showing
                log.exception("briefing: email check failed")
        d = inbox.digest(hours=18)
        week = inbox.digest(hours=7 * 24)
        return {"checked": checked or bool(d["urgent"] or d["needs_reply"] or d["fyi"]),
                "urgent": d["urgent"], "needs_reply": d["needs_reply"][:5],
                "packages": [p for p in week["packages"] if p.get("status") != "delivered"][:6],
                "bills": week["bills"][:6]}

    async def gather(self) -> dict[str, Any]:
        """Everything the briefing needs, from Alfred's side."""
        tz = ZoneInfo(self._alfred.timezone)
        now = dt.datetime.now(tz)
        weather, email = await asyncio.gather(self._weather(), self._email())
        yesterday = (now - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        shopping = self._alfred.shopping
        return {
            "weather": weather,
            "reminders": self._reminders_today(now),
            "email": email,
            "health": self._alfred.health.warnings() if self._alfred.health is not None else [],
            "cost_yesterday": round(self._tracker.day_total(yesterday), 4),
            "shopping_items": len(shopping.items()) if shopping else 0,
        }

    async def run(self) -> dict[str, Any]:
        """Gather, then ask the briefing agent. Returns its result (speakable, text, plan, ...).

        Raises:
            BriefingError: If the briefing agent isn't available or fails.
        """
        if "briefing" not in self._registry.agents:
            raise BriefingError("briefing agent not installed")
        data = await self.gather()
        ctx = self._alfred.task_context("briefing")
        ctx.upstream.update(data)
        try:
            resp = await self._registry.dispatch("briefing", "brief", {}, ctx)
        except DispatchError as exc:
            raise BriefingError(str(exc)) from exc
        if resp.status.value != "ok":
            raise BriefingError(f"briefing returned {resp.status.value}")
        self._audit.record("briefing", "alfred", events=len(resp.result.get("events", [])),
                           headlines=len(resp.result.get("headlines", [])))
        return resp.result
