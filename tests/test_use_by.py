"""Use-by dates on pantry items: what counts as soon, what restocking does to a date, and who may be reminded."""

from __future__ import annotations

from datetime import date

import pytest
from conftest import plan_by_name
from test_household_stats import maint  # noqa: F401 - fixture

from taskdragon import use_by as u
from taskdragon.barcode_manager import BarcodeManager
from taskdragon.household_stats import household_snapshot
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import Actor, PlannerError

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
TODAY = date(2026, 10, 27)


def item(name: str, use_by: str | None, state: str = "in_stock") -> dict:
    return {"name": name, "use_by": use_by, "stock_state": state}


def test_what_to_use_up_soon() -> None:
    assert u.days_left(item("Milk", "2026-10-29"), TODAY) == 2
    assert u.days_left(item("Milk", "2026-10-20"), TODAY) == -7
    assert u.days_left(item("Milk", None), TODAY) is None
    assert u.days_left(item("Milk", "2026-10-29", "out"), TODAY) is None, "nothing left to use up"
    assert u.days_left(item("Milk", "2026-10-29", "low"), TODAY) == 2
    rows = u.use_soon(
        [item("Rice", "2027-01-01"), item("Spinach", "2026-10-30"), item("milk", "2026-10-27"), item("Eggs", "2026-10-31"), item("Ham", "2026-10-25"), item("Butter", "2026-10-27")],
        TODAY,
    )
    assert [(i["name"], left) for i, left in rows] == [("Ham", -2), ("Butter", 0), ("milk", 0), ("Spinach", 3)]


def test_a_reminder_goes_out_twice_per_item_not_daily() -> None:
    sent = [day for day in range(20, 32) if u.reminder_due(u.use_soon([item("Milk", "2026-10-28")], date(2026, 10, day)))]
    assert sent == [25, 28], "three days before, and on the day"
    assert not u.reminder_due([])


def test_reminder_words() -> None:
    rows = u.use_soon([item("Ham", "2026-10-26"), item("Cream", "2026-10-24"), item("Milk", "2026-10-27"), item("Eggs", "2026-10-28"), item("Spinach", "2026-10-30")], TODAY)
    assert u.reminder_text(rows) == ("Use it up soon", "Cream (3 days past), Ham (1 day past), Milk (today), Eggs (tomorrow), Spinach (in 3 days)")
    many = u.use_soon([item(f"Item {n}", "2026-10-27") for n in range(10)], TODAY)
    assert u.reminder_text(many)[1].endswith("Item 7 (today), 2 more")
    data = u.notification_data("abc", "/taskdragon?plan=abc")
    assert data["url"] == data["clickAction"] == "/taskdragon?plan=abc" and data["tag"] == "taskdragon-useby-abc" and data["importance"] == "high"


async def test_a_date_is_stored_and_checked(planner) -> None:
    pantry = await plan_by_name(planner, "Pantry & Spices")
    milk = await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Milk", "use_by": "2026-11-01"})
    assert milk["use_by"] == "2026-11-01"
    assert (await planner.save_pantry_item({"id": milk["id"], "notes": "2%"}))["use_by"] == "2026-11-01", "left alone when it isn't sent"
    assert next(i for i in (await planner.get_board(actor=ALEX))["pantry"] if i["id"] == milk["id"])["use_by"] == "2026-11-01"
    with pytest.raises(PlannerError) as err:
        await planner.save_pantry_item({"id": milk["id"], "use_by": "next week"})
    assert err.value.code == "invalid"
    for empty in (None, ""):
        await planner.save_pantry_item({"id": milk["id"], "use_by": "2026-11-01"})
        assert (await planner.save_pantry_item({"id": milk["id"], "use_by": empty}))["use_by"] is None
    assert (await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Salt"}))["use_by"] is None


async def test_restocking_drops_the_old_date(planner) -> None:
    pantry = await plan_by_name(planner, "Pantry & Spices")
    groceries = await plan_by_name(planner, "Groceries")

    async def milk(use_by: str, state: str = "in_stock") -> str:
        saved = await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Milk", "use_by": use_by, "low_action": "none"})
        if state != "in_stock":
            await planner.set_pantry_state(saved["id"], state, "none", ALEX)
        return saved["id"]

    async def date_of(item_id: str):
        return (await planner.db.get_pantry_item(item_id))["use_by"]

    for state in ("low", "out"):
        item_id = await milk("2026-11-01", state)
        assert await date_of(item_id) == "2026-11-01", "running low doesn't change when it goes off"
        restocked = await planner.set_pantry_state(item_id, "in_stock", actor=ALEX)
        assert restocked["item"]["use_by"] is None
    fresh = await milk("2026-11-01")
    await planner.set_pantry_state(fresh, "in_stock", actor=ALEX)
    assert await date_of(fresh) == "2026-11-01", "already in stock and still good: that date stands"
    gone_off = await milk("2026-10-26")
    await planner.set_pantry_state(gone_off, "in_stock", actor=ALEX)
    assert await date_of(gone_off) is None, "scanned again after it went off: it must be a new one"
    # Buying it off the shopping list restocks it too.
    bought = await milk("2026-11-01")
    await planner.set_pantry_state(bought, "out", "shopping", ALEX)
    task = next(t for t in await planner.db.list_tasks(plan_ids=[groceries["id"]]) if t["source_ref"] == f"shop:{bought}")
    await planner.set_completed(task["uid"], True, ALEX)
    item_now = await planner.db.get_pantry_item(bought)
    assert item_now["stock_state"] == "in_stock" and item_now["use_by"] is None


async def test_undoing_a_scan_brings_the_date_back(planner) -> None:
    MaintenanceManager(planner.db, planner)
    scan = BarcodeManager(db=planner.db, planner=planner)
    pantry = await plan_by_name(planner, "Pantry & Spices")
    milk = await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Milk", "use_by": "2026-11-01", "low_action": "none"})
    await planner.set_pantry_state(milk["id"], "low", "none", ALEX)
    restocked = await scan.bind("4006381333931", ALEX, target_type="pantry_item", target_id=milk["id"], apply_default=True)
    assert (await planner.db.get_pantry_item(milk["id"]))["use_by"] is None
    await planner.undo(restocked["applied"]["undo"], ALEX)
    back = await planner.db.get_pantry_item(milk["id"])
    assert (back["stock_state"], back["use_by"]) == ("low", "2026-11-01")


async def test_reminder_settings_belong_to_pantries(planner) -> None:
    planner.reminder_allowed = lambda target, actor: target in ("assigned", "notify.mobile_app_pixel") or actor.is_admin
    pantry = await plan_by_name(planner, "Pantry & Spices")
    saved = await planner.update_plan(pantry["id"], {"settings": {"use_by_target": "assigned", "use_by_time": "8:30"}}, SAM)
    assert (saved["settings"]["use_by_target"], saved["settings"]["use_by_time"]) == ("assigned", "08:30")
    for bad in ({"use_by_target": "light.kitchen"}, {"use_by_target": "notify.telegram"}, {"use_by_time": "noonish"}):
        with pytest.raises(PlannerError) as err:
            await planner.update_plan(pantry["id"], {"settings": bad}, SAM)
        assert err.value.code == "invalid"
    await planner.update_plan(pantry["id"], {"settings": {"use_by_target": "notify.telegram"}}, ALEX)
    # A member may change other settings without being refused for a service an administrator picked.
    kept = await planner.update_plan(pantry["id"], {"settings": {"use_by_target": "notify.telegram", "use_by_time": "10:00"}}, SAM)
    assert kept["settings"]["use_by_time"] == "10:00"
    off = await planner.update_plan(pantry["id"], {"settings": {"use_by_target": None, "use_by_time": None}}, SAM)
    assert not {"use_by_target", "use_by_time"} & set(off["settings"])
    groceries = await plan_by_name(planner, "Groceries")
    with pytest.raises(PlannerError):
        await planner.update_plan(groceries["id"], {"settings": {"use_by_target": "assigned"}}, ALEX)


async def test_the_sensor_counts_household_pantries_only(planner, maint) -> None:  # noqa: F811
    pantry = await plan_by_name(planner, "Pantry & Spices")
    for name, use_by in (("Milk", "2026-10-28"), ("Ham", "2026-10-25"), ("Rice", "2027-05-01"), ("Salt", None)):
        await planner.save_pantry_item({"plan_id": pantry["id"], "name": name, "use_by": use_by})
    private = await planner.create_plan({"name": "Alex's snacks", "archetype": "pantry_spices", "is_private": True}, ALEX)
    await planner.save_pantry_item({"plan_id": private["id"], "name": "Birthday cake", "use_by": "2026-10-28"})
    stats = (await household_snapshot(planner.db, planner, maint, []))["pantry"]
    assert (stats["use_soon"], stats["past_use_by"], stats["low"], stats["out"]) == (2, 1, 0, 0)
    assert stats["use_soon_items"] == [
        {"name": "Ham", "use_by": "2026-10-25", "days_left": -2, "plan": "Pantry & Spices"},
        {"name": "Milk", "use_by": "2026-10-28", "days_left": 1, "plan": "Pantry & Spices"},
    ]
