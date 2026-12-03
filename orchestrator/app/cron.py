"""A tiny five-field cron matcher for manifest ``schedule`` entries.

Fields: minute hour day-of-month month day-of-week (0 or 7 = Sunday).
Each field supports ``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n`` and comma lists.
Evaluated in the owner's local time by the scheduler.
"""

from __future__ import annotations

import datetime as dt

_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]


class CronError(ValueError):
    """Malformed cron expression."""


def _field_values(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) == 0:
                raise CronError(f"bad step in {spec!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise CronError(f"bad range in {spec!r}")
            a, b = int(x), int(y)
        elif part.isdigit():
            a = b = int(part)
        else:
            raise CronError(f"bad field {spec!r}")
        if a < lo or b > hi or a > b:
            raise CronError(f"{spec!r} out of range {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return out


def parse(expr: str) -> list[set[int]]:
    """Parse into five value sets.

    Raises:
        CronError: If the expression is malformed.
    """
    fields = expr.split()
    if len(fields) != 5:
        raise CronError(f"expected 5 fields, got {len(fields)}")
    sets = [_field_values(f, lo, hi) for f, (lo, hi) in zip(fields, _RANGES)]
    if 7 in sets[4]:
        sets[4].add(0)
    return sets


def matches(expr: str, when: dt.datetime) -> bool:
    """True if ``when`` (to the minute) matches ``expr``."""
    minute, hour, dom, month, dow = parse(expr)
    weekday = (when.weekday() + 1) % 7  # Python Monday=0 -> cron Sunday=0
    return (when.minute in minute and when.hour in hour and when.day in dom and when.month in month
            and weekday in dow)
