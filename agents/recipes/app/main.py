"""recipes agent: finds well-rated published recipes, or writes one, and suggests dishes.

* ``recipe``: first the best-rated published recipe from Spoonacular that fits
  the owner's food preferences (ranked by score *and* number of likes, see
  :mod:`app.source`), scaled to the servings asked; no model call is needed.
  If no key is configured, the API fails or nothing fits, the small model
  writes one instead: one structured-output call returning title, servings,
  times, every ingredient (quantity, unit, store section, pantry-staple flag)
  and steps. Food preferences are **checked in code** either way; a written
  recipe that slips gets one corrective retry, and any conflict that remains
  is reported.
* ``ideas``: up to three dishes from ingredients on hand (small model).

Alfred owns the shopping list and formats the recipe card; this agent only
returns data. Its only internet access is api.spoonacular.com, via the egress proxy.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, TaskStatus, setup_logging

from .prefs import banned_terms, conflicts
from .source import SourceUnavailable, best_recipe

setup_logging("agent-recipes")
log = logging.getLogger("agent-recipes")
agent = Agent.from_env()

SECTIONS = ["produce", "meat_seafood", "dairy_eggs", "bakery", "pantry", "spices", "frozen", "other"]

# Structured-output schemas: types/enums/required only (value limits are
# enforced afterwards by the SDK against schema.json).
RECIPE_MODEL_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "servings", "prep_min", "cook_min", "ingredients", "steps", "substitutions"],
    "properties": {
        "title": {"type": "string"}, "servings": {"type": "integer"},
        "prep_min": {"type": "integer"}, "cook_min": {"type": "integer"},
        "ingredients": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "quantity", "unit", "section", "pantry_staple", "note"],
            "properties": {
                "name": {"type": "string"}, "quantity": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "unit": {"type": "string"}, "section": {"type": "string", "enum": SECTIONS},
                "pantry_staple": {"type": "boolean"}, "note": {"type": "string"}}}},
        "steps": {"type": "array", "items": {"type": "string"}},
        "substitutions": {"type": "array", "items": {"type": "string"}},
    },
}
IDEAS_MODEL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["ideas"],
    "properties": {"ideas": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["title", "why", "missing"],
        "properties": {"title": {"type": "string"}, "why": {"type": "string"},
                       "missing": {"type": "array", "items": {"type": "string"}}}}}},
}


async def _ask(prompt: str, schema: dict[str, Any], cache: bool = True) -> dict[str, Any]:
    """One small-tier structured-output call."""
    try:
        resp = await agent.gateway.complete([{"role": "user", "content": prompt}], system=agent.skill, tier="small",
                                            max_tokens=2048, json_schema=schema,
                                            cache_key="recipes" if cache else None)
        return json.loads(resp["text"])
    except (GatewayError, ValueError, KeyError) as exc:
        raise RuntimeError(f"model call failed: {type(exc).__name__}") from exc


def _clean_recipe(r: dict[str, Any], servings: int) -> dict[str, Any]:
    """Trim model output to the output schema's limits."""
    ings = []
    for i in r.get("ingredients", [])[:60]:
        q = i.get("quantity")
        ing = {"name": str(i.get("name", "")).strip()[:80] or "ingredient",
               "quantity": round(float(q), 3) if isinstance(q, (int, float)) and q >= 0 else None,
               "unit": str(i.get("unit", "")).strip()[:20],
               "section": i.get("section") if i.get("section") in SECTIONS else "other",
               "pantry_staple": bool(i.get("pantry_staple"))}
        if i.get("note"):
            ing["note"] = str(i["note"])[:80]
        ings.append(ing)
    return {"title": str(r.get("title", "Recipe"))[:120], "servings": max(1, min(int(r.get("servings") or servings), 50)),
            "prep_min": max(0, min(int(r.get("prep_min") or 0), 1440)),
            "cook_min": max(0, min(int(r.get("cook_min") or 0), 2880)), "ingredients": ings,
            "steps": [str(s)[:500] for s in r.get("steps", [])][:30] or ["Combine and cook."],
            "substitutions": [str(s)[:200] for s in r.get("substitutions", [])][:10]}


@agent.task("recipe")
async def recipe(req: TaskRequest) -> TaskResult:
    """A full recipe for ``payload.dish``: the best-rated published one, else a written one."""
    dish = str(req.payload.get("dish") or req.payload.get("text") or "").strip()[:200]
    if not dish:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION, result={"question": "Which dish would you like?"},
                          confidence=1.0)
    owner = req.context.owner
    try:
        servings = int(req.payload.get("servings") or owner.get("default_servings") or 2)
    except (TypeError, ValueError):
        servings = 2
    servings = max(1, min(servings, 20))
    prefs = [str(p)[:100] for p in (owner.get("food_preferences") or [])][:20]
    terms = banned_terms(prefs)

    try:
        found = await best_recipe(dish, servings, terms)
    except (SourceUnavailable, ValueError, TypeError, KeyError) as exc:
        # Any trouble with the published-recipe search just means a written recipe instead.
        log.warning("recipe search unavailable, writing one instead",
                    extra={"reason": str(exc) if isinstance(exc, SourceUnavailable) else type(exc).__name__})
        found = None
    if found is not None:
        rating, staples = found["rating"], sum(1 for i in found["ingredients"] if i["pantry_staple"])
        speak = (f"{found['title']} from {found['source']['name']}, scoring {rating['score']} out of 100 "
                 f"with {rating['likes']:,} likes, for {found['servings']}: {len(found['ingredients'])} "
                 f"ingredients, {staples} of them pantry staples.")
        return TaskResult(result={"kind": "recipe", "recipe": found}, speakable=speak, confidence=0.9)

    prompt = (f"Dish: {dish}\nServings: {servings}\n"
              f"Food preferences (absolute): {'; '.join(prefs) if prefs else 'none'}")
    r = _clean_recipe(await _ask(prompt, RECIPE_MODEL_SCHEMA), servings)
    bad = conflicts(r["ingredients"], terms)
    if bad:  # one corrective retry, naming what went wrong
        prompt += f"\nYour previous version used {', '.join(bad)}, which the owner avoids. Replace them."
        r = _clean_recipe(await _ask(prompt, RECIPE_MODEL_SCHEMA, cache=False), servings)
        bad = conflicts(r["ingredients"], terms)
    if bad:
        r["preference_conflicts"] = bad[:10]
    staples = sum(1 for i in r["ingredients"] if i["pantry_staple"])
    speak = f"{r['title']} for {r['servings']}: {len(r['ingredients'])} ingredients, {staples} of them pantry staples."
    return TaskResult(result={"kind": "recipe", "recipe": r}, speakable=speak, confidence=0.4 if bad else 0.85)


@agent.task("ideas")
async def ideas(req: TaskRequest) -> TaskResult:
    """Suggest up to three dishes from ``payload.ingredients``."""
    have = str(req.payload.get("ingredients") or req.payload.get("text") or "").strip()[:300]
    if not have:
        return TaskResult(status=TaskStatus.NEEDS_CLARIFICATION,
                          result={"question": "Which ingredients do you have?"}, confidence=1.0)
    prefs = [str(p)[:100] for p in (req.context.owner.get("food_preferences") or [])][:20]
    out = await _ask(f"Ingredients on hand: {have}\nFood preferences (absolute): {'; '.join(prefs) or 'none'}\n"
                     "Suggest up to three dishes.", IDEAS_MODEL_SCHEMA)
    items = [{"title": str(i.get("title", ""))[:120], "why": str(i.get("why", ""))[:300],
              "missing": [str(m)[:80] for m in i.get("missing", [])][:10]} for i in out.get("ideas", [])[:3]]
    return TaskResult(result={"kind": "ideas", "ideas": items},
                      speakable="; ".join(i["title"] for i in items), confidence=0.8)


app = agent.app
