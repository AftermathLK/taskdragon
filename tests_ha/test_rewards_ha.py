"""Chore points and rewards against a real Home Assistant core: sensors, events, actions, phones and permissions."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed
from test_reminders_ha import WS, clients, entry, phones  # noqa: F401

from custom_components.taskdragon.const import DOMAIN
from custom_components.taskdragon.coordinator import STATS_COOLDOWN
from custom_components.taskdragon.database import POINTS


async def _on(admin: WS, **settings) -> None:
    await admin.ok({"type": "taskdragon/rewards_settings", "settings": {"enabled": True, **settings}})


async def _chore(admin: WS, summary: str = "Dishes", **fields) -> dict:
    board = await admin.ok({"type": "taskdragon/get_board"})
    (plan,) = [p for p in board["plans"] if p["name"] == "Daily Chores"]
    return await admin.ok({"type": "taskdragon/save_task", "task": {"plan_id": plan["id"], "summary": summary, **fields}})


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATS_COOLDOWN + 1))
    await hass.async_block_till_done(wait_background_tasks=True)


def _points(hass: HomeAssistant) -> dict[str, str]:
    return {s.entity_id: s.state for s in hass.states.async_all("sensor") if s.entity_id.endswith("_points")}


async def test_sensors_come_and_go_with_the_setting(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, member = clients
    await _settle(hass)
    assert _points(hass) == {}
    await _on(admin)
    task = await _chore(admin, points=8)
    done = await member.ok({"type": "taskdragon/set_completed", "uid": task["uid"], "completed": True})
    assert done["points"]["person"] == "person.sam" and done["points"]["points"] == 8
    await _settle(hass)
    states = _points(hass)
    assert sorted(states.values()) == ["0", "8"] and len(states) == 2
    (mine,) = [eid for eid, value in states.items() if value == "8"]
    assert "sam" in mine and mine.startswith("sensor.taskdragon_")
    attributes = hass.states.get(mine).attributes
    assert (attributes["person"], attributes["earned_last_7_days"], attributes["requests_waiting"]) == ("person.sam", 8, 0)
    assert "Dishes" not in str(attributes)
    # The task sensors keep the ids they had before points existed.
    registry = er.async_get(hass)
    ids = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert any(x.endswith("person_person.sam_tasks_left") for x in ids) and any(x.endswith("person_person.sam_points") for x in ids)
    await admin.ok({"type": "taskdragon/set_completed", "uid": task["uid"], "completed": False})
    await _settle(hass)
    assert set(_points(hass).values()) == {"0"}
    await admin.ok({"type": "taskdragon/rewards_settings", "settings": {"enabled": False}})
    await _settle(hass)
    assert _points(hass) == {} or set(_points(hass).values()) == {"unavailable"}


async def test_asking_on_one_phone_and_approving_on_another(hass: HomeAssistant, entry, clients, phones, hass_admin_user, hass_read_only_user) -> None:  # noqa: F811
    admin, member = clients
    asked, redeemed = async_capture_events(hass, "taskdragon_reward_requested"), async_capture_events(hass, "taskdragon_reward_redeemed")
    await _on(admin)
    reward = await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Movie night", "cost": 50}})
    await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 60, "reason": "Birthday"})
    result = await member.ok({"type": "taskdragon/rewards_redeem", "reward_id": reward["id"]})
    assert result["granted"] is False and result["points"] == 10
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(asked) == 1 and not redeemed
    assert phones["sam"] == [] and [n["title"].split(" ")[-2:] for n in phones["alex"]] == [["Movie", "night"]]
    sent = phones["alex"][0]["data"]
    yes, no = (a["action"] for a in sent["actions"])
    assert sent["url"] == "/taskdragon?rewards=1"

    # Sam's own phone can't say yes, and neither can a tap without a user.
    for context in (Context(user_id=hass_read_only_user.id), Context()):
        hass.bus.async_fire("mobile_app_notification_action", {"action": yes}, context=context)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not redeemed and phones["sam"] == []
    for action in (yes, yes, no):
        hass.bus.async_fire("mobile_app_notification_action", {"action": action}, context=Context(user_id=hass_admin_user.id))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.data["title"] for e in redeemed] == ["Movie night"], "once, and the late no changes nothing"
    assert redeemed[0].data["person"] == "person.sam" and redeemed[0].data["points_left"] == 10
    assert [n["title"] for n in phones["sam"]] == ["Yes to Movie night"] and len(phones["alex"]) == 1


async def test_quiet_when_told_to_be(hass: HomeAssistant, entry, clients, phones) -> None:  # noqa: F811
    admin, member = clients
    await _on(admin, notify=False)
    reward = await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Sticker", "cost": 1}})
    await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 5})
    asked = await member.ok({"type": "taskdragon/rewards_redeem", "reward_id": reward["id"]})
    await admin.ok({"type": "taskdragon/rewards_decide", "entry_id": asked["entry"]["id"], "approve": False})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert phones["alex"] == phones["sam"] == []


async def test_nobody_is_asked_when_no_administrator_lives_here(hass: HomeAssistant, entry, clients, phones, hass_admin_user) -> None:  # noqa: F811
    admin, member = clients
    await _on(admin)
    reward = await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Sticker", "cost": 1}})
    await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 5})
    coordinator = entry.runtime_data
    coordinator._person_user = lambda person: None
    await member.ok({"type": "taskdragon/rewards_redeem", "reward_id": reward["id"]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert phones["alex"] == phones["sam"] == [], "the question isn't sent to everybody instead"


async def test_only_administrators_manage(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, member = clients
    assert await member.error({"type": "taskdragon/rewards_settings", "settings": {"enabled": True}}) == "unauthorized"
    await _on(admin)
    reward = await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Movie night", "cost": 5}})
    await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 9})
    asked = (await member.ok({"type": "taskdragon/rewards_redeem", "reward_id": reward["id"]}))["entry"]["id"]
    task = await _chore(admin)
    for message in (
        {"type": "taskdragon/rewards_settings", "settings": {"chore_points": 1000}},
        {"type": "taskdragon/rewards_save", "reward": {"title": "Car", "cost": 1}},
        {"type": "taskdragon/rewards_save", "reward": {"id": reward["id"], "cost": 1}},
        {"type": "taskdragon/rewards_delete", "reward_id": reward["id"]},
        {"type": "taskdragon/rewards_decide", "entry_id": asked, "approve": True},
        {"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 100},
        {"type": "taskdragon/rewards_void", "entry_id": asked, "voided": True},
        {"type": "taskdragon/rewards_redeem", "reward_id": reward["id"], "person": "person.alex"},
        {"type": "taskdragon/save_task", "task": {"uid": task["uid"], "points": 500}},
    ):
        assert await member.error(message) == "unauthorized", message
    board = await member.ok({"type": "taskdragon/rewards_board"})
    assert board["admin"] is False and board["settings"] is None and board["ask_for"] == "person.sam"
    for bad in (
        {"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": "lots"},
        {"type": "taskdragon/rewards_settings", "settings": {"surprise": 1}},
        {"type": "taskdragon/rewards_board", "limit": 0},
    ):
        assert await admin.error(bad), bad


async def test_undo_over_the_websocket(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, member = clients
    await _on(admin)
    given = await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 9})
    assert await member.error({"type": "taskdragon/undo", "token": given["undo"]}), "somebody else's undo"
    given = await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 9})
    before = (await admin.ok({"type": "taskdragon/get_board"}))["rewards"]["points"]["person.sam"]
    await admin.ok({"type": "taskdragon/undo", "token": given["undo"]})
    assert (await admin.ok({"type": "taskdragon/get_board"}))["rewards"]["points"]["person.sam"] == before - 9


async def test_actions(hass: HomeAssistant, entry, clients, hass_read_only_user) -> None:  # noqa: F811
    admin, _member = clients

    async def call(name: str, data: dict, user: str | None = None):
        return await hass.services.async_call(DOMAIN, name, data, blocking=True, return_response=True, context=Context(user_id=user))

    with pytest.raises(HomeAssistantError):
        await call("adjust_points", {"person": "person.sam", "points": 5})
    await _on(admin)
    assert await call("adjust_points", {"person": "person.sam", "points": 40, "reason": "Report card"}) == {"person": "person.sam", "points": 40}
    with pytest.raises(HomeAssistantError):
        await call("adjust_points", {"person": "person.sam", "points": 40}, hass_read_only_user.id)
    await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Movie night", "cost": 30}})
    await admin.ok({"type": "taskdragon/rewards_save", "reward": {"title": "Sticker", "cost": 3, "needs_approval": False}})
    movie = await call("redeem_reward", {"reward": "movie NIGHT", "person": "person.sam"})
    assert movie["granted"] is False and movie["points"] == 10, "an automation doesn't say yes for an administrator"
    assert (await call("redeem_reward", {"reward": "Sticker"}, hass_read_only_user.id)) | {"entry_id": ""} == {"entry_id": "", "granted": True, "points": 7}
    for bad in ({"reward": "Pony", "person": "person.sam"}, {"reward": "Movie night"}, {"reward": "Movie night", "person": "person.sam"}):
        with pytest.raises((ServiceValidationError, HomeAssistantError)):
            await call("redeem_reward", bad)
    added = await call("add_task", {"plan": "Daily Chores", "summary": "Rake leaves", "points": 15})
    assert added
    await hass.services.async_call(DOMAIN, "complete_task", {"summary": "Rake leaves", "person": "person.sam"}, blocking=True)
    rows = await entry.runtime_data.db.rows(POINTS, {"kind": "chore"})
    assert [(r["title"], r["points"], r["person_entity_id"]) for r in rows] == [("Rake leaves", 15, "person.sam")]


async def test_points_survive_a_restart(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, _member = clients
    await _on(admin, claim_bonus=2)
    await admin.ok({"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": 9})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await _settle(hass)
    assert (await entry.runtime_data.rewards.settings())["claim_bonus"] == 2
    assert "9" in _points(hass).values()
