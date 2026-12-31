"""The renewal tracker against a real Home Assistant core: reminders, buttons, entities, files and permissions."""

from __future__ import annotations

from datetime import timedelta

import aiohttp
import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed
from test_reminders_ha import WS, _tick, _tomorrow, clients, entry, phones  # noqa: F401

from custom_components.taskdragon.const import DOMAIN
from custom_components.taskdragon.coordinator import STATS_COOLDOWN
from custom_components.taskdragon.database import RENEWALS, REVENTS

PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"


async def _list(client: WS) -> dict:
    board = await client.ok({"type": "taskdragon/get_board"})
    (plan,) = [p for p in board["plans"] if p["archetype"] == "renewals"]
    return plan


async def _add(client: WS, plan_id: str, title: str, days: int, **extra) -> dict:
    due = (dt_util.now().date() + timedelta(days=days)).isoformat()
    renewal = {"plan_id": plan_id, "title": title, "due_date": due, "repeat_every": 1, "repeat_unit": "years", **extra}
    return await client.ok({"type": "taskdragon/renewal_save", "renewal": renewal})


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATS_COOLDOWN + 1))
    await hass.async_block_till_done()


async def test_the_list_is_there_once(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, member = clients
    plan = await _list(admin)
    assert plan["name"] == "Renewals" and not plan["is_private"] and (await _list(member))["id"] == plan["id"]
    await admin.ok({"type": "taskdragon/delete_plan", "plan_id": plan["id"]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not [p for p in await entry.runtime_data.db.list_plans() if p["archetype"] == "renewals"], "a deleted list stays deleted"


async def test_reminders_and_their_buttons(hass: HomeAssistant, entry, clients, phones, hass_admin_user, hass_read_only_user, freezer) -> None:  # noqa: F811
    freezer.move_to(_tomorrow())
    admin, _member = clients
    plan = await _list(admin)
    events = async_capture_events(hass, "taskdragon_renewal_due")
    at = (dt_util.now() + timedelta(minutes=5)).strftime("%H:%M")
    await admin.ok({"type": "taskdragon/save_plan", "plan": {"id": plan["id"], "settings": {"renew_time": at}}})
    gym = await _add(admin, plan["id"], "Gym", 37, autopay=True, cancel_notice_days=30, remind_days=7, amount=300)
    car = await _add(admin, plan["id"], "Car registration", 7, assigned_to="person.sam", remind_days=7)
    await _add(admin, plan["id"], "Quiet one", 7, remind_days=7, remind_target="off")
    # (WebSocket calls happen before the clock jumps: the test client's connection doesn't survive it.)
    await _tick(hass, freezer, 3)
    assert phones["alex"] == phones["sam"] == []
    await _tick(hass, freezer, 3)
    assert [n["title"] for n in phones["alex"]] == ["Gym"] and sorted(n["title"] for n in phones["sam"]) == ["Car registration", "Gym"]
    sent = phones["alex"][0]
    due = gym["due_date"].replace("-", "")
    assert sent["message"].startswith("Last day to cancel is in 7 days") and "$300 on autopay" in sent["message"]
    assert [a["action"] for a in sent["data"]["actions"]] == [f"TASKDRAGON_RENEW_KEEP_{due}_{gym['id']}", f"TASKDRAGON_RENEW_STOP_{due}_{gym['id']}"]
    assert sent["data"]["url"] == f"/taskdragon?renewal_plan={plan['id']}&renewal={gym['id']}" and sent["data"]["tag"] == f"taskdragon-renewal-{gym['id']}"
    assert sorted((e.data["title"], e.data["stage"]) for e in events) == [("Car registration", "ahead"), ("Gym", "decide"), ("Quiet one", "ahead")]
    await _tick(hass, freezer, 1)
    assert len(phones["alex"]) == 1 and len(phones["sam"]) == 2, "once each"

    # Sam taps Renewed on the registration, twice; Alex taps Keep it on the gym.
    renewals = entry.runtime_data.renewals
    done = {"action": f"TASKDRAGON_RENEW_DONE_{car['due_date'].replace('-', '')}_{car['id']}"}
    for _ in range(2):
        hass.bus.async_fire("mobile_app_notification_action", done, context=Context(user_id=hass_read_only_user.id))
        await hass.async_block_till_done(wait_background_tasks=True)
    hass.bus.async_fire("mobile_app_notification_action", {"action": sent["data"]["actions"][0]["action"]}, context=Context(user_id=hass_admin_user.id))
    await hass.async_block_till_done(wait_background_tasks=True)
    row = await renewals.db.row(RENEWALS, car["id"])
    assert row["due_date"] == f"{int(car['due_date'][:4]) + 1}{car['due_date'][4:]}"
    history = [e for e in await renewals.db.rows(REVENTS) if e["renewal_id"] == car["id"]]
    assert [(e["kind"], e["person_entity_id"]) for e in history] == [("renewed", "person.sam")]
    assert (await renewals.db.row(RENEWALS, gym["id"]))["kept_for"] == gym["due_date"]


async def test_private_lists_only_remind_who_can_see_them(hass: HomeAssistant, entry, clients, phones, hass_read_only_user, freezer) -> None:  # noqa: F811
    freezer.move_to(_tomorrow())
    admin, member = clients
    events = async_capture_events(hass, "taskdragon_renewal_due")
    mine = await admin.ok({"type": "taskdragon/save_plan", "plan": {"name": "My papers", "archetype": "renewals", "is_private": True}})
    at = (dt_util.now() + timedelta(minutes=2)).strftime("%H:%M")
    await admin.ok({"type": "taskdragon/save_plan", "plan": {"id": mine["id"], "settings": {"renew_time": at}}})
    secret = await _add(admin, mine["id"], "Ring insurance", 7, remind_days=7)
    for message in (
        {"type": "taskdragon/renewal_board", "plan_id": mine["id"]},
        {"type": "taskdragon/renewal_renew", "renewal_id": secret["id"]},
        {"type": "taskdragon/renewal_cancel", "renewal_id": secret["id"]},
        {"type": "taskdragon/renewal_history", "renewal_id": secret["id"]},
        {"type": "taskdragon/renewal_delete", "renewal_id": secret["id"]},
        {"type": "taskdragon/renewal_add_link", "renewal_id": secret["id"], "url": "https://example.com"},
        {"type": "taskdragon/renewal_save", "renewal": {"id": secret["id"], "title": "x"}},
    ):
        assert await member.error(message) == "not_found", message["type"]
    assert mine["id"] not in (await member.ok({"type": "taskdragon/get_board"}))["renewals"]
    await _tick(hass, freezer, 3)
    assert [n["title"] for n in phones["alex"]] == ["Ring insurance"] and phones["sam"] == []
    assert len(events) == 1 and "Ring" not in str(events[0].data), "the event is on everybody's bus"
    # A button with a guessed id, pressed by somebody who can't see the list, does nothing.
    action = f"TASKDRAGON_RENEW_STOP_{secret['due_date'].replace('-', '')}_{secret['id']}"
    hass.bus.async_fire("mobile_app_notification_action", {"action": action}, context=Context(user_id=hass_read_only_user.id))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (await entry.runtime_data.db.row(RENEWALS, secret["id"]))["status"] == "active"


async def test_entities_calendar_and_service(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, _member = clients
    plan = await _list(admin)
    passport = await _add(admin, plan["id"], "Passport", 10, repeat_every=None, repeat_unit=None, category="document", amount=130)
    await _add(admin, plan["id"], "Dog license", -2)
    await _settle(hass)
    soon = hass.states.get("sensor.taskdragon_renewals_due_in_30_days")
    assert soon.state == "1" and soon.attributes["items"][0]["title"] == "Passport" and "130" not in str(soon.attributes)
    assert hass.states.get("sensor.taskdragon_renewals_overdue").state == "1"
    attention = hass.states.get("binary_sensor.taskdragon_renewals_need_attention")
    assert attention.state == "on" and attention.attributes["overdue"][0]["title"] == "Dog license"
    start = dt_util.now() - timedelta(days=5)
    found = await hass.services.async_call(
        "calendar", "get_events", {"entity_id": "calendar.taskdragon_renewals", "start_date_time": start, "end_date_time": start + timedelta(days=30)}, blocking=True, return_response=True
    )
    assert [e["summary"] for e in found["calendar.taskdragon_renewals"]["events"]] == ["Dog license: due", "Passport: expires"]
    assert not [s for s in hass.states.async_all("todo") if "renewals" in s.entity_id]

    done = await hass.services.async_call(DOMAIN, "mark_renewed", {"renewal": "passport", "next_date": "2040-01-15", "amount": 165}, blocking=True, return_response=True)
    assert done == {"renewal_id": passport["id"], "title": "Passport", "due_date": "2040-01-15"}
    assert (await admin.ok({"type": "taskdragon/renewal_board", "plan_id": plan["id"]}))["items"][-1]["amount"] == 165
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "mark_renewed", {"renewal": "Library card"}, blocking=True, return_response=True)


async def test_one_tap_changes_and_undo_over_the_websocket(hass: HomeAssistant, entry, clients) -> None:  # noqa: F811
    admin, member = clients
    plan = await _list(admin)
    gym = await _add(admin, plan["id"], "Gym", 5, amount=300)
    assert (await admin.ok({"type": "taskdragon/get_board"}))["renewals"] == {plan["id"]: 1}
    renewed = await member.ok({"type": "taskdragon/renewal_renew", "renewal_id": gym["id"], "due_date": gym["due_date"], "amount": 310})
    assert renewed["renewal"]["amount"] == 310 and renewed["renewal"]["due_date"] > gym["due_date"]
    assert await admin.error({"type": "taskdragon/renewal_renew", "renewal_id": gym["id"], "due_date": gym["due_date"]}) == "conflict"
    assert (await admin.call({"type": "taskdragon/undo", "token": renewed["undo"]}))["success"] is False, "somebody else's undo"
    await member.ok({"type": "taskdragon/undo", "token": renewed["undo"]})
    (item,) = (await admin.ok({"type": "taskdragon/renewal_board", "plan_id": plan["id"]}))["items"]
    assert item["due_date"] == gym["due_date"] and item["amount"] == 300
    stopped = await admin.ok({"type": "taskdragon/renewal_cancel", "renewal_id": gym["id"], "due_date": gym["due_date"]})
    assert not stopped["renewal"]["active"]
    assert (await admin.ok({"type": "taskdragon/renewal_resume", "renewal_id": gym["id"]}))["renewal"]["active"]
    deleted = await admin.ok({"type": "taskdragon/renewal_delete", "renewal_id": gym["id"]})
    await admin.ok({"type": "taskdragon/undo", "token": deleted["undo"]})
    assert len((await admin.ok({"type": "taskdragon/renewal_board", "plan_id": plan["id"]}))["items"]) == 1


async def test_files_follow_the_list(hass: HomeAssistant, entry, clients, hass_client, hass_client_no_auth, hass_read_only_access_token) -> None:  # noqa: F811
    admin, member = clients
    shared = await _list(admin)
    mine = await admin.ok({"type": "taskdragon/save_plan", "plan": {"name": "My papers", "archetype": "renewals", "is_private": True}})
    policy = await _add(admin, shared["id"], "Car insurance", 20)
    secret = await _add(admin, mine["id"], "Ring insurance", 20)
    alex, sam = await hass_client(), await hass_client(hass_read_only_access_token)

    async def upload(client, renewal_id: str, data: bytes = PDF, name: str = "policy.pdf"):
        form = aiohttp.FormData()
        form.add_field("renewal_id", renewal_id)
        form.add_field("file", data, filename=name, content_type="text/html")
        return await client.post("/api/taskdragon/documents", data=form)

    first = await upload(alex, policy["id"])
    assert first.status == 200
    doc = await first.json()
    assert doc["renewal_id"] == policy["id"] and "sha256" not in doc
    hidden = await (await upload(alex, secret["id"])).json()
    assert (await upload(sam, secret["id"])).status == 404
    assert (await upload(alex, policy["id"], b"<html><script>alert(1)</script></html>", "x.html")).status == 415
    path = "/api/taskdragon/documents/"
    got = await sam.get(path + doc["id"])
    assert got.status == 200 and await got.read() == PDF and "sandbox" in got.headers["Content-Security-Policy"]
    assert (await sam.get(path + hidden["id"])).status == 404
    assert (await (await hass_client_no_auth()).get(path + doc["id"])).status == 401
    # The two share one file on disk: deleting one leaves the other's.
    removed = await admin.ok({"type": "taskdragon/renewal_delete_document", "doc_id": doc["id"]})
    assert (await alex.get(path + doc["id"])).status == 404 and (await alex.get(path + hidden["id"])).status == 200
    await admin.ok({"type": "taskdragon/undo", "token": removed["undo"]})
    assert (await alex.get(path + doc["id"])).status == 200
    linked = await member.ok({"type": "taskdragon/renewal_add_link", "renewal_id": policy["id"], "url": "https://example.com/policy"})
    assert [d["kind"] for d in linked["documents"]] == ["file", "link"] or [d["kind"] for d in linked["documents"]] == ["link", "file"]
    assert (await member.call({"type": "taskdragon/renewal_add_link", "renewal_id": policy["id"], "url": "javascript:alert(1)"}))["success"] is False
