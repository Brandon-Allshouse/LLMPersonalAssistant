"""Headlines (RSS/Atom) and today's calendar events (iCal), parsed safely.

* XML is parsed with ``defusedxml``, so hostile feeds can't use entity tricks
  (billion laughs, external entities).
* Every URL must be ``https`` and its host must be in the manifest's egress
  list. The proxy enforces that too; checking here gives a clear error.
* Recurring calendar events are expanded properly (``recurring_ical_events``).
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Iterable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
from defusedxml import ElementTree as SafeET

ATOM = "{http://www.w3.org/2005/Atom}"


class SourceError(ValueError):
    """A feed or calendar URL that isn't allowed, or content that can't be parsed."""


def check_url(url: str, allowed_hosts: Iterable[str]) -> str:
    """Return the host if ``url`` is https and its host is allowed.

    Raises:
        SourceError: Otherwise.
    """
    p = urlparse(url.strip())
    if p.scheme != "https" or not p.hostname:
        raise SourceError("only https URLs are allowed")
    if p.hostname not in set(allowed_hosts):
        raise SourceError(f"{p.hostname} is not in the briefing agent's egress list")
    return p.hostname


_LINK_UNSAFE = re.compile(r"[\s<>()\[\]`]")


def safe_link(link: str) -> str:
    """``link`` if it is a plain https URL that can sit inside Discord markdown, else "".

    Feed links are untrusted. The briefing renders them as ``[title](<link>)``,
    so a link with spaces, brackets or angle brackets could break out of the
    markdown, and a non-https scheme has no business in a briefing.
    """
    link = link.strip()
    if not link.lower().startswith("https://") or _LINK_UNSAFE.search(link) or len(link) > 500:
        return ""
    return link


def parse_feed(xml: bytes, source: str, limit: int = 3) -> list[dict[str, str]]:
    """Top ``limit`` items of an RSS 2.0 or Atom feed as {title, link, source}.

    Raises:
        SourceError: If the XML is malformed or hostile.
    """
    try:
        root = SafeET.fromstring(xml)
    except Exception as exc:  # defusedxml raises several types; all mean "don't trust this"
        raise SourceError(f"bad feed from {source}: {type(exc).__name__}") from exc
    out: list[dict[str, str]] = []
    for item in root.iter("item"):  # RSS
        title, link = (item.findtext("title") or "").strip(), safe_link(item.findtext("link") or "")
        if title:
            out.append({"title": title[:300], "link": link[:500], "source": source})
        if len(out) >= limit:
            return out
    for entry in root.iter(f"{ATOM}entry"):  # Atom
        title = (entry.findtext(f"{ATOM}title") or "").strip()
        link_el = entry.find(f"{ATOM}link")
        link = safe_link((link_el.get("href") if link_el is not None else "") or "")
        if title:
            out.append({"title": title[:300], "link": link[:500], "source": source})
        if len(out) >= limit:
            break
    return out


def events_for_day(ics: bytes, day: dt.date, tz: str) -> list[dict[str, Any]]:
    """Events overlapping ``day`` in ``tz``, sorted, as {start, end, title, all_day, location?}.

    Raises:
        SourceError: If the calendar can't be parsed.
    """
    zone = ZoneInfo(tz)
    try:
        cal = icalendar.Calendar.from_ical(ics)
        start = dt.datetime.combine(day, dt.time.min, zone)
        occurrences = recurring_ical_events.of(cal).between(start, start + dt.timedelta(days=1))
    except Exception as exc:  # icalendar raises ValueError/others on bad input
        raise SourceError(f"bad calendar: {type(exc).__name__}") from exc
    out = []
    for ev in occurrences:
        s, e = ev.get("DTSTART"), ev.get("DTEND")
        s, e = (s.dt if s else None), (e.dt if e else None)
        all_day = isinstance(s, dt.date) and not isinstance(s, dt.datetime)
        if all_day:
            start_s, end_s = "all day", ""
        else:
            s = s.astimezone(zone) if s.tzinfo else s.replace(tzinfo=zone)
            start_s = s.strftime("%H:%M")
            end_s = (e.astimezone(zone) if getattr(e, "tzinfo", None) else e).strftime("%H:%M") if e else ""
        item = {"start": start_s, "end": end_s, "title": str(ev.get("SUMMARY", "(untitled)"))[:200],
                "all_day": all_day}
        if ev.get("LOCATION"):
            item["location"] = str(ev.get("LOCATION"))[:200]
        out.append(item)
    return sorted(out, key=lambda x: (not x["all_day"], x["start"]))[:30]
