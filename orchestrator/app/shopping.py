"""The shopping list and saved recipes (both live in Alfred's own database).

Merging rule (spec section 10.5): an item with the same normalized name and
unit as one already on the list has its quantity added (2 eggs + 3 eggs =
5 eggs). Different units stay as separate lines rather than guessing a
conversion. Items without a quantity ("salt, to taste") merge into one line.

Recipes are saved so the "Add ingredients" buttons keep working after a
restart; only the newest few are kept.
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Iterable

from .db import Database
from .inbox import plain

SECTIONS = ["produce", "meat_seafood", "dairy_eggs", "bakery", "pantry", "spices", "frozen", "other"]
SECTION_LABELS = {"produce": "🥬 Produce", "meat_seafood": "🥩 Meat & seafood", "dairy_eggs": "🧀 Dairy & eggs",
                  "bakery": "🍞 Bakery", "pantry": "🥫 Pantry", "spices": "🧂 Spices", "frozen": "🧊 Frozen",
                  "other": "🛒 Other"}
UNIT_ALIASES = {
    "tablespoon": "tbsp", "tablespoons": "tbsp", "tbsps": "tbsp", "tbs": "tbsp", "t": "tbsp",
    "teaspoon": "tsp", "teaspoons": "tsp", "tsps": "tsp",
    "cups": "cup", "c": "cup", "pound": "lb", "pounds": "lb", "lbs": "lb", "ounce": "oz", "ounces": "oz",
    "gram": "g", "grams": "g", "kilogram": "kg", "kilograms": "kg", "milliliter": "ml", "milliliters": "ml",
    "liter": "l", "liters": "l", "cloves": "clove", "cans": "can", "pinches": "pinch", "slices": "slice",
    "count": "", "whole": "", "each": "", "piece": "", "pieces": "", "pcs": "", "large": "", "medium": "",
}
KEEP_RECIPES = 30
MAX_QUANTITY = 100_000  # model-supplied quantities above this are nonsense

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS shopping_items (
        id INTEGER PRIMARY KEY, key TEXT NOT NULL, name TEXT NOT NULL, quantity REAL, unit TEXT NOT NULL,
        section TEXT NOT NULL, added REAL NOT NULL, source TEXT NOT NULL DEFAULT 'owner')""",
    "CREATE UNIQUE INDEX IF NOT EXISTS shopping_key_unit ON shopping_items(key, unit)",
    """CREATE TABLE IF NOT EXISTS recipes (
        id INTEGER PRIMARY KEY, created REAL NOT NULL, title TEXT NOT NULL, data TEXT NOT NULL)""",
]


def norm_unit(unit: str | None) -> str:
    """Canonical unit ('Tablespoons' -> 'tbsp', 'count' -> '')."""
    u = (unit or "").strip().lower().rstrip(".")
    return UNIT_ALIASES.get(u, u)


def norm_name(name: str) -> str:
    """Matching key: lowercase, single spaces, simple singular ('Eggs' -> 'egg')."""
    n = re.sub(r"\s+", " ", name.strip().lower())
    n = re.sub(r"[^\w\s'-]", "", n)
    words = n.split(" ")
    last = words[-1]
    if last.endswith("oes"):
        last = last[:-2]
    elif last.endswith("ies") and len(last) > 4:
        last = last[:-3] + "y"
    elif last.endswith("s") and not last.endswith(("ss", "us")):
        last = last[:-1]
    return " ".join(words[:-1] + [last])


FRACTIONS = {0.125: "⅛", 0.25: "¼", 0.333: "⅓", 0.5: "½", 0.667: "⅔", 0.75: "¾"}
PLURAL_UNITS = {"clove": "cloves", "can": "cans", "slice": "slices", "cup": "cups", "pinch": "pinches"}


def fmt_qty(q: float | None, unit: str) -> str:
    """'1½ cups', '¼ cup', '3', '' (no quantity)."""
    if q is None:
        return ""
    whole, frac = int(q), round(q - int(q), 3)
    sym = next((v for k, v in FRACTIONS.items() if abs(frac - k) < 0.02), None)
    if frac < 0.02:
        s = str(whole)
    elif sym:
        s = f"{whole if whole else ''}{sym}"
    else:
        s = f"{q:.2f}".rstrip("0").rstrip(".")
    if q > 1 and unit in PLURAL_UNITS:
        unit = PLURAL_UNITS[unit]
    return f"{s} {unit}".strip()


@dataclass
class Item:
    """One shopping-list line."""

    id: int
    name: str
    quantity: float | None
    unit: str
    section: str

    def line(self) -> str:
        """'Eggs: 5' or 'Salt' for display."""
        q = fmt_qty(self.quantity, self.unit)
        return f"{self.name}: {q}" if q else self.name


class ShoppingList:
    """Alfred's shopping list and recipe book.

    Args:
        db: Alfred's database (tables created if missing).
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        for stmt in SCHEMA:
            db.execute(stmt)

    # ----------------------------------------------------------------- items
    def add(self, name: str, quantity: float | None = None, unit: str = "", section: str = "other",
            source: str = "owner") -> Item:
        """Add one item, merging with a matching line (same name and unit).

        Raises:
            ValueError: Empty name, or a quantity that is negative, not finite
                (NaN/infinity from model output) or absurdly large.
            TypeError: A quantity that isn't a number.
        """
        display = re.sub(r"\s+", " ", str(name)).strip()[:80]
        if not display:
            raise ValueError("empty item name")
        if quantity is not None:
            if isinstance(quantity, bool):
                raise TypeError("quantity must be a number")
            quantity = float(quantity)
            if not math.isfinite(quantity) or not 0 <= quantity <= MAX_QUANTITY:
                raise ValueError("quantity out of range")
        unit = norm_unit(unit)[:20]
        section = section if section in SECTIONS else "other"
        key = norm_name(display)
        rows = self._db.query("SELECT * FROM shopping_items WHERE key = ? AND unit = ?", (key, unit))
        if rows:
            old = rows[0]
            if old["quantity"] is None or quantity is None:
                new_q = old["quantity"] if quantity is None else quantity if old["quantity"] is None else None
            else:
                new_q = old["quantity"] + quantity
            self._db.execute("UPDATE shopping_items SET quantity = ? WHERE id = ?", (new_q, old["id"]))
            return self._item(self._db.query("SELECT * FROM shopping_items WHERE id = ?", (old["id"],))[0])
        self._db.execute("INSERT INTO shopping_items(key, name, quantity, unit, section, added, source)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (key, display[:1].upper() + display[1:], quantity, unit, section, time.time(), source[:20]))
        return self._item(self._db.query("SELECT * FROM shopping_items WHERE key = ? AND unit = ?", (key, unit))[0])

    def add_many(self, items: Iterable[dict[str, Any]], source: str = "owner") -> list[Item]:
        """Add several items (skipping malformed ones)."""
        out = []
        for i in items:
            try:
                out.append(self.add(i.get("name", ""), i.get("quantity"), i.get("unit", ""),
                                    i.get("section", "other"), source))
            except (ValueError, TypeError):
                continue
        return out

    def remove(self, name: str) -> int:
        """Remove every line matching ``name`` (any unit). Returns how many."""
        key = norm_name(name)
        n = len(self._db.query("SELECT id FROM shopping_items WHERE key = ?", (key,)))
        self._db.execute("DELETE FROM shopping_items WHERE key = ?", (key,))
        return n

    def clear(self) -> int:
        """Empty the list. Returns how many lines were removed."""
        n = len(self._db.query("SELECT id FROM shopping_items"))
        self._db.execute("DELETE FROM shopping_items")
        return n

    def items(self) -> list[Item]:
        """All lines, by section order then name."""
        rows = self._db.query("SELECT * FROM shopping_items ORDER BY name")
        items = [self._item(r) for r in rows]
        return sorted(items, key=lambda i: (SECTIONS.index(i.section), i.name.lower()))

    def grouped(self) -> dict[str, list[Item]]:
        """Lines grouped by store section, in shopping order."""
        out: dict[str, list[Item]] = {}
        for i in self.items():
            out.setdefault(i.section, []).append(i)
        return out

    def render(self) -> str:
        """The list as Discord text, grouped by section."""
        groups = self.grouped()
        if not groups:
            return "The shopping list is empty."
        parts = []
        for sec, items in groups.items():
            parts.append(f"**{SECTION_LABELS[sec]}**\n" + "\n".join(f"• {i.line()}" for i in items))
        return "\n\n".join(parts)

    @staticmethod
    def _item(r: Any) -> Item:
        return Item(id=r["id"], name=r["name"], quantity=r["quantity"], unit=r["unit"], section=r["section"])

    # --------------------------------------------------------------- recipes
    def save_recipe(self, recipe: dict[str, Any]) -> int:
        """Store a recipe for the add-to-list buttons; keeps the newest few."""
        self._db.execute("INSERT INTO recipes(created, title, data) VALUES (?, ?, ?)",
                         (time.time(), str(recipe.get("title", ""))[:120], json.dumps(recipe)))
        rid = self._db.query("SELECT last_insert_rowid() AS id")[0]["id"]
        self._db.execute("DELETE FROM recipes WHERE id NOT IN (SELECT id FROM recipes ORDER BY id DESC LIMIT ?)",
                         (KEEP_RECIPES,))
        return rid

    def get_recipe(self, rid: int) -> dict[str, Any] | None:
        """A saved recipe, or None if it has been pruned."""
        rows = self._db.query("SELECT data FROM recipes WHERE id = ?", (rid,))
        return json.loads(rows[0]["data"]) if rows else None

    def add_recipe(self, rid: int, skip_staples: bool) -> list[Item] | None:
        """Add a saved recipe's ingredients. None if the recipe is gone."""
        recipe = self.get_recipe(rid)
        if recipe is None:
            return None
        ings = [i for i in recipe.get("ingredients", []) if not (skip_staples and i.get("pantry_staple"))]
        return self.add_many(ings, source="recipe")


def render_recipe(recipe: dict[str, Any]) -> str:
    """A recipe as Discord markdown: ingredients grouped by section, numbered steps."""
    head = f"## {recipe['title']}\nServes {recipe['servings']} · prep {recipe['prep_min']} min · cook {recipe['cook_min']} min"
    groups: dict[str, list[str]] = {}
    for i in recipe["ingredients"]:
        q = fmt_qty(i.get("quantity"), norm_unit(i.get("unit")))
        note = f" ({i['note']})" if i.get("note") else ""
        staple = " ·staple" if i.get("pantry_staple") else ""
        groups.setdefault(i.get("section", "other"), []).append(f"• {q + ' ' if q else ''}{i['name']}{note}{staple}")
    ing = "\n".join(f"**{SECTION_LABELS.get(s, s)}**\n" + "\n".join(lines)
                    for s, lines in sorted(groups.items(), key=lambda kv: SECTIONS.index(kv[0])
                                           if kv[0] in SECTIONS else 99))
    steps = "\n".join(f"{n}. {s}" for n, s in enumerate(recipe["steps"], 1))
    extra = ""
    if recipe.get("substitutions"):
        extra += "\n\n**Swaps for your preferences:** " + "; ".join(recipe["substitutions"])
    if recipe.get("preference_conflicts"):
        extra += "\n\n⚠️ **Check these against your preferences:** " + ", ".join(recipe["preference_conflicts"])
    return f"{head}{_credit(recipe)}\n\n### Ingredients\n{ing}\n\n### Method\n{steps}{extra}"


_LINK = re.compile(r"^https?://[^\s()<>\[\]]{1,300}$")


def _credit(recipe: dict[str, Any]) -> str:
    """The rating and source line for a published recipe ("" for one Alfred wrote).

    The source name comes from a third-party site, so it is escaped with
    :func:`app.inbox.plain`; links are used only if they are plain http(s) URLs
    (already enforced by the recipes agent's output schema) and are wrapped in
    ``<>`` so Discord shows no preview. The "via spoonacular" link is the
    attribution Spoonacular's free plan requires.
    """
    src, rating = recipe.get("source") or {}, recipe.get("rating")
    if not src:
        return ""
    name = plain(src.get("name"), 80) or "the web"
    url = src.get("url") if _LINK.match(str(src.get("url") or "")) else None
    via = src.get("via_url") if _LINK.match(str(src.get("via_url") or "")) else None
    line = f"\n⭐ {rating['score']}/100 from {rating['likes']:,} likes · " if rating else "\n"
    line += f"[{name}](<{url}>)" if url else name
    if via:
        line += f" · via [spoonacular](<{via}>)"
    return line
