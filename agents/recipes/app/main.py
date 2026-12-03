"""recipes agent: writes recipes and suggests dishes, with the small model.

* ``recipe``: one structured-output call returning title, servings, times,
  every ingredient (quantity, unit, store section, pantry-staple flag) and
  steps. Food preferences are passed in and then **checked in code**; if a
  forbidden ingredient slipped in, the agent retries once with the conflict
  named, and reports any that remain.
* ``ideas``: up to three dishes from ingredients on hand.

Alfred owns the shopping list and formats the recipe card; this agent only
returns data and has no internet access.
"""

from __future__ import annotations

import json
from typing import Any

from alfred_agent import Agent, GatewayError, TaskRequest, TaskResult, TaskStatus, setup_logging

from .prefs import banned_terms, conflicts

setup_logging("agent-recipes")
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
    """Write a full recipe for ``payload.dish``, honouring food preferences."""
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
