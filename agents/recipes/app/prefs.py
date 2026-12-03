"""Food-preference checks, done in code so a model slip can't put mushrooms on the plate.

``banned_terms`` turns preferences like "no mushrooms", "I don't eat pork",
"allergic to peanuts" or "vegetarian" into ingredient words to avoid;
``conflicts`` finds any of them in a recipe's ingredients.
"""

from __future__ import annotations

import re
from typing import Any

MEATS = ["beef", "pork", "chicken", "turkey", "lamb", "veal", "bacon", "ham", "sausage", "prosciutto",
         "pepperoni", "salami", "duck", "anchov", "fish", "salmon", "tuna", "shrimp", "crab", "lobster",
         "clam", "mussel", "scallop", "gelatin"]
ANIMAL = MEATS + ["milk", "cheese", "butter", "cream", "yogurt", "egg", "honey", "mayonnaise", "parmesan"]

_PATTERNS = [
    r"\bno\s+(.+)", r"\bdon'?t\s+(?:eat|like|want)\s+(.+)", r"\bdo\s+not\s+(?:eat|like|want)\s+(.+)",
    r"\ballergic\s+to\s+(.+)", r"\bavoid(?:s|ing)?\s+(.+)", r"\bhate[s]?\s+(.+)", r"\bdislike[s]?\s+(.+)",
    r"\bwithout\s+(.+)", r"\bcan'?t\s+(?:eat|have)\s+(.+)",
]


def singular(word: str) -> str:
    """Crude singular for matching ("mushrooms" -> "mushroom", "tomatoes" -> "tomato")."""
    w = word.strip().lower()
    if w.endswith("oes"):
        return w[:-2]
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def banned_terms(preferences: list[str]) -> list[str]:
    """Ingredient words the owner avoids, from free-text preferences."""
    terms: list[str] = []
    for pref in preferences:
        p = pref.lower().strip().rstrip(".!")
        if re.search(r"\bvegan\b", p):
            terms += ANIMAL
            continue
        if re.search(r"\b(vegetarian|no meat|don'?t eat meat)\b", p):
            terms += MEATS
            continue
        for pat in _PATTERNS:
            m = re.search(pat, p)
            if m:
                for item in re.split(r",|\band\b|\bor\b|/", m.group(1)):
                    item = re.sub(r"\b(any|anything with|foods? with|please|at all|ever)\b", "", item).strip()
                    if item:
                        terms.append(singular(item))
                break
    return sorted({t for t in terms if len(t) >= 3})


def conflicts(ingredients: list[dict[str, Any]], terms: list[str]) -> list[str]:
    """Ingredient names that contain an avoided term (word-prefix match)."""
    found = []
    for ing in ingredients:
        text = f"{ing.get('name', '')} {ing.get('note', '')}".lower()
        for t in terms:
            if re.search(rf"\b{re.escape(t)}", text):
                found.append(ing.get("name", ""))
                break
    return found
