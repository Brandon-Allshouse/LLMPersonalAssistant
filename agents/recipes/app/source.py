"""Find a well-rated published recipe on Spoonacular instead of writing one.

Why Spoonacular: it is a licensed recipe API. Big recipe sites (Allrecipes and
its sister brands) forbid automated scraping and LLM use of their pages in
their terms, so reading them is not an option.

How a recipe is picked: one ``complexSearch`` call (about 1.6 of the free
plan's 50 daily points) returns the 10 most relevant published recipes with
ingredients and steps. Recipes that break the owner's food preferences
(checked in code with :func:`app.prefs.conflicts`) or lack steps are dropped;
the rest are ranked by :func:`weighted_score`, a Bayesian average that blends
each recipe's quality score with a typical score, weighted by how many people
liked it. So a 99-point recipe with 3 likes loses to an 85-point one with 900
likes: few votes are weak evidence. The winner is scaled to the servings asked.

Security: the API key is read from this agent's own ``.env`` and sent as a
header (never in a URL, so it can't reach a log line); traffic goes only via
the egress proxy, which allows ``api.spoonacular.com`` alone. Everything the
API returns is third-party data: HTML is stripped, every field is capped to
``schema.json``'s limits, and links must be plain http(s) URLs.
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
from typing import Any

import httpx

from .prefs import conflicts

log = logging.getLogger(__name__)

API_URL = "https://api.spoonacular.com/recipes/complexSearch"
CANDIDATES = 10          # relevant results to rank (each costs ~0.085 points)
PRIOR_SCORE = 0.70       # a typical recipe's quality (0-1): where few-vote recipes are pulled toward
PRIOR_LIKES = 50         # likes needed before a recipe's own score counts as much as the prior
CACHE_TTL_S = 24 * 3600  # same dish + preferences reuses the search for a day (saves quota)
CACHE_MAX = 64
TIMEOUT = httpx.Timeout(15.0, connect=5.0)

STAPLES = {"salt", "pepper", "black pepper", "kosher salt", "sea salt", "water", "oil", "olive oil",
           "vegetable oil", "canola oil", "butter", "flour", "all purpose flour", "sugar", "brown sugar",
           "granulated sugar", "baking soda", "baking powder", "vanilla extract", "garlic powder",
           "onion powder", "cooking spray"}

_TAGS = re.compile(r"<[^>]+>")
_SPACE_PUNCT = re.compile(r"\s+([.,;:!?])")
_URL = re.compile(r"^https?://[^\s()<>\[\]]{1,300}$")
_cache: dict[tuple[str, tuple[str, ...]], tuple[float, list[dict[str, Any]]]] = {}


class SourceUnavailable(RuntimeError):
    """The recipe API couldn't be used (no key, quota spent, outage, bad reply)."""


def api_key() -> str:
    """The Spoonacular key from this agent's ``.env`` ("" when not configured)."""
    return os.environ.get("SPOONACULAR_API_KEY", "").strip()


def weighted_score(score_0_100: float, likes: int, prior: float = PRIOR_SCORE, weight: int = PRIOR_LIKES) -> float:
    """Bayesian average of a recipe's quality, trusting it more as likes grow.

    Args:
        score_0_100: The recipe's quality score (Spoonacular's 0-100).
        likes: How many people liked it (the evidence behind the score).
        prior: The score assumed for a recipe with no likes, 0-1.
        weight: Likes at which the recipe's own score and the prior count equally.

    Returns:
        A 0-1 ranking score: ``(weight*prior + likes*score) / (weight + likes)``.
    """
    s = min(max(float(score_0_100 or 0) / 100, 0.0), 1.0)
    n = max(int(likes or 0), 0)
    return (weight * prior + n * s) / (weight + n)


def text(value: Any, limit: int) -> str:
    """Third-party text made plain: HTML tags and entities removed, whitespace collapsed, capped."""
    flat = " ".join(html.unescape(_TAGS.sub(" ", str(value or ""))).split())
    return _SPACE_PUNCT.sub(r"\1", flat)[:limit]  # "the <i>chicken</i>." -> "the chicken."


def safe_url(value: Any) -> str | None:
    """``value`` if it is a plain http(s) URL that can't break Discord markdown, else None."""
    url = str(value or "").strip()
    return url if _URL.match(url) else None


def section(aisle: str, name: str) -> str:
    """Map Spoonacular's store aisle to one of the shopping list's sections."""
    a = aisle.lower()
    if "produce" in a:
        return "produce"
    if "meat" in a or "seafood" in a:
        return "meat_seafood"
    if "dairy" in a or "cheese" in a or "egg" in a:
        return "dairy_eggs"
    if "bakery" in a or "bread" in a:
        return "bakery"
    if "spice" in a:
        return "spices"
    if "frozen" in a:
        return "frozen"
    if a and not any(w in a for w in ("alcohol", "beverage", "health", "household", "not in grocery")):
        return "pantry"
    return "pantry" if name in STAPLES else "other"


def _ingredient(i: dict[str, Any], factor: float) -> dict[str, Any]:
    name = text(i.get("nameClean") or i.get("name"), 80) or "ingredient"
    amount = i.get("amount")
    qty = round(float(amount) * factor, 3) if isinstance(amount, (int, float)) and amount > 0 else None
    aisle = text(i.get("aisle"), 80)
    out = {"name": name, "quantity": qty, "unit": text(i.get("unit"), 20),
           "section": section(aisle, name.lower()),
           "pantry_staple": name.lower() in STAPLES or "spice" in aisle.lower()}
    note = text(", ".join(str(m) for m in (i.get("meta") or [])[:3]), 80)
    if note:
        out["note"] = note
    return out


def _steps(r: dict[str, Any]) -> list[str]:
    steps = [text(s.get("step"), 500) for block in (r.get("analyzedInstructions") or [])
             for s in (block.get("steps") or [])]
    return [s for s in steps if s][:30]


def convert(r: dict[str, Any], servings: int) -> dict[str, Any] | None:
    """One API result as this agent's recipe shape, scaled to ``servings`` (None if unusable)."""
    steps, base = _steps(r), r.get("servings")
    ings = r.get("extendedIngredients") or []
    if not steps or not ings or not isinstance(base, (int, float)) or base <= 0:
        return None
    factor = servings / base
    ready = r.get("readyInMinutes")
    prep, cook = r.get("preparationMinutes"), r.get("cookingMinutes")
    prep = int(prep) if isinstance(prep, (int, float)) and prep > 0 else 0
    if isinstance(cook, (int, float)) and cook > 0:
        cook = int(cook)
    else:
        cook = max(int(ready) - prep, 0) if isinstance(ready, (int, float)) and ready > 0 else 0
    likes = r.get("aggregateLikes", r.get("likes", 0))
    likes = int(likes) if isinstance(likes, (int, float)) and likes > 0 else 0
    score = r.get("spoonacularScore")
    score = float(score) if isinstance(score, (int, float)) else 0.0
    out = {"title": text(r.get("title"), 120) or "Recipe", "servings": max(1, min(servings, 50)),
           "prep_min": min(prep, 1440), "cook_min": min(cook, 2880),
           "ingredients": [_ingredient(i, factor) for i in ings[:60] if isinstance(i, dict)],
           "steps": steps, "substitutions": [],
           "rating": {"score": round(min(max(score, 0.0), 100.0)), "likes": min(likes, 10_000_000)}}
    src = {"name": text(r.get("sourceName") or r.get("creditsText"), 80) or "the web"}
    for key, field in (("url", "sourceUrl"), ("via_url", "spoonacularSourceUrl")):
        url = safe_url(r.get(field))
        if url:
            src[key] = url
    out["source"] = src
    return out


async def _search(dish: str, avoid: list[str], key: str,
                  transport: httpx.AsyncBaseTransport | None = None) -> list[dict[str, Any]]:
    params = {"query": dish, "number": CANDIDATES, "addRecipeInformation": "true",
              "addRecipeInstructions": "true", "instructionsRequired": "true"}
    words = [w for w in (re.sub(r"[^a-z ]", "", t.lower()).strip() for t in avoid) if w][:20]
    if words:
        params["excludeIngredients"] = ",".join(words)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:  # HTTPS_PROXY from env
            resp = await client.get(API_URL, params=params, headers={"x-api-key": key})
    except httpx.HTTPError as exc:
        raise SourceUnavailable(f"network: {type(exc).__name__}") from exc
    if resp.status_code in (401, 403):
        raise SourceUnavailable("API key rejected")
    if resp.status_code == 402:
        raise SourceUnavailable("daily quota used up")
    if resp.status_code != 200:
        raise SourceUnavailable(f"HTTP {resp.status_code}")
    try:
        results = resp.json().get("results")
    except ValueError as exc:
        raise SourceUnavailable("reply was not JSON") from exc
    if not isinstance(results, list):
        raise SourceUnavailable("reply had no results")
    return [r for r in results if isinstance(r, dict)]


async def best_recipe(dish: str, servings: int, banned: list[str],
                      transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any] | None:
    """The best-rated published recipe for ``dish`` that fits the preferences.

    Args:
        dish: What the owner asked for, e.g. "chicken parm".
        servings: Servings to scale to.
        banned: Ingredient words the owner avoids (from :func:`app.prefs.banned_terms`).
        transport: Test hook for a fake HTTP transport.

    Returns:
        The recipe in ``schema.json``'s shape plus ``rating`` and ``source``, or
        None when no published recipe fits (the caller then writes one).

    Raises:
        SourceUnavailable: No key, quota spent, network or API failure.
    """
    key = api_key()
    if not key:
        raise SourceUnavailable("SPOONACULAR_API_KEY not set")
    ck = (dish.lower().strip(), tuple(sorted(banned)))
    hit = _cache.get(ck)
    if hit and hit[0] > time.time():
        results = hit[1]
    else:
        results = await _search(dish, banned, key, transport)
        now = time.time()
        for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
            _cache.pop(k)
        if len(_cache) >= CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[ck] = (now + CACHE_TTL_S, results)

    usable = []
    for r in results:
        rec = convert(r, servings)
        if rec and not conflicts(rec["ingredients"], banned):
            usable.append(rec)
    if not usable:
        return None
    # Stable sort: equal scores keep the API's relevance order.
    usable.sort(key=lambda x: weighted_score(x["rating"]["score"], x["rating"]["likes"]), reverse=True)
    best = usable[0]
    log.info("picked published recipe", extra={"candidates": len(results), "usable": len(usable),
                                               "score": best["rating"]["score"], "likes": best["rating"]["likes"]})
    return best
