"""Use-by dates against a real Home Assistant core: the daily reminder and the sensor."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

# The entry, clients and phones fixtures are shared with the task-reminder tests.
from tests_ha.test_reminders_ha import _tick, _tomorrow, clients, entry, phones  # noqa: F401


@pytest.fixture
async def pantry(hass: HomeAssistant, entry: MockConfigEntry, clients, phones, freezer) -> dict:  # noqa: F811
    freezer.move_to(_tomorrow())
    admin, _member = clients
    board = await admin.ok({"type": "taskdragon/get_board"})
    return next(p for p in board["plans"] if p["archetype"] == "pantry_spices")


def _day(days: int) -> str:
    return (dt_util.now() + timedelta(days=days)).date().isoformat()


def _soon() -> str:
    return (dt_util.now() + timedelta(minutes=2)).strftime("%H:%M")


async def test_the_pantry_reminds_once_a_day(hass: HomeAssistant, entry, clients, phones, freezer, pantry) -> None:  # noqa: F811
    admin, _member = clients

    async def add(name: str, use_by: str | None, **extra) -> str:
        item = await admin.ok({"type": "taskdragon/save_pantry_item", "item": {"plan_id": pantry["id"], "name": name, "use_by": use_by, **extra}})
        return item["id"]

    await add("Milk", _day(0))
    await add("Spinach", _day(2))
    await add("Rice", _day(40))
    await add("Salt", None)
    gone = await add("Ham", _day(0))
    await admin.ok({"type": "taskdragon/trigger_pantry_low", "item_id": gone, "state": "out", "action": "none"})
    # Nothing is sent until somebody asks for it.
    await _tick(hass, freezer, 1)
    assert phones == {"alex": [], "sam": [], "telegram": []}
    await admin.ok({"type": "taskdragon/save_plan", "plan": {"id": pantry["id"], "settings": {"use_by_target": "assigned", "use_by_time": _soon()}}})
    await _tick(hass, freezer, 1)
    assert phones["alex"] == [], "not yet time"
    await _tick(hass, freezer, 2)
    for person in ("alex", "sam"):
        assert [(m["title"], m["message"]) for m in phones[person]] == [("Use it up soon", "Milk (today), Spinach (in 2 days)")]
    sent = phones["alex"][0]["data"]
    assert sent["url"] == f"/taskdragon?plan={pantry['id']}" and sent["channel"] == "TaskDragon reminders"
    assert phones["telegram"] == []
    await _tick(hass, freezer, 5)
    assert len(phones["alex"]) == 1, "once a day"


async def test_a_quiet_day_and_one_phone(hass: HomeAssistant, entry, clients, phones, freezer, pantry) -> None:  # noqa: F811
    admin, member = clients
    await admin.ok({"type": "taskdragon/save_pantry_item", "item": {"plan_id": pantry["id"], "name": "Yogurt", "use_by": _day(2)}})
    await member.error({"type": "taskdragon/save_plan", "plan": {"id": pantry["id"], "settings": {"use_by_target": "notify.family_telegram"}}})
    await admin.ok({"type": "taskdragon/save_plan", "plan": {"id": pantry["id"], "settings": {"use_by_target": "notify.mobile_app_sams_iphone", "use_by_time": _soon()}}})
    await _tick(hass, freezer, 3)
    assert phones["sam"] == [], "two days left: nothing new today"
    meta = await entry.runtime_data.db.get_meta("use_by_reminders")
    assert meta == {pantry["id"]: _day(0)}
    # Next morning there's a day left, the one after it's the last day.
    for days, expected in ((1, 0), (1, 1)):
        await _tick(hass, freezer, days * 24 * 60)
        assert len(phones["sam"]) == expected
    assert phones["sam"][0]["message"] == "Yogurt (today)" and phones["alex"] == []


async def test_an_outage_at_the_time_skips_the_day(hass: HomeAssistant, entry, clients, phones, freezer, pantry) -> None:  # noqa: F811
    admin, _member = clients
    await admin.ok({"type": "taskdragon/save_pantry_item", "item": {"plan_id": pantry["id"], "name": "Milk", "use_by": _day(0)}})
    await admin.ok({"type": "taskdragon/save_plan", "plan": {"id": pantry["id"], "settings": {"use_by_target": "assigned", "use_by_time": "00:05"}}})
    await _tick(hass, freezer, 1)
    assert phones["alex"] == []


async def test_the_use_soon_sensor(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, _member = clients
    board = await admin.ok({"type": "taskdragon/get_board"})
    plan = next(p for p in board["plans"] if p["archetype"] == "pantry_spices")
    assert hass.states.get("sensor.taskdragon_pantry_use_soon").state == "0"
    await admin.ok({"type": "taskdragon/save_pantry_item", "item": {"plan_id": plan["id"], "name": "Milk", "use_by": _day(-1)}})
    await entry.runtime_data.async_refresh_stats()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.taskdragon_pantry_use_soon")
    assert state.state == "1" and state.attributes["past_use_by"] == 1
    assert state.attributes["items"] == [{"name": "Milk", "use_by": _day(-1), "days_left": -1, "plan": plan["name"]}]
