"""1.6.6 features against a real Home Assistant core."""

from __future__ import annotations

from datetime import timedelta

from pytest_homeassistant_custom_component.common import async_mock_service

from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from test_maintenance_ha import WS, _plan_id, admin, entry  # noqa: F401


async def test_skip_and_estimate_over_websocket(hass: HomeAssistant, entry, admin: WS) -> None:  # noqa: F811
    board = await admin.ok({"type": "taskdragon/get_board"})
    chores = next(p for p in board["plans"] if p["name"] == "Daily Chores")
    today = dt_util.now().date()
    task = await admin.ok(
        {"type": "taskdragon/save_task", "task": {"plan_id": chores["id"], "summary": "Dishes", "due_date": today.isoformat(), "recurrence_mode": "calendar", "recurrence_rule": "FREQ=DAILY", "estimated_minutes": 25}}
    )
    assert task["estimated_minutes"] == 25
    skipped = await admin.ok({"type": "taskdragon/skip_task", "uid": task["uid"], "due_date": today.isoformat()})
    assert skipped["skipped"] and skipped["next_due"] == (today + timedelta(days=1)).isoformat()
    again = await admin.ok({"type": "taskdragon/skip_task", "uid": task["uid"], "due_date": today.isoformat()})
    assert again["skipped"] is False and again["undo"] is None
    await admin.ok({"type": "taskdragon/undo", "token": skipped["undo"]})
    board = await admin.ok({"type": "taskdragon/get_board"})
    row = next(t for t in board["tasks"] if t["uid"] == task["uid"])
    assert (row["due_date"], row["estimated_minutes"], row["last_done"]) == (today.isoformat(), 25, None)
    cleared = await admin.ok({"type": "taskdragon/save_task", "task": {"uid": task["uid"], "estimated_minutes": None}})
    assert cleared["estimated_minutes"] is None


async def test_done_button_on_maintenance_notifications(hass: HomeAssistant, entry, admin: WS, hass_admin_user) -> None:  # noqa: F811
    calls = async_mock_service(hass, "notify", "phone")
    manager = entry.runtime_data.maintenance.manager
    plan_id = await _plan_id(admin)
    await admin.ok({"type": "taskdragon/maint_save_settings", "plan_id": plan_id, "settings": {"notify_service": "notify.phone"}})
    today = dt_util.now().date()
    furnace = await admin.ok(
        {"type": "taskdragon/maint_save_object", "object": {"plan_id": plan_id, "name": "Furnace", "warranty_expiry_date": (today + timedelta(days=5)).isoformat()}}
    )
    base = {"object_id": furnace["id"], "schedule_mode": "rolling", "interval_value": 3, "interval_unit": "months", "next_due": today.isoformat()}
    plain = await admin.ok({"type": "taskdragon/maint_save_task", "task": {**base, "name": "Replace Filter"}})
    await admin.ok({"type": "taskdragon/maint_save_task", "task": {**base, "name": "Inspect Burner", "require_nfc": True}})
    await entry.runtime_data.maintenance.tick()
    await hass.async_block_till_done()

    buttons = {call.data["message"]: call.data["data"].get("actions") for call in calls}
    [done] = next(actions for message, actions in buttons.items() if "Replace Filter" in message)
    assert done == {"action": f"TASKDRAGON_MAINT_DONE_{plain['id']}", "title": "Done"}
    others = [message for message, actions in buttons.items() if actions is None]
    assert len(others) == 2 and any("Inspect Burner" in m for m in others) and any("warranty" in m for m in others)

    for _ in range(2):  # a second phone taps it too
        hass.bus.async_fire("mobile_app_notification_action", {"action": done["action"]}, context=Context(user_id=hass_admin_user.id))
        await hass.async_block_till_done()
    task = await manager._task(plain["id"])
    assert task["event_seq"] == 1 and task["last_done"] and task["next_due"] > today.isoformat()
    board = await admin.ok({"type": "taskdragon/maint_board", "plan_id": plan_id})
    assert next(t["status"] for t in board["tasks"] if t["id"] == plain["id"]) == "ok"
