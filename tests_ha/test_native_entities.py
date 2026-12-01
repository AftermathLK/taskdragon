"""Native calendar, sensor and binary sensor entities against a real Home Assistant core."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.taskdragon.const import DOMAIN
from custom_components.taskdragon.coordinator import STATS_COOLDOWN
from custom_components.taskdragon.planner import Actor

OPTIONS = {
    "people": [
        {"entity_id": "person.alex", "calendar": None, "keywords": "Shift"},
        {"entity_id": "person.sam", "calendar": None, "keywords": "Shift"},
    ],
    "rollover_hour": 0,
}
ADMIN = Actor(user_id="alex-user", user_name="Alex", person="person.alex", is_admin=True)


@pytest.fixture
async def entry(hass: HomeAssistant) -> MockConfigEntry:
    hass.states.async_set("person.alex", "home", {"friendly_name": "Alex", "user_id": "alex-user"})
    hass.states.async_set("person.sam", "not_home", {"friendly_name": "Sam"})
    config_entry = MockConfigEntry(domain=DOMAIN, title="TaskDragon", data={}, options=OPTIONS)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def _settle(hass: HomeAssistant) -> None:
    """Let the coalesced broadcast, the stats debounce and entity updates run."""
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATS_COOLDOWN + 1))
    await hass.async_block_till_done()


async def test_calendars_for_household_plans(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    calendars = {state.entity_id for state in hass.states.async_all("calendar")}
    assert {
        "calendar.taskdragon_quick_list",
        "calendar.taskdragon_daily_chores",
        "calendar.taskdragon_projects",
        "calendar.taskdragon_home_maintenance",
    } <= calendars
    assert not any("pantry" in entity_id or "wishlist" in entity_id for entity_id in calendars)
    registry = er.async_get(hass)
    groceries = registry.async_get("calendar.taskdragon_groceries")
    assert groceries is not None and groceries.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_calendar_events_and_state(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = entry.runtime_data
    planner = coordinator.planner
    chores = await planner.chores_plan()
    today = planner.today()
    await planner.save_task({"plan_id": chores["id"], "summary": "Dishes", "due_date": today.isoformat()})
    await planner.save_task(
        {"plan_id": chores["id"], "summary": "Bins out", "due_date": today.isoformat(), "recurrence_mode": "calendar", "recurrence_rule": "FREQ=WEEKLY"}
    )
    await _settle(hass)

    state = hass.states.get("calendar.taskdragon_daily_chores")
    assert state.state == "on" and state.attributes["all_day"] is True  # an all-day task due today is in progress

    start = dt_util.start_of_local_day()
    response = await hass.services.async_call(
        "calendar",
        "get_events",
        {"start_date_time": start, "end_date_time": start + timedelta(days=15)},
        target={"entity_id": "calendar.taskdragon_daily_chores"},
        blocking=True,
        return_response=True,
    )
    events = response["calendar.taskdragon_daily_chores"]["events"]
    assert [e["summary"] for e in events].count("Bins out") == 3  # today and the two weekly repeats
    assert [e["start"] for e in events if e["summary"] == "Dishes"] == [today.isoformat()]


async def test_private_plan_loses_its_calendar(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = entry.runtime_data
    projects = next(p for p in await coordinator.db.list_plans() if p["name"] == "Projects")
    await coordinator.planner.save_task({"plan_id": projects["id"], "summary": "Secret shed", "due_date": coordinator.planner.today().isoformat()})
    await _settle(hass)
    assert hass.states.get("calendar.taskdragon_projects") is not None

    await coordinator.planner.update_plan(projects["id"], {"is_private": True}, ADMIN)
    await _settle(hass)
    assert hass.states.get("calendar.taskdragon_projects") is None
    assert er.async_get(hass).async_get("calendar.taskdragon_projects") is None


async def test_sensors_follow_changes(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    for entity_id in ("sensor.taskdragon_tasks_due_today", "sensor.taskdragon_tasks_overdue", "sensor.taskdragon_pantry_low_stock"):
        assert hass.states.get(entity_id).state == "0"
    assert hass.states.get("binary_sensor.taskdragon_tasks_overdue").state == "off"
    assert hass.states.get("sensor.taskdragon_alex_tasks_left").state == "0"

    coordinator = entry.runtime_data
    planner = coordinator.planner
    chores = await planner.chores_plan()
    yesterday = (planner.today() - timedelta(days=1)).isoformat()
    await planner.save_task({"plan_id": chores["id"], "summary": "Vacuum", "due_date": yesterday, "assigned_to": ["person.alex"]})
    secret = await planner.create_plan({"name": "Mine", "archetype": "quick_list", "is_private": True}, ADMIN)
    await planner.save_task({"plan_id": secret["id"], "summary": "Hidden", "due_date": yesterday}, ADMIN)
    await _settle(hass)

    overdue = hass.states.get("sensor.taskdragon_tasks_overdue")
    assert overdue.state == "1" and [t["summary"] for t in overdue.attributes["tasks"]] == ["Vacuum"]
    assert hass.states.get("binary_sensor.taskdragon_tasks_overdue").state == "on"
    alex = hass.states.get("sensor.taskdragon_alex_tasks_left")
    assert alex.state == "1" and alex.attributes["overdue"] == 1
    assert hass.states.get("sensor.taskdragon_sam_tasks_left").state == "0"


async def test_softener_entities_come_and_go(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    coordinator = entry.runtime_data
    manager = coordinator.maintenance.manager
    home = next(p for p in await coordinator.db.list_plans() if p["archetype"] == "home_maintenance")
    softener = await manager.save_object({"plan_id": home["id"], "name": "Water Softener", "object_type": "water_softener"}, ADMIN)
    await _settle(hass)
    level = hass.states.get("sensor.taskdragon_water_softener_salt_level")
    assert level is not None and level.state == "unknown"  # no fill or level logged yet
    assert hass.states.get("sensor.taskdragon_water_softener_salt_days_left").state == "unknown"
    assert hass.states.get("binary_sensor.taskdragon_water_softener_salt_low").state == "unknown"

    await manager.delete_object(softener["id"])
    await _settle(hass)
    assert hass.states.get("sensor.taskdragon_water_softener_salt_level") is None
    assert er.async_get(hass).async_get("binary_sensor.taskdragon_water_softener_salt_low") is None
