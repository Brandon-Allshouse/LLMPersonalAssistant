"""briefing agent: headlines + calendar + Alfred's gathered data -> spoken summary, text and plan.

Alfred passes everything it gathered from other agents in ``context.upstream``
(this agent never contacts them). This agent fetches only RSS headlines and
today's calendar through the egress proxy (concurrently), then makes ONE small-model call for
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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    """GET ``url`` (already checked against the allowlist) and return at most ``MAX_BYTES``.

    Redirects are not followed, so an allowed host can't bounce the request
    elsewhere. The body is streamed and abandoned as soon as it passes the
    cap, so a hostile or broken feed can't make the agent buffer it all.

    Raises:
        httpx.HTTPError: On transport failure or a non-2xx status.
        SourceError: If the body is larger than ``MAX_BYTES``.
    """
    async with client.stream("GET", url, follow_redirects=False) as resp:
        resp.raise_for_status()
        if int(resp.headers.get("content-length") or 0) > MAX_BYTES:
            raise SourceError("response too large")
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > MAX_BYTES:
                raise SourceError("response too large")
    return bytes(buf)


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


def _first(value: Any, n: int) -> list:
    """The first ``n`` items of ``value`` if it is a list, else []."""
    return value[:n] if isinstance(value, list) else []


def _model_input(address: str, now: str, data: dict[str, Any], events: list, headlines: list) -> str:
    """Compact JSON of everything the model may use.

    Cost control: no URLs (it doesn't need them), each list capped to what a
    60-90 second briefing can mention, and no whitespace in the JSON. The full
    lists still appear in the text, which is assembled in code.
    """
    mail = data.get("email") if isinstance(data.get("email"), dict) else None
    if mail is not None:
        mail = {"checked": mail.get("checked"), "urgent": _first(mail.get("urgent"), 8),
                "needs_reply": _first(mail.get("needs_reply"), 5), "packages": _first(mail.get("packages"), 6),
                "bills": _first(mail.get("bills"), 6)}
    return json.dumps({
        "address_as": address, "now": now, "weather": data.get("weather"), "calendar": events[:15],
        "reminders": _first(data.get("reminders", []), 10), "email": mail,
        "health": _first(data.get("health", []), 8), "headlines": [h["title"] for h in headlines],
    }, ensure_ascii=False, separators=(",", ":"))


def _now(value: Any, tz: str) -> dt.datetime:
    """Alfred's ``upstream.now`` in the owner's zone; the clock if missing or malformed.

    An unknown zone name falls back to UTC rather than failing the briefing.
    """
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    try:
        now = dt.datetime.fromisoformat(str(value)) if value else dt.datetime.now(zone)
    except ValueError:
        now = dt.datetime.now(zone)
    return now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)


@agent.task("brief")
async def brief(req: TaskRequest) -> TaskResult:
    """Build the briefing from upstream data plus headlines and calendar."""
    up, owner = req.context.upstream, req.context.owner
    tz = str(up.get("timezone") or owner.get("timezone") or "UTC")
    now = _now(up.get("now"), tz)
    tz = str(now.tzinfo)  # the zone actually used (UTC if Alfred sent an unknown name)
    address = str(owner.get("address_as") or "Sir")
    feeds = [str(f) for f in (owner.get("rss_feeds") or [])]

    notes: list[str] = []
    headlines: list[dict[str, str]] = []

    async def no_feeds() -> tuple[list, list]:
        return [], []

    # Feeds and calendar are independent: fetch them at the same time.
    feed_res, cal_res = await asyncio.gather(
        agent.tools.call("fetch_headlines", {"feeds": feeds}) if feeds else no_feeds(),
        agent.tools.call("fetch_calendar", {"day": now.date().isoformat(), "tz": tz}),
        return_exceptions=True)
    if isinstance(feed_res, SourceError):
        notes.append(str(feed_res))
    elif isinstance(feed_res, BaseException):
        raise feed_res
    else:
        headlines, feed_notes = feed_res
        notes += feed_notes
    if isinstance(cal_res, (SourceError, httpx.HTTPError)):
        events = []
        notes.append(f"calendar unavailable ({type(cal_res).__name__})")
    elif isinstance(cal_res, BaseException):
        raise cal_res
    else:
        events = cal_res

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
