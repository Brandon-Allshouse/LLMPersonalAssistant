"""Tests for the recipes agent. The gateway is faked; no model is called."""

from __future__ import annotations

import importlib
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def recipe_json(extra_ingredient: dict | None = None) -> dict:
    ings = [
        {"name": "boneless skinless chicken breast", "quantity": 1, "unit": "lb", "section": "meat_seafood",
         "pantry_staple": False, "note": "pounded thin"},
        {"name": "marinara sauce", "quantity": 2, "unit": "cup", "section": "pantry", "pantry_staple": False, "note": ""},
        {"name": "mozzarella", "quantity": 1, "unit": "cup", "section": "dairy_eggs", "pantry_staple": False, "note": ""},
        {"name": "salt", "quantity": None, "unit": "", "section": "spices", "pantry_staple": True, "note": "to taste"},
    ]
    if extra_ingredient:
        ings.append(extra_ingredient)
    return {"title": "Chicken Parmesan", "servings": 2, "prep_min": 15, "cook_min": 25, "ingredients": ings,
            "steps": ["Bread the chicken.", "Fry until golden.", "Top with sauce and cheese; bake."],
            "substitutions": []}


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
    monkeypatch.setenv("AGENT_NAME", "recipes")
    monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
    monkeypatch.delenv("SPOONACULAR_API_KEY", raising=False)  # default: no key -> written recipes
    monkeypatch.syspath_prepend(str(AGENT_DIR))
    for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        sys.modules.pop(m)
    return importlib.import_module("app.main")


def _fake(mod, monkeypatch, *outputs: dict) -> list:
    calls, queue = [], list(outputs)

    async def complete(messages, **kw):
        calls.append((messages, kw))
        return {"text": json.dumps(queue.pop(0))}

    monkeypatch.setattr(mod.agent.gateway, "complete", complete)
    return calls


def _ask(mod, type_: str, payload: dict, owner: dict | None = None) -> dict:
    body = {"task_id": "t1", "type": type_, "payload": payload,
            "context": {"owner": owner or {"default_servings": 2, "food_preferences": []}}}
    return TestClient(mod.app).post("/task", json=body, headers=AUTH).json()


def test_recipe(mod, monkeypatch) -> None:
    calls = _fake(mod, monkeypatch, recipe_json())
    r = _ask(mod, "recipe", {"dish": "chicken parm"})
    assert r["status"] == "ok"
    rec = r["result"]["recipe"]
    assert rec["title"] == "Chicken Parmesan" and len(rec["ingredients"]) == 4
    assert rec["ingredients"][3]["quantity"] is None and rec["ingredients"][3]["pantry_staple"] is True
    _, kw = calls[0]
    assert kw["tier"] == "small" and kw["json_schema"]["required"] and kw["cache_key"] == "recipes"
    assert "Servings: 2" in calls[0][0][0]["content"]


def test_preference_violation_retries_once(mod, monkeypatch) -> None:
    bad = recipe_json({"name": "cremini mushrooms", "quantity": 8, "unit": "oz", "section": "produce",
                       "pantry_staple": False, "note": "sliced"})
    good = recipe_json()
    good["substitutions"] = ["zucchini instead of mushrooms"]
    calls = _fake(mod, monkeypatch, bad, good)
    owner = {"default_servings": 2, "food_preferences": ["no mushrooms"]}
    r = _ask(mod, "recipe", {"dish": "chicken parm with mushrooms"}, owner)
    assert len(calls) == 2 and "cremini mushrooms" in calls[1][0][0]["content"]
    assert not any("mushroom" in i["name"] for i in r["result"]["recipe"]["ingredients"])
    assert "no mushrooms" in calls[0][0][0]["content"]
    assert r["confidence"] > 0.5


def test_persistent_violation_is_flagged(mod, monkeypatch) -> None:
    bad = recipe_json({"name": "mushrooms", "quantity": 8, "unit": "oz", "section": "produce",
                       "pantry_staple": False, "note": ""})
    _fake(mod, monkeypatch, bad, bad)
    r = _ask(mod, "recipe", {"dish": "x"}, {"food_preferences": ["I don't eat mushrooms"]})
    assert r["result"]["recipe"]["preference_conflicts"] == ["mushrooms"] and r["confidence"] < 0.5


def test_servings_from_payload(mod, monkeypatch) -> None:
    calls = _fake(mod, monkeypatch, {**recipe_json(), "servings": 4})
    r = _ask(mod, "recipe", {"dish": "chili", "servings": 4})
    assert "Servings: 4" in calls[0][0][0]["content"] and r["result"]["recipe"]["servings"] == 4


def test_ideas(mod, monkeypatch) -> None:
    _fake(mod, monkeypatch, {"ideas": [{"title": "Chicken fried rice", "why": "uses both", "missing": ["soy sauce"]}]})
    r = _ask(mod, "ideas", {"ingredients": "chicken, rice"})
    assert r["status"] == "ok" and r["result"]["ideas"][0]["title"] == "Chicken fried rice"


def test_missing_dish_asks(mod) -> None:
    assert _ask(mod, "recipe", {})["status"] == "needs_clarification"


@pytest.mark.parametrize("prefs,terms", [
    (["no mushrooms"], ["mushroom"]),
    (["I don't eat pork or shellfish"], ["pork", "bacon", "shellfish", "shrimp", "crab"]),
    (["allergic to peanuts"], ["peanut"]),
    (["vegetarian"], None),
])
def test_banned_terms(mod, prefs, terms) -> None:
    prefs_mod = importlib.import_module("app.prefs")
    got = prefs_mod.banned_terms(prefs)
    if terms is None:
        assert "chicken" in got and "beef" in got
    else:
        assert set(terms) <= set(got), got


@pytest.mark.parametrize("prefs,must,must_not", [
    (["no dairy"], ["milk", "cheese", "butter"], []),
    (["dairy-free"], ["milk", "cheese"], []),
    (["Gluten free."], ["flour", "pasta"], []),
    (["allergic to nuts"], ["peanut", "almond", "walnut"], ["nut"]),
    (["pescatarian"], ["chicken", "beef"], ["salmon", "shrimp", "fish"]),
    (["no red meat"], ["beef", "lamb", "bacon"], ["chicken"]),
])
def test_banned_terms_expand_categories(mod, prefs, must, must_not) -> None:
    """A category word ("dairy", "nuts") must catch the ingredients it covers: an allergy can't slip through."""
    got = importlib.import_module("app.prefs").banned_terms(prefs)
    assert set(must) <= set(got) and not set(must_not) & set(got), got


def test_nut_allergy_catches_almonds_not_nutmeg(mod) -> None:
    prefs_mod = importlib.import_module("app.prefs")
    terms = prefs_mod.banned_terms(["allergic to nuts", "no dairy"])
    ings = [{"name": "ground nutmeg"}, {"name": "sliced almonds"}, {"name": "whole milk"}]
    assert prefs_mod.conflicts(ings, terms) == ["sliced almonds", "whole milk"]


# ------------------------------------------------------------ published recipes (Spoonacular)
def api_recipe(rid: int, title: str, score: float, likes: int, servings: int = 4,
               ingredients: list | None = None, steps: bool = True) -> dict:
    """One complexSearch result in Spoonacular's shape."""
    ings = ingredients or [
        {"nameClean": "chicken breast", "amount": 2, "unit": "lb", "aisle": "Meat", "meta": ["boneless"]},
        {"nameClean": "marinara sauce", "amount": 2, "unit": "cups", "aisle": "Pasta and Rice", "meta": []},
        {"nameClean": "mozzarella", "amount": 1, "unit": "cup", "aisle": "Cheese", "meta": []},
        {"nameClean": "salt", "amount": 1, "unit": "tsp", "aisle": "Spices and Seasonings", "meta": []},
    ]
    return {"id": rid, "title": title, "servings": servings, "readyInMinutes": 45, "preparationMinutes": 15,
            "cookingMinutes": -1, "spoonacularScore": score, "aggregateLikes": likes,
            "sourceName": "Some <b>Blog</b>", "sourceUrl": "https://blog.example/chicken-parm",
            "spoonacularSourceUrl": f"https://spoonacular.com/recipe-{rid}",
            "extendedIngredients": ings,
            "analyzedInstructions": [{"name": "", "steps": [{"number": 1, "step": "Bread the <i>chicken</i>."},
                                                            {"number": 2, "step": "Bake &amp; serve."}]}]
            if steps else []}


def _api(results: list, status: int = 200, seen: list | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json={"results": results})
    return httpx.MockTransport(handler)


@pytest.fixture()
def src(mod, monkeypatch):
    source = sys.modules["app.source"]
    source._cache.clear()
    monkeypatch.setenv("SPOONACULAR_API_KEY", "k" * 32)
    return source


def test_more_ratings_beat_a_perfect_score_from_a_few(src) -> None:
    """The owner's example: 5.0 stars from 5 ratings vs 4.7 stars from 500 -> the 500 wins."""
    assert src.weighted_score(94, 500) > src.weighted_score(100, 5)
    assert src.weighted_score(100, 5) < src.weighted_score(90, 60), "a handful of votes can't win on luck"
    assert src.weighted_score(100, 1_000_000) == pytest.approx(1.0, abs=1e-3)
    assert src.weighted_score(50, 0) == pytest.approx(src.PRIOR_SCORE), "no likes: just the prior"


def test_best_recipe_ranks_by_weighted_score_and_scales(src) -> None:
    seen: list = []
    results = [api_recipe(1, "Perfect but obscure", 100, 5), api_recipe(2, "Crowd favourite", 94, 500)]
    r = asyncio.run(src.best_recipe("chicken parm", 2, [], transport=_api(results, seen=seen)))
    assert r["title"] == "Crowd favourite" and r["rating"] == {"score": 94, "likes": 500}
    chicken = next(i for i in r["ingredients"] if i["name"] == "chicken breast")
    assert chicken["quantity"] == 1.0 and r["servings"] == 2, "4-serving recipe halved to 2"
    assert chicken["section"] == "meat_seafood" and chicken["note"] == "boneless"
    salt = next(i for i in r["ingredients"] if i["name"] == "salt")
    assert salt["pantry_staple"] and salt["section"] == "spices"
    assert r["steps"] == ["Bread the chicken.", "Bake & serve."], "HTML stripped, entities decoded"
    assert "<" not in " ".join(r["steps"]) and r["source"]["name"] == "Some Blog"
    assert r["prep_min"] == 15 and r["cook_min"] == 30, "cook time derived when the API gives -1"
    req = seen[0]
    assert req.headers["x-api-key"] == "k" * 32 and "k" * 32 not in str(req.url), "key only in a header"
    assert req.url.host == "api.spoonacular.com"


def test_preferences_filter_candidates_and_are_sent_as_exclusions(src) -> None:
    seen: list = []
    shroom = api_recipe(1, "Mushroom chicken", 99, 5000, ingredients=[
        {"nameClean": "mushrooms", "amount": 1, "unit": "cup", "aisle": "Produce"},
        {"nameClean": "chicken", "amount": 1, "unit": "lb", "aisle": "Meat"}])
    plain = api_recipe(2, "Plain chicken", 80, 40)
    r = asyncio.run(src.best_recipe("chicken", 2, ["mushroom"], transport=_api([shroom, plain], seen=seen)))
    assert r["title"] == "Plain chicken", "a banned ingredient disqualifies even the top-rated recipe"
    assert seen[0].url.params["excludeIngredients"] == "mushroom"


def test_unusable_results_give_none(src) -> None:
    results = [api_recipe(1, "No steps", 99, 999, steps=False)]
    assert asyncio.run(src.best_recipe("x", 2, [], transport=_api(results))) is None


@pytest.mark.parametrize("status,reason", [(402, "quota"), (401, "key"), (500, "HTTP 500")])
def test_api_errors_raise_source_unavailable(src, status, reason) -> None:
    with pytest.raises(src.SourceUnavailable, match=reason):
        asyncio.run(src.best_recipe("x", 2, [], transport=_api([], status=status)))


def test_no_key_is_unavailable(src, monkeypatch) -> None:
    monkeypatch.delenv("SPOONACULAR_API_KEY")
    with pytest.raises(src.SourceUnavailable, match="not set"):
        asyncio.run(src.best_recipe("x", 2, []))


def test_search_is_cached_per_dish(src) -> None:
    seen: list = []
    t = _api([api_recipe(1, "A", 90, 100)], seen=seen)
    asyncio.run(src.best_recipe("Chili", 2, [], transport=t))
    again = asyncio.run(src.best_recipe("chili ", 6, [], transport=t))
    assert len(seen) == 1 and again["servings"] == 6, "second ask reuses the search, rescaled"


def test_unsafe_links_are_dropped(src) -> None:
    bad = api_recipe(1, "A", 90, 100)
    bad["sourceUrl"] = "javascript:alert(1)"
    bad["spoonacularSourceUrl"] = "https://x.example/a) [click](https://evil.example"
    r = asyncio.run(src.best_recipe("a", 2, [], transport=_api([bad])))
    assert "url" not in r["source"] and "via_url" not in r["source"]


def test_recipe_task_uses_published_recipe_without_model(mod, src, monkeypatch) -> None:
    async def fake_best(dish, servings, banned):
        return await src.best_recipe(dish, servings, banned, transport=_api([api_recipe(7, "Chicken Parm", 92, 3100)]))
    monkeypatch.setattr(mod, "best_recipe", fake_best)
    calls = _fake(mod, monkeypatch)
    out = _ask(mod, "recipe", {"dish": "chicken parm"})
    assert out["status"] == "ok", out
    r = out["result"]["recipe"]
    assert r["title"] == "Chicken Parm" and r["source"]["url"].startswith("https://")
    assert "3,100 likes" in out["speakable"] and calls == [], "no model call for a published recipe"


def test_recipe_task_falls_back_to_writing_when_search_fails(mod, src, monkeypatch) -> None:
    async def broken(dish, servings, banned):
        raise src.SourceUnavailable("daily quota used up")
    monkeypatch.setattr(mod, "best_recipe", broken)
    calls = _fake(mod, monkeypatch, recipe_json())
    out = _ask(mod, "recipe", {"dish": "chicken parm"})
    assert out["status"] == "ok" and len(calls) == 1 and "source" not in out["result"]["recipe"]
