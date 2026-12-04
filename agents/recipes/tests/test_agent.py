"""Tests for the recipes agent. The gateway is faked; no model is called."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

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
