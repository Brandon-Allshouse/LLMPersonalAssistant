"""Owner preferences Alfred remembers ("I don't eat mushrooms").

Stored in Alfred's database and merged with the static ``food_preferences``
in ``config/owner.yaml``. Only agents whose manifest lists
``food_preferences`` in ``owner_context`` ever see them.
"""

from __future__ import annotations

import time
from typing import Any

from .db import Database

CATEGORIES = ("food", "general")


class PreferenceStore:
    """Remembered owner preferences.

    Args:
        db: Alfred's database (table created if missing).
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        db.execute("CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, text TEXT NOT NULL,"
                   " category TEXT NOT NULL, created REAL NOT NULL)")

    def add(self, text: str, category: str = "food") -> dict[str, Any]:
        """Remember one preference (duplicates ignored).

        Raises:
            ValueError: Empty text or unknown category.
        """
        text = " ".join(str(text).split())[:150]
        if not text:
            raise ValueError("empty preference")
        if category not in CATEGORIES:
            raise ValueError(f"category must be one of {CATEGORIES}")
        rows = self._db.query("SELECT id FROM preferences WHERE lower(text) = lower(?)", (text,))
        if not rows:
            self._db.execute("INSERT INTO preferences(text, category, created) VALUES (?, ?, ?)",
                             (text, category, time.time()))
            rows = self._db.query("SELECT id FROM preferences WHERE lower(text) = lower(?)", (text,))
        return {"id": rows[0]["id"], "text": text, "category": category}

    def remove(self, pid: int) -> bool:
        """Forget one preference by id."""
        found = bool(self._db.query("SELECT id FROM preferences WHERE id = ?", (pid,)))
        self._db.execute("DELETE FROM preferences WHERE id = ?", (pid,))
        return found

    def all(self) -> list[dict[str, Any]]:
        """Every remembered preference, oldest first."""
        return [dict(r) for r in self._db.query("SELECT id, text, category FROM preferences ORDER BY id")]

    def food(self, static: list[str] | None = None) -> list[str]:
        """Food preferences: owner.yaml's list plus remembered ones."""
        out = [str(s) for s in (static or [])]
        out += [p["text"] for p in self.all() if p["category"] == "food"]
        seen, uniq = set(), []
        for p in out:
            if p.lower() not in seen:
                seen.add(p.lower())
                uniq.append(p)
        return uniq
