"""Meal-plan tasks follow Mealie without undoing what people did (1.6.9)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util
from test_mealie_sync import ORZO_ID, FakeMealie, mealie_entry  # noqa: F401

from custom_components.taskdragon.mealie_client import MealieError
from custom_components.taskdragon.planner import Actor

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
MORNING = datetime(date.today().year + 1, 1, 12, 9, 0)  # a frozen clock has to be ahead of the real one
TOMORROW = (MORNING + timedelta(days=1)).date().isoformat()
SOURCES = ("mealie_prep", "mealie_cook", "leftover")


@pytest.fixture(autouse=True)
def _clock(freezer) -> None:
    freezer.move_to(MORNING.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))


def _evening(freezer) -> None:
    freezer.move_to((MORNING + timedelta(hours=11, minutes=30)).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))


def _meal(entry_id: int, name: str, days: int = 0, entry_type: str = "dinner") -> dict:
    return {"id": entry_id, "date": (MORNING + timedelta(days=days)).date().isoformat(), "entryType": entry_type, "recipe": {"slug": name.lower(), "name": name}}


async def _made(coordinator) -> list[str]:
    return sorted(t["summary"].split(" (Cooked")[0] for t in await coordinator.db.list_tasks() if t["source"] in SOURCES)


async def _one(coordinator, source: str) -> dict:
    [task] = await coordinator.db.list_tasks(source=source)
    return task


async def test_removed_or_replaced_dinner_leaves_no_leftovers(hass, mealie_entry, freezer) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.mealplans = [_meal(1, "Chili"), _meal(2, "Soup")]
    await coordinator.async_sync_mealie()
    mealie.mealplans = [_meal(2, "Soup"), _meal(3, "Chili", 1)]
    await coordinator.async_sync_mealie()
    _evening(freezer)
    await coordinator._check_leftovers()
    assert [s for s in await _made(coordinator) if s.startswith("Eat")] == ["Eat or freeze leftover Soup"]


async def test_two_checks_at_once_make_one_reminder(hass, mealie_entry) -> None:  # noqa: F811
    planner = mealie_entry.runtime_data.planner
    chores = await planner.chores_plan()
    fields = {"plan_id": chores["id"], "summary": "Eat or freeze leftover Soup"}
    await asyncio.gather(*(planner.upsert_generated_task("leftover", "leftover:1", fields) for _ in range(3)))
    assert len(await planner.db.list_tasks(source="leftover")) == 1


async def test_note_on_the_meal_plan_is_not_a_recipe(hass, mealie_entry, freezer) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.mealplans = [{**_meal(5, "x"), "recipe": None, "title": "Eating out"}]
    await coordinator.async_sync_mealie()
    _evening(freezer)
    await coordinator._check_leftovers()
    assert await _made(coordinator) == []


async def test_edits_survive_the_next_sync(hass, mealie_entry) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.recipes["chili"] = {"id": ORZO_ID, "slug": "chili", "name": "Chili", "totalTime": "1 hour"}
    mealie.mealplans = [_meal(1, "Chili", 1)]
    await coordinator.async_sync_mealie()
    cook = await _one(coordinator, "mealie_cook")
    due = dt_util.parse_datetime(cook["due_datetime"])
    await coordinator.planner.save_task({"uid": cook["uid"], "summary": "Cook Chili (double)", "due_datetime": (due - timedelta(hours=2)).isoformat()}, ALEX)
    mealie.recipes["chili"]["totalTime"] = "1 hour 30 minutes"
    await coordinator.async_sync_mealie()
    after = await _one(coordinator, "mealie_cook")
    # The title and time are somebody's; the length isn't, so it follows the recipe (which also starts 30 minutes earlier).
    assert after["summary"] == "Cook Chili (double)" and after["estimated_minutes"] == 90
    assert dt_util.parse_datetime(after["due_datetime"]) == due - timedelta(hours=2, minutes=30)
    # The meal moves a day: so does the time that was set by hand.
    mealie.mealplans = [_meal(1, "Chili", 2)]
    await coordinator.async_sync_mealie()
    moved = await _one(coordinator, "mealie_cook")
    assert dt_util.parse_datetime(moved["due_datetime"]) == due - timedelta(hours=2, minutes=30) + timedelta(days=1)
    assert moved["due_date"] == (MORNING + timedelta(days=2)).date().isoformat() and moved["summary"] == "Cook Chili (double)"


async def test_untouched_task_follows_the_recipe(hass, mealie_entry) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.recipes = {name.lower(): {"id": ORZO_ID, "slug": name.lower(), "name": name} for name in ("Chili", "Soup")}
    mealie.mealplans = [_meal(1, "Chili", 1)]
    await coordinator.async_sync_mealie()
    before = await _one(coordinator, "mealie_cook")
    mealie.mealplans = [_meal(1, "Soup", 2)]
    await coordinator.async_sync_mealie()
    after = await _one(coordinator, "mealie_cook")
    assert after["uid"] == before["uid"] and after["summary"] == "Cook Soup"
    assert dt_util.parse_datetime(after["due_datetime"]) - dt_util.parse_datetime(before["due_datetime"]) == timedelta(days=1)


async def test_deleted_task_stays_away_until_undo(hass, mealie_entry) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.mealplans = [_meal(1, "Chili", 1), _meal(2, "Soup", 1)]
    await coordinator.async_sync_mealie()
    chili = next(t for t in await coordinator.db.list_tasks(source="mealie_cook") if t["summary"] == "Cook Chili")
    snapshot = await coordinator.planner.delete_tasks([chili["uid"]])
    await coordinator.async_sync_mealie()
    assert await _made(coordinator) == ["Cook Soup"]
    await coordinator.planner.restore(snapshot)
    await coordinator.async_sync_mealie()
    assert await _made(coordinator) == ["Cook Chili", "Cook Soup"]
    # Clearing finished tasks before the meal doesn't bring them back either, and nothing is remembered after it.
    await coordinator.planner.set_completed(chili["uid"], True, ALEX)
    await coordinator.planner.clear_completed(chili["plan_id"])
    await coordinator.async_sync_mealie()
    assert "Cook Chili" not in await _made(coordinator)
    mealie.mealplans = []
    await coordinator.async_sync_mealie()
    assert await coordinator.db.get_meta("generated_dismissed", []) == []
    mealie.mealplans = [_meal(9, "Chili", 1)]  # planned again
    await coordinator.async_sync_mealie()
    assert "Cook Chili" in await _made(coordinator)


async def test_unreadable_recipe_keeps_its_tasks(hass, mealie_entry) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    recipe = {"id": ORZO_ID, "slug": "brisket", "name": "Brisket", "notes": [{"title": "taskdragon", "text": "thaw 24h"}], "totalTime": "6 hours"}
    mealie.recipes = {"brisket": recipe}
    mealie.mealplans = [_meal(1, "Brisket", 2)]
    await coordinator.async_sync_mealie()
    before = [(t["uid"], t["due_datetime"]) for t in await coordinator.db.list_tasks() if t["source"] in SOURCES]
    assert len(before) == 2
    mealie.recipes = {}
    await coordinator.async_sync_mealie()
    assert [(t["uid"], t["due_datetime"]) for t in await coordinator.db.list_tasks() if t["source"] in SOURCES] == before


async def test_cook_task_ticked_by_mistake(hass, mealie_entry, freezer) -> None:  # noqa: F811
    coordinator, mealie, planner = mealie_entry.runtime_data, FakeMealie.instance, mealie_entry.runtime_data.planner
    mealie.mealplans = [_meal(1, "Chili"), _meal(2, "Pancakes", 1, "breakfast")]
    await coordinator.async_sync_mealie()
    cook = {t["summary"]: t["uid"] for t in await coordinator.db.list_tasks(source="mealie_cook")}
    await planner.set_completed(cook["Cook Pancakes"], True, ALEX)
    assert await coordinator.db.list_tasks(source="leftover") == []
    await planner.set_completed(cook["Cook Chili"], True, ALEX)
    assert len(await coordinator.db.list_tasks(source="leftover")) == 1
    await planner.set_completed(cook["Cook Chili"], False, ALEX)
    assert await coordinator.db.list_tasks(source="leftover") == []
    _evening(freezer)
    await coordinator._check_leftovers()
    assert len(await coordinator.db.list_tasks(source="leftover")) == 1


async def test_failed_meal_plan_adds_no_groceries(hass, mealie_entry) -> None:  # noqa: F811
    coordinator, mealie = mealie_entry.runtime_data, FakeMealie.instance
    mealie.recipes = {"orzo": {"id": ORZO_ID, "slug": "orzo", "name": "Orzo", "recipeIngredient": [{"food": {"name": "orzo"}, "quantity": 2, "unit": {"name": "cup"}}]}}
    working = mealie.async_create_mealplan

    async def refuse(*_args, **_kwargs):
        raise MealieError("Mealie returned HTTP 500")

    groceries = await coordinator.planner.grocery_plan()
    mealie.async_create_mealplan = refuse
    with pytest.raises(MealieError):
        await coordinator.recipes.plan_meal("orzo", TOMORROW, ALEX, add_ingredients=True)
    assert await coordinator.db.list_tasks(groceries["id"]) == []
    mealie.async_create_mealplan = working
    await coordinator.recipes.plan_meal("orzo", TOMORROW, ALEX, add_ingredients=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [(t["summary"], t["quantity"]) for t in await coordinator.db.list_tasks(groceries["id"])] == [("Orzo", "2 cup")]
