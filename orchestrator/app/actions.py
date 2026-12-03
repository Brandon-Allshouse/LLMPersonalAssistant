"""The fixed allowlist of actions Alfred can run after the owner approves (spec section 8, item 6).

Agents never act on the world; they may only *propose* one of these, and only
if the action is listed in their manifest's ``proposed_actions``. Each action
validates its own parameters with a strict pydantic model before running.
``restart_container`` and ``prune_images`` arrive with the caretaker (Phase 8).
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .reminders import ReminderStore
from .shopping import SECTIONS, ShoppingList


class ActionError(ValueError):
    """Unknown action or invalid parameters."""


class _ShopItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    quantity: float | None = Field(default=None, ge=0)
    unit: str = Field(default="", max_length=20)
    section: str = "other"


class AddToShoppingList(BaseModel):
    """Params for ``add_to_shopping_list``."""

    model_config = ConfigDict(extra="forbid")
    items: list[_ShopItem] = Field(min_length=1, max_length=60)


class CreateReminder(BaseModel):
    """Params for ``create_reminder``."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=300)
    due_at: str = Field(max_length=40)
    repeat: str = "none"
    lead_time_min: int = Field(default=0, ge=0, le=10080)


class Actions:
    """Runs allowlisted actions.

    Args:
        shopping: Shopping list.
        reminders: Reminder store.
        timezone: Owner's timezone (for reminders).
    """

    def __init__(self, shopping: ShoppingList, reminders: ReminderStore, timezone: str) -> None:
        self._shopping = shopping
        self._reminders = reminders
        self._tz = timezone
        self._registry: dict[str, tuple[type[BaseModel], Callable[[Any], Awaitable[str]]]] = {
            "add_to_shopping_list": (AddToShoppingList, self._add_to_list),
            "create_reminder": (CreateReminder, self._create_reminder),
        }

    @property
    def names(self) -> list[str]:
        """Allowlisted action names."""
        return sorted(self._registry)

    def validate(self, action: str, params: dict[str, Any]) -> BaseModel:
        """Check the action exists and its params are valid.

        Raises:
            ActionError: Otherwise.
        """
        if action not in self._registry:
            raise ActionError(f"action {action!r} is not allowlisted")
        try:
            return self._registry[action][0].model_validate(params)
        except ValidationError as exc:
            raise ActionError(f"invalid params for {action}: {exc.error_count()} error(s)") from exc

    def describe(self, action: str, params: dict[str, Any]) -> str:
        """One line for the approval prompt."""
        if action == "add_to_shopping_list":
            names = [i.get("name", "?") for i in params.get("items", [])]
            return f"Add {len(names)} item(s) to the shopping list: {', '.join(names[:8])}" + ("…" if len(names) > 8 else "")
        if action == "create_reminder":
            return f"Create a reminder: {params.get('text', '?')} at {params.get('due_at', '?')}"
        return action

    async def run(self, action: str, params: dict[str, Any]) -> str:
        """Validate and run; returns a short result line.

        Raises:
            ActionError: Unknown action or invalid params.
        """
        model = self.validate(action, params)
        return await self._registry[action][1](model)

    async def _add_to_list(self, p: AddToShoppingList) -> str:
        items = self._shopping.add_many([{**i.model_dump(), "section": i.section if i.section in SECTIONS
                                          else "other"} for i in p.items], source="action")
        return f"Added {len(items)} item(s) to the shopping list."

    async def _create_reminder(self, p: CreateReminder) -> str:
        try:
            rem = self._reminders.add(p.text, p.due_at, self._tz, p.repeat, p.lead_time_min)
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        return f"Reminder #{rem.id} set for {rem.local_due():%a %d %b %H:%M}."
