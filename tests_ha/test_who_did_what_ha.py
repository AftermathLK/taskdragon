"""1.6.8 features against a real Home Assistant core."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from test_reminders_ha import clients, entry  # noqa: F401


async def test_who_did_what_over_websocket(hass: HomeAssistant, entry, clients, hass_read_only_user) -> None:  # noqa: F811
    admin, member = clients
    board = await admin.ok({"type": "taskdragon/get_board"})
    chores = next(p for p in board["plans"] if p["name"] == "Daily Chores")
    for ws, summary in ((member, "Dishes"), (member, "Vacuum"), (admin, "Bins out")):
        task = await ws.ok({"type": "taskdragon/save_task", "task": {"plan_id": chores["id"], "summary": summary, "estimated_minutes": 20}})
        await ws.ok({"type": "taskdragon/set_completed", "uid": task["uid"], "completed": True})
    private = await admin.ok({"type": "taskdragon/save_plan", "plan": {"name": "Surprise party", "archetype": "quick_list", "is_private": True}})
    secret = await admin.ok({"type": "taskdragon/save_task", "task": {"plan_id": private["id"], "summary": "Order cake"}})
    await admin.ok({"type": "taskdragon/set_completed", "uid": secret["uid"], "completed": True})
    today = dt_util.now().date()
    ask = {"type": "taskdragon/who_did_what", "start": (today - timedelta(days=6)).isoformat(), "end": today.isoformat()}
    result = await member.ok(ask)
    assert [(who["person"], who["count"], who["minutes"]) for who in result["people"]] == [("person.sam", 2, 40), ("person.alex", 1, 20)]
    assert result == await admin.ok(ask), "the same for everyone, also for whoever owns a private list"
    for start, end in (("soon", "later"), (ask["end"], ask["start"]), ("2024-01-01", "2026-01-01")):
        assert await member.error({"type": "taskdragon/who_did_what", "start": start, "end": end}) == "invalid"
