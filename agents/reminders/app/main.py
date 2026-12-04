"""reminders agent: natural language -> structured reminder.

Order of attempts, cheapest first:
1. Rule-based fast path for "in N minutes/hours/days" (no model call).
2. One small-tier model call with structured output (guaranteed JSON), whose
   answer is then checked in code: valid local time, in the future, sane
   lead time.

Alfred passes the current time and timezone in ``context.upstream``; this
agent never reads the clock itself, so results are reproducible in tests.
"""

from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, TaskStatus, setup_logging

from .parse import MODEL_OUTPUT_SCHEMA, clean_text, fast_parse, local_to_iso

setup_logging("agent-reminders")
agent = Agent.from_env()


def owner_now(tz: str, now_s: object) -> tuple[str, dt.datetime]:
    """The owner's timezone name and current local time, always timezone-aware.

    Args:
        tz: IANA zone name from Alfred; an unknown name falls back to ``UTC``
            rather than failing the task.
        now_s: ISO 8601 time from Alfred (``context.upstream.now``), or None.

    Returns:
        ``(zone name actually used, now in that zone)``. A naive ``now_s`` is
        read as local time in the zone; an aware one is converted to it, so
        the model is always shown the owner's wall-clock time and every later
        comparison is between aware datetimes.
    """
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        tz, zone = "UTC", ZoneInfo("UTC")
    try:
        now = dt.datetime.fromisoformat(str(now_s)) if now_s else dt.datetime.now(zone)
    except ValueError:
        now = dt.datetime.now(zone)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    return tz, now


def _clarify(question: str) -> TaskResult:
    """A ``needs_clarification`` result asking ``question`` (trimmed)."""
    return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION, result={"question": question[:300]},
                      speakable=question[:300], confidence=0.5)


@agent.task("parse")
async def parse(req: TaskRequest) -> TaskResult:
    """Turn ``payload.text`` into ``{text, due_at, repeat, lead_time_min}``."""
    text = str(req.payload.get("text") or "").strip()
    if not text:
        # Defence in depth if the router used other field names: join the string values.
        text = " ".join(str(v) for v in req.payload.values() if isinstance(v, (str, int, float))).strip()
    text = text[:500]
    tz = str(req.context.upstream.get("timezone") or req.context.owner.get("timezone") or "UTC")
    if not text:
        return _clarify("What would you like to be reminded about, and when?")
    tz, now = owner_now(tz, req.context.upstream.get("now"))

    quick = fast_parse(text, now)
    if quick:
        return TaskResult(result=quick, speakable=f"{quick['text']} at {quick['due_at'][11:16]}", confidence=0.95)

    prompt = f"Current local time: {now:%A %Y-%m-%d %H:%M} ({tz})\nRequest: {text}"
    try:
        resp = await agent.gateway.complete([{"role": "user", "content": prompt}], system=agent.skill,
                                            tier="small", max_tokens=300, json_schema=MODEL_OUTPUT_SCHEMA)
        out = json.loads(resp["text"])
    except (GatewayError, ValueError, KeyError) as exc:
        raise RuntimeError(f"model parse failed: {type(exc).__name__}") from exc

    if out.get("status") == "out_of_scope":
        return TaskResult(status=TaskStatus.OUT_OF_SCOPE, confidence=float(out.get("confidence", 0.5)))
    if out.get("status") != "ok":
        return _clarify(out.get("question") or "When should I remind you?")

    try:
        due_iso = local_to_iso(out["due_local"], tz)
    except (ValueError, KeyError):
        return _clarify("I couldn't work out the time. When exactly should I remind you?")
    if dt.datetime.fromisoformat(due_iso) <= now and out.get("repeat", "none") == "none":
        return _clarify("That time has already passed. When should I remind you?")
    subject = clean_text(out.get("text", "")) or clean_text(text)
    result = {"text": subject, "due_at": due_iso, "repeat": out.get("repeat", "none"),
              "lead_time_min": max(0, min(int(out.get("lead_time_min", 0)), 10080)), "parsed_by": "model"}
    conf = max(0.0, min(float(out.get("confidence", 0.8)), 1.0))
    return TaskResult(result=result, speakable=f"{subject} at {due_iso[11:16]}", confidence=conf)


app = agent.app
