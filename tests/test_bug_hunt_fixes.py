"""Regression tests for the bugs fixed in 1.6.5 (the wishlist one is in test_hoard.py)."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from conftest import TZ, plan_by_name

from taskdragon import recurrence
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import SYSTEM, Actor
from taskdragon.timeutil import utc_now_iso
from taskdragon.units import name_key, parse_item

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)


# ---------------------------------------------------------------------------
# Shopping items
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    ["2% milk", "100 % orange juice", "7up", "7-up", "7 up", "9V batteries", "9-volt battery", "3M command hooks", "3-in-1 oil",
     "2 in 1 shampoo", "5 hour energy", "2 ply toilet paper", '9" pie crusts', "12-pack soda"],
)
def test_a_number_in_the_name_stays_there(text: str) -> None:
    item = parse_item(text)
    assert item.name == text and item.quantity is None


@pytest.mark.parametrize(
    ("text", "name", "raw"),
    [
        ("500g flour", "Flour", "500g"),
        ("2lbs ground beef", "Ground beef", "2lbs"),
        ("12fl oz soda", "Soda", "12fl oz"),
        ("1/2cup sugar", "Sugar", "1/2cup"),
        ("3 eggs", "Eggs", "3"),
        ("2-3 lbs potatoes", "Potatoes", "2-3 lbs"),
        ("2 2% milk", "2% milk", "2"),
        ("2x 7up", "7up", "2"),
        ("7up x2", "7up", "x2"),
        ("1 gallon 2% milk", "2% milk", "1 gallon"),
    ],
)
def test_amounts_are_still_read(text: str, name: str, raw: str) -> None:
    item = parse_item(text)
    assert (item.name, item.raw_quantity) == (name, raw) and item.quantity is not None


async def test_numbered_items_do_not_merge(planner) -> None:
    groceries = await planner.grocery_plan()
    for text in ("milk", "2% milk", "1% milk", "7up", "2% milk"):
        await planner.add_shopping_item(groceries["id"], text)
    tasks = {t["summary"]: t for t in await planner.db.list_tasks(groceries["id"])}
    assert set(tasks) == {"Milk", "2% milk", "1% milk", "7up"}
    assert tasks["2% milk"]["category"] == tasks["Milk"]["category"]


@pytest.mark.parametrize("many", ["cookies", "pies", "smoothies", "veggies", "berries", "cherries", "tomatoes"])
def test_plurals_match_their_singular(many: str) -> None:
    one = {"berries": "berry", "cherries": "cherry", "tomatoes": "tomato"}.get(many, many[:-1])
    assert name_key(many) == name_key(one)


async def test_learned_aisles_follow_a_changed_key(planner) -> None:
    groceries = await planner.grocery_plan()
    async with planner.db.transaction():
        await planner.db.tx_bump_item_history(groceries["id"], "cooky", "Cookies", "Snacks")  # as saved before 1.6.5
        await planner.db.tx_bump_item_history(groceries["id"], "cookie", "Cookie", None)
        await planner.db.tx_bump_item_history(groceries["id"], "berry", "Berries", "Produce")
    for _ in range(2):  # every start runs it
        await planner.ensure_defaults()
        rows = {r["name_key"]: r for r in await planner.db.item_history(groceries["id"])}
        assert set(rows) == {"cookie", "berry"}
        assert rows["cookie"]["category"] == "Snacks" and rows["cookie"]["times_added"] == 2


# ---------------------------------------------------------------------------
# Undo on a list synced with Mealie
# ---------------------------------------------------------------------------
async def _linked_milk(planner) -> dict:
    groceries = await planner.grocery_plan()
    task = (await planner.add_shopping_item(groceries["id"], "milk"))["task"]
    await planner.db.update_task(task["uid"], {"external_id": "m1", "sync_hash": "h", "synced_at": utc_now_iso()}, touch=False)
    return task


async def test_undo_before_the_sync_keeps_the_mealie_link(planner) -> None:
    task = await _linked_milk(planner)
    token = planner.stash_undo("tasks", await planner.delete_tasks([task["uid"]]), SYSTEM)
    await planner.undo(token, SYSTEM)
    assert (await planner.db.get_task(task["uid"]))["external_id"] == "m1"
    assert await planner.db.tombstones(task["plan_id"]) == []
    # The sync had already read the tombstone, and deletes Mealie's item right after the undo.
    await planner.db.clear_tombstone("m1")
    restored = await planner.db.get_task(task["uid"])
    assert restored["external_id"] is None and restored["synced_at"] is None


async def test_undo_after_the_sync_makes_it_a_new_item(planner) -> None:
    task = await _linked_milk(planner)
    token = planner.stash_undo("tasks", await planner.delete_tasks([task["uid"]]), SYSTEM)
    await planner.db.clear_tombstone("m1")
    await planner.undo(token, SYSTEM)
    restored = await planner.db.get_task(task["uid"])
    assert restored["summary"] == "Milk"
    assert restored["external_id"] is None and restored["sync_hash"] is None and restored["synced_at"] is None


# ---------------------------------------------------------------------------
# Merge import
# ---------------------------------------------------------------------------
async def test_merge_renumbers_maintenance_whose_number_was_reused(db, planner) -> None:
    manager = MaintenanceManager(db, planner)
    plan = await planner.create_plan({"name": "House", "archetype": "home_maintenance"})
    kept = await manager.save_object({"plan_id": plan["id"], "name": "Boiler"})
    old_task = await manager.save_task({"object_id": kept["id"], "name": "Bleed radiators", "interval_value": 12})
    furnace = await manager.save_object({"plan_id": plan["id"], "name": "Furnace"})
    await manager.save_task({"object_id": furnace["id"], "name": "Change filter", "interval_value": 3})
    dump = (await db.export_portable())["tables"]
    await manager.delete_object(furnace["id"])
    await manager.delete_task(old_task["id"])
    dishwasher = await manager.save_object({"plan_id": plan["id"], "name": "Dishwasher"})
    await manager.save_task({"object_id": kept["id"], "name": "Check pressure", "interval_value": 1})
    assert dishwasher["number"] == furnace["number"]

    report = await db.restore_portable(dump, mode="merge")
    objects = {r["name"]: r["number"] for r in await db._fetchall("SELECT name, number FROM maint_objects WHERE plan_id = ?", (plan["id"],))}
    assert objects == {"Boiler": 1, "Dishwasher": 2, "Furnace": 3}
    tasks = {r["name"]: (r["object_id"], r["number"]) for r in await db._fetchall("SELECT name, object_id, number FROM maint_tasks")}
    assert tasks == {"Change filter": (furnace["id"], 1), "Check pressure": (kept["id"], 1), "Bleed radiators": (kept["id"], 2)}
    assert report["warnings"] == ["Furnace is now #3, because #2 is in use", "Bleed radiators is now #2, because #1 is in use"]

    again = await db.restore_portable(dump, mode="merge")
    assert again["warnings"] == [] and again["tables"]["maint_objects"]["inserted"] == 0


# ---------------------------------------------------------------------------
# Snoozing from a notification
# ---------------------------------------------------------------------------
def local(*args: int) -> datetime:
    return datetime(*args, tzinfo=TZ)


async def _reminded(planner, clock, time: str, **extra) -> dict:
    """A task whose reminder just went out on 2026-10-27."""
    chores = await plan_by_name(planner, "Daily Chores")
    task = await planner.save_task(
        {"plan_id": chores["id"], "summary": "Meds", "due_date": "2026-10-27", "remind_target": "assigned", "remind_time": time, **extra}, ALEX
    )
    clock.set_local(2026, 10, 27, *(int(part) for part in time.split(":")))
    due = await planner.due_reminders()
    assert [t["uid"] for t in due] == [task["uid"]]
    await planner.mark_reminded(task["uid"], due[0]["remind_for"])
    return task


async def test_a_reminder_snoozed_late_comes_back(planner, clock) -> None:
    task = await _reminded(planner, clock, "10:00")
    clock.set_local(2026, 10, 27, 19, 30)  # it sat on the phone all day
    await planner.snooze_reminder(task["uid"], local(2026, 10, 27, 20, 30), ALEX)
    clock.set_local(2026, 10, 27, 20, 29)
    await planner.wake_due_snoozes()
    assert await planner.due_reminders() == []
    clock.set_local(2026, 10, 27, 20, 30)
    await planner.wake_due_snoozes()
    due = await planner.due_reminders()
    assert [(t["uid"], t["remind_for"]) for t in due] == [(task["uid"], "2026-10-27")]
    await planner.mark_reminded(task["uid"], due[0]["remind_for"])
    assert await planner.due_reminders() == []


async def test_a_reminder_snoozed_past_midnight_does_not_use_up_the_next_day(planner, clock) -> None:
    task = await _reminded(planner, clock, "23:30", recurrence_mode="calendar", recurrence_rule="FREQ=DAILY")
    await planner.snooze_reminder(task["uid"], local(2026, 10, 28, 0, 30), ALEX)
    clock.set_local(2026, 10, 28, 0, 31)
    await planner.wake_due_snoozes()
    due = await planner.due_reminders()
    assert [t["remind_for"] for t in due] == ["2026-10-27"]
    await planner.mark_reminded(task["uid"], due[0]["remind_for"])
    clock.set_local(2026, 10, 28, 23, 30)
    assert [t["remind_for"] for t in await planner.due_reminders()] == ["2026-10-28"]


async def test_finishing_or_changing_the_task_drops_a_snoozed_reminder(planner, clock) -> None:
    task = await _reminded(planner, clock, "10:00", recurrence_mode="calendar", recurrence_rule="FREQ=DAILY")
    await planner.snooze_reminder(task["uid"], local(2026, 10, 27, 11, 0), ALEX)
    await planner.set_completed(task["uid"], True, ALEX)
    clock.set_local(2026, 10, 27, 11, 1)
    await planner.wake_due_snoozes()
    assert await planner.due_reminders() == []

    other = await _reminded(planner, clock, "12:00")
    await planner.snooze_reminder(other["uid"], local(2026, 10, 27, 13, 0), ALEX)
    changed = await planner.save_task({"uid": other["uid"], "remind_time": "15:00"}, ALEX)
    assert "snoozed_reminder" not in changed["extra"]
    clock.set_local(2026, 10, 27, 13, 1)
    await planner.wake_due_snoozes()
    assert await planner.due_reminders() == []
    clock.set_local(2026, 10, 27, 15, 0)
    assert [t["uid"] for t in await planner.due_reminders()] == [other["uid"]]


# ---------------------------------------------------------------------------
# Repeating tasks
# ---------------------------------------------------------------------------
def test_monthly_uses_the_last_day_of_a_shorter_month() -> None:
    def run(rule: str, start: date, count: int) -> list[str]:
        found, day = [], start
        for _ in range(count):
            day = recurrence.next_calendar_occurrence(rule, start, day)
            found.append(day.isoformat())
        return found

    assert run("FREQ=MONTHLY;BYMONTHDAY=31", date(2027, 1, 31), 4) == ["2027-02-28", "2027-03-31", "2027-04-30", "2027-05-31"]
    assert run("FREQ=MONTHLY;BYMONTHDAY=30", date(2028, 1, 30), 2) == ["2028-02-29", "2028-03-30"]
    assert run("FREQ=MONTHLY;BYMONTHDAY=29", date(2027, 1, 29), 2) == ["2027-02-28", "2027-03-29"]
    assert run("FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=31", date(2027, 1, 31), 3) == ["2027-04-30", "2027-07-31", "2027-10-31"]
    # From a clamped date (a task without a stored series start) it still finds the 31st again.
    assert recurrence.next_calendar_occurrence("FREQ=MONTHLY;BYMONTHDAY=31", date(2027, 2, 28), date(2027, 2, 28)) == date(2027, 3, 31)
    assert run("FREQ=MONTHLY;BYMONTHDAY=15", date(2027, 1, 15), 2) == ["2027-02-15", "2027-03-15"]
    # The calendar and the daily reminders see the same dates.
    rule, start = "FREQ=MONTHLY;BYMONTHDAY=31", date(2027, 1, 31)
    assert recurrence.calendar_occurrences(rule, start, start, date(2027, 4, 30)) == [date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)]
    assert recurrence.latest_calendar_occurrence(rule, start, start, date(2027, 3, 5)) == date(2027, 2, 28)
    assert recurrence.describe("calendar", rule, None) == "Monthly on the last day"
    assert recurrence.describe("calendar", "FREQ=MONTHLY;BYMONTHDAY=30", None) == "Monthly on day 30 (or the last day)"


async def _repeating(planner, rule: str) -> dict:
    chores = await plan_by_name(planner, "Daily Chores")
    return await planner.save_task({"plan_id": chores["id"], "summary": "Vacuum", "recurrence_mode": "calendar", "recurrence_rule": rule}, ALEX)


async def _due_after_completing(planner, uid: str) -> str:
    await planner.set_completed(uid, True, ALEX)
    return (await planner.db.get_task(uid))["due_date"]


async def test_moving_a_plain_weekly_task_moves_its_repeats(planner) -> None:
    task = await _repeating(planner, "FREQ=WEEKLY")
    assert task["due_date"] == "2026-10-27"  # Tuesday
    await planner.save_task({"uid": task["uid"], "due_date": "2026-10-30"}, ALEX)
    assert await _due_after_completing(planner, task["uid"]) == "2026-11-06"


async def test_moving_one_occurrence_keeps_chosen_days(planner) -> None:
    task = await _repeating(planner, "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU")
    assert task["due_date"] == "2026-10-27"
    await planner.save_task({"uid": task["uid"], "due_date": "2026-11-02"}, ALEX)  # put off to Monday
    assert await _due_after_completing(planner, task["uid"]) == "2026-11-10"  # still every other Tuesday


async def test_changing_the_rule_counts_from_the_current_date(planner) -> None:
    task = await _repeating(planner, "FREQ=WEEKLY")
    assert await _due_after_completing(planner, task["uid"]) == "2026-11-03"
    await planner.save_task({"uid": task["uid"], "recurrence_mode": "calendar", "recurrence_rule": "FREQ=WEEKLY;INTERVAL=2"}, ALEX)
    task = await planner.db.get_task(task["uid"])
    assert (task["due_date"], task["extra"]["recurrence_anchor"]) == ("2026-11-03", "2026-11-03")
