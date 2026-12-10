"""Store-arrival nudges against a real Home Assistant core (with its real zone integration)."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.taskdragon.const import DOMAIN, EVENT_STORE_ARRIVAL
from custom_components.taskdragon.coordinator import NUDGES_META

OPTIONS = {"people": [{"entity_id": "person.alex"}, {"entity_id": "person.sam"}], "rollover_hour": 0}


class WS:
    def __init__(self, client) -> None:
        self.client = client
        self._ids = iter(range(1, 100000))

    async def call(self, message: dict) -> dict:
        msg_id = next(self._ids)
        await self.client.send_json({"id": msg_id, **message})
        while True:
            reply = await self.client.receive_json()
            if reply.get("id") == msg_id and reply.get("type") != "event":
                return reply

    async def ok(self, message: dict):
        reply = await self.call(message)
        assert reply["success"], reply
        return reply["result"]


@pytest.fixture
async def entry(hass: HomeAssistant, hass_admin_user, hass_read_only_user) -> MockConfigEntry:
    hass.states.async_set("person.alex", "home", {"friendly_name": "Alex", "user_id": hass_admin_user.id})
    hass.states.async_set("person.sam", "home", {"friendly_name": "Sam", "user_id": hass_read_only_user.id})
    hass.states.async_set("person.guest", "not_home", {"friendly_name": "Guest"})
    # The zone's name differs from its entity id: matching must not depend on either.
    zones = [
        {"name": "Costco Wholesale", "latitude": 40.0, "longitude": -90.0, "radius": 150},
        {"name": "Target", "latitude": 41.0, "longitude": -90.0, "radius": 150},
    ]
    assert await async_setup_component(hass, "zone", {"zone": zones})
    config_entry = MockConfigEntry(domain=DOMAIN, title="TaskDragon", version=1, minor_version=2, data={}, options=OPTIONS)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("zone.costco_wholesale") is not None
    yield config_entry
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
async def clients(hass: HomeAssistant, entry, hass_ws_client, hass_access_token, hass_read_only_access_token):
    return WS(await hass_ws_client(hass, hass_access_token)), WS(await hass_ws_client(hass, hass_read_only_access_token))


@pytest.fixture
def phones(hass: HomeAssistant, hass_admin_user, hass_read_only_user) -> dict[str, list[dict]]:
    sent: dict[str, list[dict]] = {"alex": [], "sam": []}
    for service, key in (("mobile_app_pixel_8", "alex"), ("mobile_app_sams_iphone", "sam")):
        hass.services.async_register("notify", service, lambda call, key=key: sent[key].append(dict(call.data)))
    MockConfigEntry(domain="mobile_app", title="Pixel 8", data={"device_name": "Pixel 8", "user_id": hass_admin_user.id}).add_to_hass(hass)
    MockConfigEntry(domain="mobile_app", title="Sams iPhone", data={"device_name": "Sams iPhone", "user_id": hass_read_only_user.id}).add_to_hass(hass)
    return sent


async def _go(hass: HomeAssistant, person: str, where: str) -> None:
    """Move someone (a person's state is the *name* of the zone they're in)."""
    state = hass.states.get(person)
    hass.states.async_set(person, where, dict(state.attributes))
    # Person -> zone -> TaskDragon: Home Assistant delivers each state change one turn of the
    # event loop later, and async_block_till_done alone only waits for the first of them.
    for _hop in range(3):
        await hass.async_block_till_done()


async def _plan(ws: WS, name: str) -> dict:
    board = await ws.ok({"type": "taskdragon/get_board"})
    return next(p for p in board["plans"] if p["name"] == name)


async def _set_store(hass: HomeAssistant, ws: WS, plan: dict, zone: str | None) -> None:
    await ws.ok({"type": "taskdragon/save_plan", "plan": {"id": plan["id"], "settings": {"zone_entity_id": zone}}})
    await hass.async_block_till_done()


async def _add(hass: HomeAssistant, ws: WS, plan: dict, *names: str) -> list[dict]:
    tasks = [await ws.ok({"type": "taskdragon/save_task", "task": {"plan_id": plan["id"], "summary": name}}) for name in names]
    await hass.async_block_till_done()
    return tasks


async def _forget(hass: HomeAssistant, entry) -> None:
    """Drop the quiet times, as if they had run out."""
    await entry.runtime_data.db.set_meta(NUDGES_META, {})


async def test_arriving_sends_the_list_to_that_person_only(hass: HomeAssistant, entry, clients, phones) -> None:
    _admin, member = clients
    events = async_capture_events(hass, EVENT_STORE_ARRIVAL)
    groceries = await _plan(member, "Groceries")
    milk, bananas = await _add(hass, member, groceries, "Milk", "Bananas")
    await _set_store(hass, member, groceries, "zone.costco_wholesale")

    await _go(hass, "person.sam", "Target")
    assert phones == {"alex": [], "sam": []}, "another zone"
    await _go(hass, "person.sam", "Costco Wholesale")
    assert phones["alex"] == [] and len(phones["sam"]) == 1
    sent = phones["sam"][0]
    assert sent["title"] == "Costco Wholesale: 2 things to get"
    assert "Milk" in sent["message"] and "Bananas" in sent["message"] and sent["message"].startswith("Groceries: ")
    assert sent["data"]["url"] == f"/taskdragon?plan={groceries['id']}"
    assert len(events) == 1
    assert events[0].data == {"person": "person.sam", "zone": "zone.costco_wholesale", "zone_name": "Costco Wholesale", "plan_ids": [groceries["id"]], "items": 2}

    # Out and back in again within two hours: quiet. Somebody else arriving has their own quiet time.
    await _go(hass, "person.sam", "not_home")
    await _go(hass, "person.sam", "Costco Wholesale")
    assert len(phones["sam"]) == 1
    await _go(hass, "person.alex", "Costco Wholesale")
    assert len(phones["alex"]) == 1 and len(phones["sam"]) == 1

    # Nothing left to get: nothing to say.
    for task in (milk, bananas):
        await member.ok({"type": "taskdragon/set_completed", "uid": task["uid"], "completed": True})
    await _forget(hass, entry)
    await _go(hass, "person.sam", "not_home")
    await _go(hass, "person.sam", "Costco Wholesale")
    assert len(phones["sam"]) == 1
    # Clearing the store stops the nudges.
    await _add(hass, member, groceries, "Eggs")
    await _set_store(hass, member, groceries, None)
    await _go(hass, "person.sam", "not_home")
    await _go(hass, "person.sam", "Costco Wholesale")
    assert len(phones["sam"]) == 1


async def test_someone_outside_the_household_is_not_nudged(hass: HomeAssistant, entry, clients, phones) -> None:
    admin, _member = clients
    events = async_capture_events(hass, EVENT_STORE_ARRIVAL)
    groceries = await _plan(admin, "Groceries")
    await _add(hass, admin, groceries, "Milk")
    await _set_store(hass, admin, groceries, "zone.costco_wholesale")
    await _go(hass, "person.guest", "Costco Wholesale")
    assert phones == {"alex": [], "sam": []} and not events


async def test_private_lists_only_reach_people_they_are_shared_with(hass: HomeAssistant, entry, clients, phones) -> None:
    admin, member = clients
    events = async_capture_events(hass, EVENT_STORE_ARRIVAL)
    secret = await admin.ok(
        {"type": "taskdragon/save_plan", "plan": {"name": "Sam's birthday", "archetype": "shopping_errands", "is_private": True, "settings": {"zone_entity_id": "zone.target"}}}
    )
    await _add(hass, admin, secret, "Surprise cake")
    coordinator = entry.runtime_data
    private = await coordinator.db.get_plan(secret["id"])
    assert coordinator.target_services("assigned", [], private) == ["notify.mobile_app_pixel_8"], "reminders too: only the owner's phone"
    assert coordinator.target_services("assigned", ["person.sam"], private) == []
    await _go(hass, "person.sam", "Target")
    assert phones["sam"] == [] and not events
    await _go(hass, "person.alex", "Target")
    assert phones["alex"][0]["message"] == "Sam's birthday: Surprise cake"
    assert not events, "private lists stay off the event bus"

    # A shared list at the same store: Sam's nudge mentions only that one, and so does the event.
    groceries = await _plan(member, "Groceries")
    await _add(hass, member, groceries, "Milk")
    await _set_store(hass, member, groceries, "zone.target")
    await _forget(hass, entry)
    for person in ("person.sam", "person.alex"):
        await _go(hass, person, "not_home")
        await _go(hass, person, "Target")
    assert [n["message"] for n in phones["sam"]] == ["Groceries: Milk"] and phones["sam"][0]["title"] == "Target: 1 thing to get"
    assert "Surprise cake" in phones["alex"][-1]["message"] and "Milk" in phones["alex"][-1]["message"]
    assert all(e.data["plan_ids"] == [groceries["id"]] and e.data["items"] == 1 for e in events) and len(events) == 2


async def test_not_today_quiets_only_whoever_tapped_it(hass: HomeAssistant, entry, clients, phones, hass_read_only_user) -> None:
    admin, _member = clients
    groceries = await _plan(admin, "Groceries")
    await _add(hass, admin, groceries, "Milk")
    await _set_store(hass, admin, groceries, "zone.costco_wholesale")
    action = "TASKDRAGON_STORE_MUTE_costco_wholesale"
    hass.bus.async_fire("mobile_app_notification_action", {"action": action}, context=Context(user_id=hass_read_only_user.id))
    # A button for a zone no list uses is ignored rather than remembered.
    hass.bus.async_fire("mobile_app_notification_action", {"action": "TASKDRAGON_STORE_MUTE_nowhere"}, context=Context(user_id=hass_read_only_user.id))
    await hass.async_block_till_done()
    assert list(await entry.runtime_data.db.get_meta(NUDGES_META)) == ["person.sam|zone.costco_wholesale"]
    await _go(hass, "person.sam", "Costco Wholesale")
    await _go(hass, "person.alex", "Costco Wholesale")
    assert phones["sam"] == [] and len(phones["alex"]) == 1
    assert phones["alex"][0]["data"]["actions"] == [{"action": action, "title": "Not today"}]


async def test_starting_up_is_not_arriving(hass: HomeAssistant, entry, clients, phones) -> None:
    admin, _member = clients
    groceries = await _plan(admin, "Groceries")
    await _add(hass, admin, groceries, "Milk")
    await _set_store(hass, admin, groceries, "zone.costco_wholesale")
    hass.set_state(CoreState.starting)
    await _go(hass, "person.sam", "Costco Wholesale")
    hass.set_state(CoreState.running)
    assert phones["sam"] == []


async def test_quiet_times_survive_a_reload(hass: HomeAssistant, entry, clients, phones) -> None:
    admin, _member = clients
    groceries = await _plan(admin, "Groceries")
    await _add(hass, admin, groceries, "Milk")
    await _set_store(hass, admin, groceries, "zone.costco_wholesale")
    await _go(hass, "person.sam", "Costco Wholesale")
    assert len(phones["sam"]) == 1
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _go(hass, "person.sam", "not_home")
    await _go(hass, "person.sam", "Costco Wholesale")
    assert len(phones["sam"]) == 1
    await _go(hass, "person.alex", "Costco Wholesale")
    assert len(phones["alex"]) == 1, "the store is watched again after a reload"
