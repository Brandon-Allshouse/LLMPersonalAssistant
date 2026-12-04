"""Phase 4: shopping list merging, preferences, approvals/actions, recipe cards, least-privilege context."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from alfred_agent.protocol import ProposedAction, TaskResponse, TaskStatus
from app.actions import ActionError, Actions
from app.agent_registry import AgentInfo
from app.approvals import Approvals
from app.audit import AuditLog
from app.db import Database
from app.discord_bot import parse_button
from app.memory import PreferenceStore
from app.reminders import ReminderStore
from app.router import Alfred
from app.shopping import ShoppingList, norm_name, norm_unit, render_recipe

TZ = "America/New_York"
RECIPE = {"title": "Chicken Parmesan", "servings": 2, "prep_min": 15, "cook_min": 25,
          "ingredients": [
              {"name": "chicken breast", "quantity": 1, "unit": "lb", "section": "meat_seafood", "pantry_staple": False},
              {"name": "eggs", "quantity": 2, "unit": "", "section": "dairy_eggs", "pantry_staple": False},
              {"name": "olive oil", "quantity": 2, "unit": "tbsp", "section": "pantry", "pantry_staple": True},
              {"name": "salt", "quantity": None, "unit": "", "section": "spices", "pantry_staple": True}],
          "steps": ["Bread.", "Fry.", "Bake."], "substitutions": ["zucchini for mushrooms"]}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "a.db")


# ---------------------------------------------------------------- shopping
def test_normalisation() -> None:
    assert norm_name("  Eggs ") == "egg" and norm_name("tomatoes") == "tomato" and norm_name("Berries") == "berry"
    assert norm_name("glass noodles") == "glass noodle" and norm_name("asparagus") == "asparagus"
    assert norm_unit("Tablespoons") == "tbsp" and norm_unit("count") == "" and norm_unit("lbs") == "lb"


def test_merge_same_unit(db) -> None:
    sl = ShoppingList(db)
    sl.add("eggs", 2, "", "dairy_eggs")
    item = sl.add("Egg", 3, "count", "dairy_eggs")
    assert item.quantity == 5 and len(sl.items()) == 1 and item.line() == "Eggs: 5"


def test_different_units_stay_separate(db) -> None:
    sl = ShoppingList(db)
    sl.add("milk", 1, "cup", "dairy_eggs")
    sl.add("milk", 1, "l", "dairy_eggs")
    assert len(sl.items()) == 2


def test_no_quantity_merges(db) -> None:
    sl = ShoppingList(db)
    sl.add("salt", None)
    sl.add("Salt", None)
    sl.add("salt", 1, "")
    assert len(sl.items()) == 1 and sl.items()[0].quantity == 1


def test_grouped_render_and_remove(db) -> None:
    sl = ShoppingList(db)
    sl.add_many([{"name": "apples", "quantity": 3, "section": "produce"},
                 {"name": "bread", "section": "bakery"}, {"name": "", "section": "x"}])
    text = sl.render()
    assert text.index("Produce") < text.index("Bakery") and "Apples: 3" in text
    assert sl.remove("apple") == 1 and sl.clear() == 1 and sl.render() == "The shopping list is empty."


def test_recipe_to_list_skip_staples(db) -> None:
    sl = ShoppingList(db)
    rid = sl.save_recipe(RECIPE)
    added = sl.add_recipe(rid, skip_staples=True)
    assert {i.name for i in added} == {"Chicken breast", "Eggs"}
    sl.add_recipe(rid, skip_staples=False)
    eggs = [i for i in sl.items() if i.name == "Eggs"][0]
    assert eggs.quantity == 4, "the same recipe twice merges"
    assert sl.add_recipe(9999, False) is None


def test_render_recipe() -> None:
    text = render_recipe(RECIPE)
    assert "## Chicken Parmesan" in text and "1. Bread." in text and "zucchini" in text
    assert text.index("Meat") < text.index("Dairy") < text.index("Pantry")


# ------------------------------------------------------------- preferences
def test_preferences(db) -> None:
    p = PreferenceStore(db)
    a = p.add("no mushrooms", "food")
    assert p.add("No Mushrooms", "food")["id"] == a["id"]
    p.add("likes jazz", "general")
    assert p.food(["no cilantro", "No mushrooms"]) == ["no cilantro", "No mushrooms"]
    assert p.remove(a["id"]) and p.food() == []
    with pytest.raises(ValueError):
        p.add("x", "music")


# ------------------------------------------------------- approvals/actions
@pytest.fixture()
def approvals(db):
    sl, rs = ShoppingList(db), ReminderStore(db)
    return Approvals(db, Actions(sl, rs, TZ), AuditLog(db)), sl


def test_approve_runs_action_once(approvals) -> None:
    ap, sl = approvals
    a = ap.create("add_to_shopping_list", {"items": [{"name": "milk", "quantity": 1, "unit": "l"}]}, "low", "test")
    assert "Add 1 item" in ap.describe(a)
    assert "Added 1" in run(ap.decide(a.id, True))
    assert "already approved" in run(ap.decide(a.id, True))
    assert len(sl.items()) == 1


def test_deny_changes_nothing(approvals) -> None:
    ap, sl = approvals
    a = ap.create("add_to_shopping_list", {"items": [{"name": "milk"}]}, "", "test")
    assert "Declined" in run(ap.decide(a.id, False)) and sl.items() == []


def test_unknown_or_bad_actions_rejected(approvals) -> None:
    ap, _ = approvals
    with pytest.raises(ActionError):
        ap.create("rm_rf", {}, "", "test")
    with pytest.raises(ActionError):
        ap.create("add_to_shopping_list", {"items": [], "extra": 1}, "", "test")


def test_approvals_expire(db) -> None:
    clock = SimpleNamespace(t=1_000_000.0)
    ap = Approvals(db, Actions(ShoppingList(db), ReminderStore(db), TZ), AuditLog(db), clock=lambda: clock.t)
    a = ap.create("add_to_shopping_list", {"items": [{"name": "milk"}]}, "", "test")
    clock.t += 24 * 3600 + 1
    assert "expired" in run(ap.decide(a.id, True)) and ap.pending() == []


# ------------------------------------------------------------------ router
def _info(name: str, ctx: list[str], **kw) -> AgentInfo:
    return AgentInfo(name=name, description=f"{name} agent for tests", task_types=kw.get("task_types", ["recipe"]),
                     url="x", model_tier="small", output_schema={}, egress=[],
                     proposed_actions=kw.get("proposed_actions", []), schedule=[], healthy=True, owner_context=ctx)


class Registry:
    def __init__(self, response: TaskResponse) -> None:
        self.agents = {"recipes": _info("recipes", ["food_preferences", "default_servings"]),
                       "weather": _info("weather", ["location", "units", "timezone"], task_types=["current"])}
        self.response = response
        self.contexts: dict = {}

    async def dispatch(self, name, task_type, payload=None, context=None):
        self.contexts[name] = context
        return self.response


class Gateway:
    def __init__(self, tool_name: str, tool_input: dict) -> None:
        self.calls: list = []
        self._tool = (tool_name, tool_input)

    async def complete(self, caller, **kw):
        self.calls.append(kw)
        if len(self.calls) == 1:
            block = {"type": "tool_use", "id": "tu1", "name": self._tool[0], "input": self._tool[1]}
            return SimpleNamespace(content=[block], stop_reason="tool_use", text="")
        return SimpleNamespace(content=[{"type": "text", "text": "Here you are."}], stop_reason="end_turn",
                               text="Here you are.")


OWNER = {"address_as": "Master Brandon", "timezone": TZ, "location": {"name": "New Castle, PA"},
         "units": {"temperature": "fahrenheit"}, "food_preferences": ["no cilantro"], "recipes": {"default_servings": 2}}


def _alfred(db, gw, reg) -> Alfred:
    shopping, rs = ShoppingList(db), ReminderStore(db)
    return Alfred(gw, reg, db, AuditLog(db), OWNER, "persona", reminders=rs, prefs=PreferenceStore(db),
                  shopping=shopping, approvals=Approvals(db, Actions(shopping, rs, TZ), AuditLog(db)))


def test_owner_context_is_least_privilege(db) -> None:
    alfred = _alfred(db, Gateway("x", {}), Registry(TaskResponse(task_id="t", status=TaskStatus.OK)))
    alfred.prefs.add("no mushrooms")
    recipes, weather = alfred.task_context("recipes").owner, alfred.task_context("weather").owner
    assert recipes == {"food_preferences": ["no cilantro", "no mushrooms"], "default_servings": 2}
    assert "food_preferences" not in weather and weather["location"]["name"] == "New Castle, PA"
    assert set(alfred.task_context("unknown").owner) == {"address_as", "timezone"}


def test_recipe_becomes_card_and_model_gets_summary(db) -> None:
    reg = Registry(TaskResponse(task_id="t", status=TaskStatus.OK, result={"kind": "recipe", "recipe": RECIPE}))
    gw = Gateway("agent_recipes", {"task_type": "recipe", "payload": {"dish": "chicken parm"}})
    reply = run(_alfred(db, gw, reg).respond("I want to eat chicken parm"))
    assert reply.text == "Here you are." and reply.cards[0].kind == "recipe"
    assert "## Chicken Parmesan" in reply.cards[0].text
    sent = json.loads(gw.calls[1]["messages"][-1]["content"][0]["content"])
    assert sent["result"]["ingredients"] == 4 and "steps" not in json.dumps(sent), "model doesn't get the full recipe"
    assert ShoppingList(db).get_recipe(reply.cards[0].ref)["title"] == "Chicken Parmesan"


def test_proposed_action_becomes_approval_card(db) -> None:
    pa = ProposedAction(action="add_to_shopping_list", params={"items": [{"name": "milk"}]}, reason="low on milk")
    reg = Registry(TaskResponse(task_id="t", status=TaskStatus.PROPOSES_ACTION, proposed_action=pa))
    reply = run(_alfred(db, Gateway("agent_recipes", {"task_type": "recipe"}), reg).respond("check the fridge"))
    assert reply.cards[0].kind == "approval" and "milk" in reply.cards[0].text
    assert ShoppingList(db).items() == [], "nothing happens before approval"


def test_builtin_preference_and_shopping_tools(db) -> None:
    gw = Gateway("remember_preference", {"text": "no mushrooms", "category": "food"})
    alfred = _alfred(db, gw, Registry(TaskResponse(task_id="t", status=TaskStatus.OK)))
    run(alfred.respond("I don't eat mushrooms"))
    assert "no mushrooms" in alfred.owner_facts()["food_preferences"]
    gw2 = Gateway("shopping_list_add", {"items": [{"name": "eggs", "quantity": 2}, {"name": "eggs", "quantity": 3}]})
    alfred2 = _alfred(db, gw2, Registry(TaskResponse(task_id="t", status=TaskStatus.OK)))
    run(alfred2.respond("add eggs"))
    assert [i.line() for i in alfred2.shopping.items()] == ["Eggs: 5"]
    names = [t["name"] for t in alfred2.tools()]
    assert names[:2] == ["agent_recipes", "agent_weather"] and "shopping_list_show" in names


@pytest.mark.parametrize("cid,expected", [
    ("recipe:4:all", ("recipe", 4, "all")), ("recipe:4:nostaples", ("recipe", 4, "nostaples")),
    ("apr:9:yes", ("apr", 9, "yes")), ("apr:9:maybe", None), ("recipe:4:rm", None), ("x:1:yes", None),
])
def test_parse_button(cid, expected) -> None:
    assert parse_button(cid) == expected


@pytest.mark.parametrize("q,unit,expected", [
    (0.25, "cup", "¼ cup"), (1.5, "cup", "1½ cups"), (2, "clove", "2 cloves"), (3, "", "3"),
    (0.333, "tsp", "⅓ tsp"), (1.4, "lb", "1.4 lb"), (None, "", ""), (1, "can", "1 can"),
])
def test_fmt_qty(q, unit, expected) -> None:
    from app.shopping import fmt_qty
    assert fmt_qty(q, unit) == expected


def test_render_recipe_credits_published_source() -> None:
    """A published recipe shows score, likes and source links; untrusted text can't format the card."""
    found = dict(RECIPE, rating={"score": 92, "likes": 3100},
                 source={"name": "Blog *of* [doom](https://evil.example)", "url": "https://blog.example/parm",
                         "via_url": "https://spoonacular.com/parm-7"})
    text = render_recipe(found)
    assert "⭐ 92/100 from 3,100 likes" in text
    assert "(<https://blog.example/parm>)" in text and "via [spoonacular](<https://spoonacular.com/parm-7>)" in text
    assert "\\*of\\*" in text and "\\[doom\\]" in text, "source name is escaped"
    bad = dict(found, source={"name": "X", "url": "javascript:alert(1)"})
    assert "javascript" not in render_recipe(bad)
    assert "⭐" not in render_recipe(RECIPE), "a written recipe has no credit line"
