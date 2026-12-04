"""Email summaries Alfred keeps (never bodies), plus which ones were alerted.

Each item is stored once (unique per account, UIDVALIDITY and UID). New
``urgent`` mail and packages that are ``out_for_delivery`` are returned by
:meth:`InboxStore.save` so Alfred can send a text alert right away; everything
else waits for the briefing or a question. Items older than 14 days are pruned.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .db import Database

KEEP_DAYS = 14

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS email_items (
        id INTEGER PRIMARY KEY, account TEXT NOT NULL, uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL,
        seen_at REAL NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL, date TEXT NOT NULL,
        category TEXT NOT NULL, summary TEXT NOT NULL, package TEXT, bill TEXT)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS email_items_key ON email_items(account, uidvalidity, uid)",
    "CREATE INDEX IF NOT EXISTS email_items_seen ON email_items(seen_at)",
]


# Discord markdown that could restyle an alert or hide a link behind innocent
# text ("[your bank](https://evil.example)"). Escaped with a backslash.
_MARKDOWN = re.compile(r"([\\*_~`|\[\]()<>#])")


def plain(text: Any, limit: int = 300) -> str:
    """Untrusted email text made safe to show in a Discord alert.

    Whitespace (including newlines) is collapsed, the text is capped at
    ``limit`` characters, and Discord markdown characters are escaped, so a
    sender or a summary can't format the alert or disguise a link. Mentions are
    already disabled bot-wide (``AllowedMentions.none()``).
    """
    flat = " ".join(str(text or "").split())[:limit]
    return _MARKDOWN.sub(r"\\\1", flat)


def alert_text(item: dict[str, Any]) -> str | None:
    """The instant text alert for an item, or None if it should wait for the briefing.

    Every field comes from an email (untrusted), so each is passed through :func:`plain`.
    """
    pkg = item.get("package") or {}
    if item.get("category") == "urgent":
        return f"📧 **Urgent email** from {plain(item['from'], 120)}: {plain(item['summary'])}"
    if pkg.get("status") == "out_for_delivery":
        what = plain(pkg.get("item") or item["subject"], 150)
        return f"📦 **Out for delivery** ({plain(pkg.get('carrier'), 40) or 'carrier unknown'}): {what}"
    return None


class InboxStore:
    """Stores triaged email summaries.

    Args:
        db: Alfred's database (tables created if missing).
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        for stmt in SCHEMA:
            db.execute(stmt)

    def save(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Store a ``check`` result's emails; return only those not seen before."""
        account = str(result.get("account", ""))[:254]
        validity = int((result.get("state") or {}).get("uidvalidity", 0))
        new = []
        for e in result.get("emails", []):
            exists = self._db.query("SELECT id FROM email_items WHERE account = ? AND uidvalidity = ? AND uid = ?",
                                    (account, validity, int(e["uid"])))
            if exists:
                continue
            self._db.execute(
                "INSERT INTO email_items(account, uidvalidity, uid, seen_at, sender, subject, date, category, summary,"
                " package, bill) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (account, validity, int(e["uid"]), time.time(), e["from"], e["subject"], e["date"], e["category"],
                 e["summary"], json.dumps(e["package"]) if e.get("package") else None,
                 json.dumps(e["bill"]) if e.get("bill") else None))
            new.append(e)
        self._db.execute("DELETE FROM email_items WHERE seen_at < ?", (time.time() - KEEP_DAYS * 86400,))
        return new

    def recent(self, hours: float = 24) -> list[dict[str, Any]]:
        """Items seen in the last ``hours``, newest first."""
        rows = self._db.query("SELECT * FROM email_items WHERE seen_at >= ? ORDER BY seen_at DESC, uid DESC",
                              (time.time() - hours * 3600,))
        return [{"from": r["sender"], "subject": r["subject"], "date": r["date"], "category": r["category"],
                 "summary": r["summary"], "package": json.loads(r["package"]) if r["package"] else None,
                 "bill": json.loads(r["bill"]) if r["bill"] else None} for r in rows]

    def digest(self, hours: float = 24) -> dict[str, Any]:
        """Compact grouping for Alfred (and the briefing): urgent, needs_reply, packages, bills, fyi."""
        items = self.recent(hours)
        short = lambda i: {"from": i["from"], "subject": i["subject"], "summary": i["summary"]}  # noqa: E731
        return {
            "hours": hours,
            "urgent": [short(i) for i in items if i["category"] == "urgent"],
            "needs_reply": [short(i) for i in items if i["category"] == "needs_reply"],
            "packages": [{**i["package"], "from": i["from"]} for i in items if i["package"]],
            "bills": [{**i["bill"], "from": i["from"]} for i in items if i["bill"]],
            "fyi": [i["summary"] for i in items if i["category"] == "fyi"][:10],
        }
