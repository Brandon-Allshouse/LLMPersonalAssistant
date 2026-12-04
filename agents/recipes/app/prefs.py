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
FISH = ["fish", "salmon", "tuna", "cod", "tilapia", "halibut", "trout", "anchov", "sardine", "mackerel"]
SHELLFISH = ["shrimp", "prawn", "crab", "lobster", "clam", "mussel", "scallop", "oyster", "crawfish", "squid",
             "shellfish"]
PORK = ["pork", "bacon", "ham", "prosciutto", "pancetta", "chorizo", "pepperoni", "salami", "lard", "sausage"]
DAIRY = ["milk", "cheese", "butter", "cream", "yogurt", "parmesan", "mozzarella", "ricotta", "ghee", "whey"]
NUTS = ["almond", "walnut", "cashew", "pecan", "pistachio", "hazelnut", "macadamia", "pine nut"]

# Category words a preference names ("no dairy", "allergic to nuts") that are
# rarely an ingredient name themselves: each expands to the ingredients it
# covers, so "no dairy" catches milk and cheese. "nut" is replaced, not kept,
# because it would match "nutmeg".
GROUPS: dict[str, list[str]] = {
    "dairy": DAIRY + ["dairy"],
    "lactose": DAIRY,
    "nut": NUTS + ["peanut"],
    "tree nut": NUTS,
    "fish": FISH,
    "shellfish": SHELLFISH,
    "seafood": FISH + SHELLFISH,
    "pork": PORK,
    "red meat": ["beef", "lamb", "veal", "steak", "venison", *PORK],
    "gluten": ["wheat", "flour", "bread", "pasta", "spaghetti", "noodle", "barley", "rye", "couscous", "panko",
               "cracker", "soy sauce", "gluten"],
    "egg": ["egg", "mayonnaise"],
}

_PATTERNS = [
    r"\bno\s+(.+)", r"\bdon'?t\s+(?:eat|like|want)\s+(.+)", r"\bdo\s+not\s+(?:eat|like|want)\s+(.+)",
    r"\ballergic\s+to\s+(.+)", r"\bavoid(?:s|ing)?\s+(.+)", r"\bhate[s]?\s+(.+)", r"\bdislike[s]?\s+(.+)",
    r"\bwithout\s+(.+)", r"\bcan'?t\s+(?:eat|have)\s+(.+)",
    r"^([a-z ]+?[- ]free)$",  # "dairy-free", "gluten free"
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
    """Ingredient words the owner avoids, from free-text preferences.

    Args:
        preferences: The owner's food preferences, e.g. ``["no dairy",
            "allergic to nuts", "pescatarian"]``.

    Returns:
        Sorted, de-duplicated lower-case ingredient words (3+ characters).
        Category words such as "dairy" or "shellfish" are expanded via
        ``GROUPS``.
    """
    terms: list[str] = []
    for pref in preferences:
        p = pref.lower().strip().rstrip(".!")
        if re.search(r"\bvegan\b", p):
            terms += ANIMAL
            continue
        if re.search(r"\bpescatarian\b", p):
            terms += [m for m in MEATS if m not in FISH + SHELLFISH + ["anchov"]]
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
                        word = singular(re.sub(r"[- ]free$", "", item).strip())
                        terms += GROUPS.get(word, [word])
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
