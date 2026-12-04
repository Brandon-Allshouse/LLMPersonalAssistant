"""Reminder parsing helpers: a free rule-based fast path, and checks on model output.

The fast path handles "in N minutes/hours/days/weeks" with no model call. It is
exact, instant and free, and covers the most common quick reminders. Anything
else goes to the model (see ``main.py``), whose output is validated here.
"""

from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30, "forty-five": 45}
UNITS = {"min": "minutes", "minute": "minutes", "mins": "minutes", "minutes": "minutes",
         "hr": "hours", "hrs": "hours", "hour": "hours", "hours": "hours",
         "day": "days", "days": "days", "week": "weeks", "weeks": "weeks"}

_IN = re.compile(r"\bin\s+(\d+|half an|an?|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty"
                 r"|forty-five)\s+(mins?|minutes?|hrs?|hours?|days?|weeks?)\b", re.I)
_LEAD = re.compile(r"^\s*(?:please\s+)?(?:can you\s+)?(?:alfred,?\s+)?remind\s+me\s+(?:to\s+|about\s+|that\s+)?",
                   re.I)
_COMPLEX = re.compile(r"\b(every|each|daily|weekly|monthly|yearly|weekdays?|before|until|at\s+\d)\b", re.I)


def clean_text(text: str) -> str:
    """Strip 'remind me to', stray punctuation at either end ("in 5 minutes: X"), and capitalise."""
    t = _LEAD.sub("", text.strip(" \t:;,-")).strip(" \t:;,-").rstrip(".!?")
    return (t[:1].upper() + t[1:])[:300] if t else ""


def fast_parse(text: str, now: dt.datetime) -> dict | None:
    """Parse 'remind me to X in N <unit>' without a model.

    Args:
        text: The owner's request (untrusted; only matched by regex).
        now: The owner's current local time, timezone-aware.

    Returns:
        A reminder dict, or ``None`` if the request needs the model (anything
        recurring, with a clock time, or not matching the simple form).
    """
    if _COMPLEX.search(text):
        return None
    m = _IN.search(text)
    if not m:
        return None
    raw = m.group(1).lower()
    n = int(raw) if raw.isdigit() else NUMBER_WORDS.get(raw, 0)
    unit = UNITS[m.group(2).lower()]
    if raw == "half an":
        if unit != "hours":
            return None  # "half an day" etc.: let the model decide
        n, unit = 30, "minutes"
    if n <= 0 or n > 10000:
        return None
    subject = clean_text((text[:m.start()] + text[m.end():]).strip())
    if not subject:
        return None
    if unit in ("minutes", "hours") and now.tzinfo is not None:
        # Elapsed time: do the sum in UTC. Python adds to an aware datetime on
        # the wall clock, so "in 2 hours" across a DST change would be 1 or 3.
        due = (now.astimezone(dt.timezone.utc) + dt.timedelta(**{unit: n})).astimezone(now.tzinfo)
    else:
        due = now + dt.timedelta(**{unit: n})  # days/weeks: same wall-clock time, as people mean it
    return {"text": subject, "due_at": due.replace(second=0, microsecond=0).isoformat(timespec="minutes"),
            "repeat": "none", "lead_time_min": 0, "parsed_by": "rules"}


def local_to_iso(due_local: str, tz: str) -> str:
    """'YYYY-MM-DDTHH:MM' in ``tz`` -> ISO 8601 with offset.

    Raises:
        ValueError: If the string isn't in that exact form.
    """
    naive = dt.datetime.strptime(due_local, "%Y-%m-%dT%H:%M")
    return naive.replace(tzinfo=ZoneInfo(tz)).isoformat(timespec="minutes")


# JSON Schema for the model's structured output (all fields required, no extras).
MODEL_OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "text", "due_local", "repeat", "lead_time_min", "question", "confidence"],
    "properties": {
        "status": {"type": "string", "enum": ["ok", "needs_clarification", "out_of_scope"]},
        "text": {"type": "string"},
        "due_local": {"type": "string"},
        "repeat": {"type": "string", "enum": ["none", "daily", "weekdays", "weekly", "monthly", "yearly"]},
        "lead_time_min": {"type": "integer"},
        "question": {"type": "string"},
        "confidence": {"type": "number"},
    },
}
