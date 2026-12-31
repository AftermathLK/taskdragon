"""Regression tests for bugs fixed in 1.6.5 that need a real Home Assistant core."""

from __future__ import annotations

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant

from custom_components.taskdragon.const import DOMAIN
from custom_components.taskdragon.planner import SYSTEM

from test_mealie_sync import FakeMealie, mealie_entry  # noqa: F401
from test_native_entities import OPTIONS, _settle


async def test_undo_survives_the_mealie_sync(hass: HomeAssistant, mealie_entry: MockConfigEntry) -> None:  # noqa: F811
    coordinator = mealie_entry.runtime_data
    planner = coordinator.planner
    fake = FakeMealie.instance
    groceries = await planner.grocery_plan()
    await planner.update_plan(groceries["id"], {"settings": {"mealie_list_id": "L1"}})
    milk = (await planner.add_shopping_item(groceries["id"], "2% milk"))["task"]["uid"]
    eggs = (await planner.add_shopping_item(groceries["id"], "eggs"))["task"]["uid"]

    async def sync() -> dict[str, str]:
        assert (await coordinator.async_sync_mealie(meal_plans=False))["ok"] is True
        return {t["summary"]: t["status"] for t in await coordinator.db.list_tasks(groceries["id"])}

    await sync()
    await planner.set_completed(eggs, True, SYSTEM)
    await sync()
    linked = (await coordinator.db.get_task(milk))["external_id"]
    assert linked in fake.items

    token = planner.stash_undo("tasks", await planner.delete_tasks([milk]), SYSTEM)
    assert "2% milk" not in await sync() and linked not in fake.items
    await planner.undo(token, SYSTEM)
    for _ in range(2):
        assert (await sync())["2% milk"] == "needs_action"
    again = (await coordinator.db.get_task(milk))["external_id"]
    assert again != linked and fake.items[again]["display"] == "2% milk", "it's back in Mealie"
    assert [item["display"] for item in fake.items.values()].count("2% milk") == 1

    # Cleared completed items come back as completed, and stay.
    cleared = await planner.clear_completed(groceries["id"])
    token = planner.stash_undo("tasks", cleared.get("snapshot", cleared), SYSTEM)
    assert "Eggs" not in await sync()
    await planner.undo(token, SYSTEM)
    for _ in range(2):
        assert (await sync())["Eggs"] == "completed"


async def test_unarchiving_after_a_restart_brings_the_entities_back(hass: HomeAssistant) -> None:
    hass.states.async_set("person.alex", "home", {"friendly_name": "Alex", "user_id": "alex-user"})
    entry = MockConfigEntry(domain=DOMAIN, title="TaskDragon", data={}, options=OPTIONS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    chores = await entry.runtime_data.planner.chores_plan()

    def available() -> set[str]:
        states = [*hass.states.async_all("todo"), *hass.states.async_all("calendar")]
        return {s.entity_id for s in states if "daily_chores" in s.entity_id and s.state != "unavailable"}

    async def archive(archived: bool) -> None:
        await entry.runtime_data.planner.update_plan(chores["id"], {"archived": archived})
        await _settle(hass)

    both = {"todo.taskdragon_daily_chores", "calendar.taskdragon_daily_chores"}
    assert available() == both
    await archive(True)
    await archive(False)
    assert available() == both, "archiving and unarchiving without a restart keeps them"

    await archive(True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert available() == set()
    await archive(False)
    assert available() == both
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
