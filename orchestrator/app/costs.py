"""Usage tracking, cost calculation and cap enforcement (spec section 8, item 8).

Every model call is recorded per caller (an agent name, or ``alfred`` for the
orchestrator's own calls) with token counts and dollar cost. Before each call
:meth:`UsageTracker.check` refuses it if any cap in ``config/budget.yaml`` is
reached. After each call :meth:`UsageTracker.record` sends a one-time Discord
alert when a cap passes its alert fraction (80% by default). Days and months
are counted in the owner's timezone.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .db import Database

log = logging.getLogger("alfred.costs")

Notify = Callable[[str], Awaitable[None]]


class BudgetExceeded(RuntimeError):
    """Raised by :meth:`UsageTracker.check` when a call would break a cap."""


@dataclass(frozen=True)
class Usage:
    """Token counts from one model response."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        """All tokens billed in any form."""
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens


def cost_usd(model: str, usage: Usage, prices: dict[str, dict[str, float]]) -> float:
    """Dollar cost of one call from per-million-token prices (0 if model unpriced)."""
    p = prices.get(model)
    if not p:
        log.warning("no price configured for model", extra={"model": model})
        return 0.0
    return (usage.input_tokens * p.get("input", 0) + usage.output_tokens * p.get("output", 0)
            + usage.cache_read_tokens * p.get("cache_read", 0)
            + usage.cache_write_tokens * p.get("cache_write", 0)) / 1_000_000


class UsageTracker:
    """Records usage and enforces the caps in ``budget.yaml``.

    Args:
        db: Alfred's database.
        budget: Parsed ``config/budget.yaml``.
        prices: ``prices_usd_per_mtok`` from ``config/models.yaml``.
        tz: Owner's timezone name.
        notify: Coroutine sending a text alert to the owner.
        clock: Injectable time source (tests).
    """

    def __init__(self, db: Database, budget: dict[str, Any], prices: dict[str, dict[str, float]],
                 tz: str, notify: Notify, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._budget = budget
        self._prices = prices
        self._tz = ZoneInfo(tz)
        self._notify = notify
        self._clock = clock

    # ------------------------------------------------------------------ periods
    def _periods(self) -> tuple[str, str]:
        now = dt.datetime.fromtimestamp(self._clock(), self._tz)
        return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")

    def caps_for(self, caller: str) -> dict[str, float]:
        """Per-caller caps: explicit entry in ``agents:`` or ``default_agent``."""
        return dict((self._budget.get("agents") or {}).get(caller) or self._budget.get("default_agent") or {})

    # ------------------------------------------------------------------ totals
    def caller_today(self, caller: str) -> dict[str, float]:
        """Calls, tokens and USD for ``caller`` today."""
        day, _ = self._periods()
        row = self._db.query(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens + output_tokens + cache_read_tokens"
            " + cache_write_tokens), 0) AS tokens, COALESCE(SUM(usd), 0) AS usd"
            " FROM usage WHERE day = ? AND caller = ?", (day, caller))[0]
        return {"calls": row["calls"], "tokens": row["tokens"], "usd": row["usd"]}

    def day_total(self, day: str) -> float:
        """Total USD for one day (``YYYY-MM-DD``, owner's timezone)."""
        return float(self._db.query("SELECT COALESCE(SUM(usd), 0) AS usd FROM usage WHERE day = ?", (day,))[0]["usd"])

    def global_totals(self) -> dict[str, float]:
        """All callers: calls and USD today, USD this month."""
        day, month = self._periods()
        d = self._db.query("SELECT COUNT(*) AS calls, COALESCE(SUM(usd), 0) AS usd FROM usage WHERE day = ?",
                           (day,))[0]
        m = self._db.query("SELECT COALESCE(SUM(usd), 0) AS usd FROM usage WHERE month = ?", (month,))[0]
        return {"calls_today": d["calls"], "usd_today": d["usd"], "usd_month": m["usd"]}

    def summary(self) -> dict[str, Any]:
        """Per-caller breakdown for today and this month, for ``/cost`` and the status page."""
        day, month = self._periods()
        rows = self._db.query(
            "SELECT caller, SUM(CASE WHEN day = ? THEN 1 ELSE 0 END) AS calls_today,"
            " SUM(CASE WHEN day = ? THEN input_tokens + output_tokens + cache_read_tokens"
            " + cache_write_tokens ELSE 0 END) AS tokens_today,"
            " SUM(CASE WHEN day = ? THEN usd ELSE 0 END) AS usd_today,"
            " SUM(usd) AS usd_month FROM usage WHERE month = ? GROUP BY caller ORDER BY caller",
            (day, day, day, month))
        return {"day": day, "month": month, "callers": [dict(r) for r in rows], **self.global_totals(),
                "daily_usd_cap": self._budget.get("global", {}).get("daily_usd"),
                "monthly_usd_cap": self._budget.get("global", {}).get("monthly_usd")}

    # -------------------------------------------------------------- enforcement
    def _limits(self, caller: str, daily_usd: float = 0.0) -> list[tuple[str, float, float]]:
        """(label, used, cap) for every cap that applies to ``caller``.

        ``daily_usd`` is the caller's own manifest cap (``budget_usd_per_day``); 0 adds none.
        """
        mine, glob, g = self.caller_today(caller), self.global_totals(), self._budget.get("global") or {}
        caps = self.caps_for(caller)
        out = []
        if "daily_calls" in caps:
            out.append((f"{caller} daily calls", mine["calls"], caps["daily_calls"]))
        if daily_usd > 0:
            out.append((f"{caller} daily spend ($)", mine["usd"], daily_usd))
        if "daily_tokens" in caps:
            out.append((f"{caller} daily tokens", mine["tokens"], caps["daily_tokens"]))
        if "daily_calls" in g:
            out.append(("total daily calls", glob["calls_today"], g["daily_calls"]))
        if "daily_usd" in g:
            out.append(("total daily spend ($)", glob["usd_today"], g["daily_usd"]))
        if "monthly_usd" in g:
            out.append(("total monthly spend ($)", glob["usd_month"], g["monthly_usd"]))
        return out

    async def _alert_once(self, key: str, text: str) -> None:
        """Send ``text`` unless an alert with ``key`` was already sent this period."""
        if self._db.get(key) is None:
            self._db.put(key, "sent")
            await self._notify(text)

    async def check(self, caller: str, daily_usd: float = 0.0) -> None:
        """Refuse the call if any cap is already reached.

        Args:
            caller: ``alfred`` or an agent name.
            daily_usd: The agent manifest's ``budget_usd_per_day`` (0 = none).

        Raises:
            BudgetExceeded: With the name of the cap that was hit.
        """
        day, month = self._periods()
        for label, used, cap in self._limits(caller, daily_usd):
            if cap is not None and used >= cap:
                period = month if "monthly" in label else day
                await self._alert_once(f"alert:cap:{label}:{period}",
                                       f"⛔ Budget cap reached: {label} ({_fmt(used)} of {_fmt(cap)}). "
                                       f"Model calls for this are paused until the cap resets.")
                raise BudgetExceeded(label)

    async def record(self, caller: str, model: str, usage: Usage, daily_usd: float = 0.0) -> float:
        """Store one call's usage, send threshold alerts, and return its USD cost.

        ``daily_usd`` is the caller's manifest cap, as in :meth:`check`.
        """
        usd = cost_usd(model, usage, self._prices)
        day, month = self._periods()
        self._db.execute(
            "INSERT INTO usage(ts, day, month, caller, model, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self._clock(), day, month, caller, model, usage.input_tokens, usage.output_tokens,
             usage.cache_read_tokens, usage.cache_write_tokens, usd))
        frac = float(self._budget.get("alert_at_fraction", 0.8))
        for label, used, cap in self._limits(caller, daily_usd):
            if cap and frac * cap <= used < cap:
                period = month if "monthly" in label else day
                await self._alert_once(f"alert:warn:{label}:{period}",
                                       f"⚠️ Usage at {used / cap:.0%} of a cap: {label} "
                                       f"({_fmt(used)} of {_fmt(cap)}).")
        return usd


def _fmt(x: float) -> str:
    """Format a usage number: dollars to cents, counts as integers."""
    return f"{x:.2f}" if isinstance(x, float) and not float(x).is_integer() else f"{int(x)}"
