"""1.6.7 features against a real Home Assistant core."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from test_reminders_ha import _tick, _tomorrow, clients, entry, phones  # noqa: F401


async def test_an_early_reminder_then_the_one_on_the_day(hass: HomeAssistant, entry, clients, phones, hass_admin_user, freezer) -> None:  # noqa: F811
    freezer.move_to(_tomorrow())
    [pixel] = [e for e in hass.config_entries.async_entries("mobile_app") if e.title == "Pixel 8"]
    hass.config_entries.async_update_entry(pixel, data={**pixel.data, "manufacturer": "Google"})  # an Android, which confirms
    admin, _member = clients
    board = await admin.ok({"type": "taskdragon/get_board"})
    chores = next(p for p in board["plans"] if p["name"] == "Daily Chores")
    due = dt_util.now().date() + timedelta(days=14)
    remind_at = (dt_util.now() + timedelta(minutes=5)).strftime("%H:%M")
    task = await admin.ok(
        {"type": "taskdragon/save_task", "task": {"plan_id": chores["id"], "summary": "Renew registration", "due_date": due.isoformat(), "assigned_to": ["person.alex"], "remind_target": "assigned", "remind_time": remind_at, "remind_days_before": 14}}
    )
    assert task["remind_days_before"] == 14
    assert await admin.error({"type": "taskdragon/save_task", "task": {"uid": task["uid"], "remind_days_before": 400}})
    await _tick(hass, freezer, 6)
    [sent] = phones["alex"]
    assert sent["message"].startswith(f"Due in 14 days ({due.strftime('%b')} {due.day})") and phones["sam"] == []
    # The phone never confirmed it, so it's sent again; then it does.
    await _tick(hass, freezer, 2)
    assert len(phones["alex"]) == 2 and phones["alex"][1]["data"]["alert_once"]

    async def confirm() -> None:
        hass.bus.async_fire("mobile_app_notification_received", {"tag": sent["data"]["tag"]}, context=Context(user_id=hass_admin_user.id))
        await hass.async_block_till_done()

    await confirm()
    await _tick(hass, freezer, 9)
    assert len(phones["alex"]) == 2

    hass.bus.async_fire("mobile_app_notification_action", {"action": f"TASKDRAGON_SNOOZE_{task['uid']}"}, context=Context(user_id=hass_admin_user.id))
    await hass.async_block_till_done()
    await _tick(hass, freezer, 61)
    assert len(phones["alex"]) == 3 and phones["alex"][2]["message"].startswith("Due in 14 days")
    await confirm()
    freezer.move_to(freezer.time_to_freeze + timedelta(days=14))
    await _tick(hass, freezer, 1)
    assert len(phones["alex"]) == 4 and phones["alex"][3]["message"].startswith("Due today")


async def test_warranty_on_the_maintenance_calendar(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, _member = clients
    board = await admin.ok({"type": "taskdragon/get_board"})
    plan_id = next(p["id"] for p in board["plans"] if p["archetype"] == "home_maintenance")
    expires = dt_util.now().date() + timedelta(days=60)
    furnace = await admin.ok({"type": "taskdragon/maint_save_object", "object": {"plan_id": plan_id, "name": "Furnace", "warranty_expiry_date": expires.isoformat()}})
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get("calendar.taskdragon_home_maintenance")
    assert state.attributes["message"] == "Furnace: warranty expires" and state.attributes["all_day"]
    now = dt_util.now()
    response = await hass.services.async_call(
        "calendar",
        "get_events",
        {"start_date_time": now.isoformat(), "end_date_time": (now + timedelta(days=90)).isoformat()},
        target={"entity_id": "calendar.taskdragon_home_maintenance"},
        blocking=True,
        return_response=True,
    )
    [event] = response["calendar.taskdragon_home_maintenance"]["events"]
    assert (event["summary"], event["start"]) == ("Furnace: warranty expires", expires.isoformat())
    await admin.ok({"type": "taskdragon/maint_save_object", "object": {"id": furnace["id"], "warranty_expiry_date": None}})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "message" not in hass.states.get("calendar.taskdragon_home_maintenance").attributes
