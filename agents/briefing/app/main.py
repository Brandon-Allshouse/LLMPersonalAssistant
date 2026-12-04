"""briefing agent: headlines + calendar + Alfred's gathered data -> spoken summary, text and plan.

Alfred passes everything it gathered from other agents in ``context.upstream``
(this agent never contacts them). This agent fetches only RSS headlines and
today's calendar through the egress proxy, then makes ONE small-model call for
the spoken summary, a one-line overview and a suggested plan. The full text is
assembled in code. If the model is unavailable, a plain briefing is still returned.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, setup_logging

from .compose import render_text
from .sources import SourceError, check_url, events_for_day, parse_feed

MAX_FEEDS = 4
MAX_HEADLINES = 6
MAX_BYTES = 2_000_000

setup_logging("agent-briefing")
agent = Agent.from_env()
ALLOWED = [e.split(":")[0] for e in agent.manifest.egress]

MODEL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["speakable", "overview", "plan"],
    "properties": {
        "speakable": {"type": "string"}, "overview": {"type": "string"},
        "plan": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                            "required": ["time", "item"],
                                            "properties": {"time": {"type": "string"}, "item": {"type": "string"}}}},
    },
}


async def _get(client: httpx.AsyncClient, url: str) -> bytes:
    resp = await client.get(url, follow_redirects=False)
    resp.raise_for_status()
    if len(resp.content) > MAX_BYTES:
        raise SourceError("response too large")
    return resp.content


@agent.tool("fetch_headlines", description="Top headlines from the owner's RSS/Atom feeds (allowed hosts only).")
async def fetch_headlines(feeds: list[str]) -> tuple[list[dict[str, str]], list[str]]:
    """Return (headlines, notes). Feeds that fail are skipped and noted."""
    notes, out = [], []
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "alfred-briefing/1"}) as client:
        async def one(url: str) -> list[dict[str, str]]:
            host = check_url(url, ALLOWED)
            return parse_feed(await _get(client, url), host, limit=3)
        results = await asyncio.gather(*(one(u) for u in feeds[:MAX_FEEDS]), return_exceptions=True)
    for url, r in zip(feeds, results):
        if isinstance(r, Exception):
            notes.append(f"feed {urlparse(url).hostname or '?'} unavailable")
        else:
            out.extend(r)
    return out[:MAX_HEADLINES], notes


@agent.tool("fetch_calendar", description="Today's events from the secret iCal URL in this agent's .env.")
async def fetch_calendar(day: str, tz: str) -> list[dict[str, Any]]:
    """Events overlapping ``day`` (YYYY-MM-DD) in ``tz``; [] if no calendar is configured."""
    url = os.environ.get("CALENDAR_ICS_URL", "").strip()
    if not url:
        return []
    check_url(url, ALLOWED)
    async with httpx.AsyncClient(timeout=15.0) as client:
        ics = await _get(client, url)
    return events_for_day(ics, dt.date.fromisoformat(day), tz)


def _model_input(address: str, now: str, data: dict[str, Any], events: list, headlines: list) -> str:
    """Compact JSON of everything the model may use (no URLs: it doesn't need them)."""
    return json.dumps({
        "address_as": address, "now": now, "weather": data.get("weather"), "calendar": events,
        "reminders": data.get("reminders", []), "email": data.get("email"), "health": data.get("health", []),
        "headlines": [h["title"] for h in headlines],
    }, ensure_ascii=False)


@agent.task("brief")
async def brief(req: TaskRequest) -> TaskResult:
    """Build the briefing from upstream data plus headlines and calendar."""
    up, owner = req.context.upstream, req.context.owner
    tz = str(up.get("timezone") or owner.get("timezone") or "UTC")
    now = dt.datetime.fromisoformat(up["now"]) if up.get("now") else dt.datetime.now(ZoneInfo(tz))
    address = str(owner.get("address_as") or "Sir")
    feeds = [str(f) for f in (owner.get("rss_feeds") or [])]

    notes: list[str] = []
    headlines: list[dict[str, str]] = []
    if feeds:
        try:
            headlines, feed_notes = await agent.tools.call("fetch_headlines", {"feeds": feeds})
            notes += feed_notes
        except SourceError as exc:
            notes.append(str(exc))
    try:
        events = await agent.tools.call("fetch_calendar", {"day": now.date().isoformat(), "tz": tz})
    except (SourceError, httpx.HTTPError) as exc:
        events = []
        notes.append(f"calendar unavailable ({type(exc).__name__})")

    overview, plan, speakable, confidence = "", [], "", 0.85
    try:
        resp = await agent.gateway.complete(
            [{"role": "user", "content": _model_input(address, now.strftime("%A %d %B, %H:%M"), up, events, headlines)}],
            system=agent.skill, tier="small", max_tokens=1200, json_schema=MODEL_SCHEMA)
        out = json.loads(resp["text"])
        speakable, overview = str(out.get("speakable", ""))[:2000], str(out.get("overview", ""))[:300]
        plan = [{"time": str(p.get("time", ""))[:20], "item": str(p.get("item", ""))[:200]}
                for p in out.get("plan", [])][:12]
    except (GatewayError, ValueError, KeyError, TypeError):
        # Still useful without the model: deterministic text, simple spoken line.
        notes.append("summary unavailable")
        confidence = 0.5
    if not speakable:
        w = (up.get("weather") or {}).get("today", "")
        speakable = f"Good morning, {address}. {w}".strip()

    text = render_text(up, headlines, events, overview, plan, notes)
    return TaskResult(result={"speakable": speakable, "text": text, "plan": plan, "headlines": headlines,
                              "events": events, "notes": notes[:5]}, speakable=speakable, confidence=confidence)


app = agent.app
