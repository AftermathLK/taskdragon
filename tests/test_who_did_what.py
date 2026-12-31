"""1.6.8: the "Who did what" summary."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from conftest import TZ, plan_by_name
from test_maintenance_manager import maint  # noqa: F401

from taskdragon import database
from taskdragon.household_stats import who_did_what
from taskdragon.planner import SYSTEM, Actor
from taskdragon.timeutil import to_utc_iso

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
GUEST = Actor(user_id="u-guest", user_name="Guest")  # signed in, but no person linked
MONDAY, SUNDAY = date(2026, 10, 26), date(2026, 11, 1)  # the clock starts on Tuesday 2026-10-27, 09:00


async def _summary(planner, start: date = MONDAY, end: date = SUNDAY, **kwargs) -> dict:
    return await who_did_what(planner.db, planner, start, end, household=["person.alex", "person.sam"], user_people=kwargs.pop("user_people", {}))


async def _did(planner, actor: Actor, summary: str, plan: str = "Daily Chores", minutes: int | None = None, **extra) -> dict:
    target = await plan_by_name(planner, plan)
    task = await planner.save_task({"plan_id": target["id"], "summary": summary, "estimated_minutes": minutes, **extra}, ALEX)
    await planner.set_completed(task["uid"], True, actor)
    return task


def _by_person(summary: dict) -> dict:
    return {who["person"] or who["name"]: (who["count"], who["minutes"], who["timed"]) for who in summary["people"]}


async def test_counts_time_and_favourites_per_person(planner) -> None:
    for _ in range(3):
        await _did(planner, SAM, "Dishes", minutes=15)
    await _did(planner, SAM, "dishes", minutes=15)  # typed differently, same chore
    await _did(planner, SAM, "Vacuum", minutes=30)
    await _did(planner, SAM, "Call the plumber", plan="Quick List")
    await _did(planner, SAM, "Bins out")
    await _did(planner, ALEX, "Paint the shed", plan="Projects", minutes=90)
    result = await _summary(planner)
    assert _by_person(result) == {"person.sam": (7, 90, 5), "person.alex": (1, 90, 1)}
    assert [who["person"] for who in result["people"]] == ["person.sam", "person.alex"], "most first"
    sam = result["people"][0]
    assert sam["chores"] == [{"summary": "dishes", "count": 4}, {"summary": "Bins out", "count": 1}, {"summary": "Call the plumber", "count": 1}] and sam["more"] == 1
    assert (result["count"], result["timed"], result["automatic"]) == (8, 6, 0)


async def test_everyone_in_the_household_is_listed(planner) -> None:
    assert _by_person(await _summary(planner)) == {"person.alex": (0, 0, 0), "person.sam": (0, 0, 0)}


async def test_shopping_packing_and_private_lists_stay_out(planner) -> None:
    await _did(planner, SAM, "Milk", plan="Groceries")
    await _did(planner, SAM, "Toothbrush", plan="Trip Packing")
    private = await planner.create_plan({"name": "Surprise", "archetype": "quick_list", "is_private": True}, SAM)
    task = await planner.save_task({"plan_id": private["id"], "summary": "Order cake"}, SAM)
    await planner.set_completed(task["uid"], True, SAM)
    assert (await _summary(planner))["count"] == 0
    # A list made private later disappears from the summary as well.
    await _did(planner, SAM, "Wrap presents", plan="Projects")
    assert (await _summary(planner))["count"] == 1
    projects = await plan_by_name(planner, "Projects")
    await planner.update_plan(projects["id"], {"is_private": True}, ALEX)
    assert (await _summary(planner))["count"] == 0


async def test_a_checklist_counts_once_also_after_clearing(planner) -> None:
    chores = await plan_by_name(planner, "Daily Chores")
    task = await planner.save_task({"plan_id": chores["id"], "summary": "Clean the garage", "estimated_minutes": 120}, ALEX)
    for step in ("Sweep", "Shelves"):
        item = await planner.save_task({"parent_uid": task["uid"], "summary": step}, ALEX)
        await planner.set_completed(item["uid"], True, SAM)
    assert (await _summary(planner))["count"] == 0
    await planner.set_completed(task["uid"], True, SAM)
    before = await _summary(planner)
    assert _by_person(before)["person.sam"] == (1, 120, 1)
    await planner.delete_tasks([task["uid"]])
    assert await _summary(planner) == before, "clearing it off the list changes nothing"


@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_a_backup_from_before_the_update(planner, mode: str) -> None:
    """Its history has no minutes or checklists: nothing doubles, and checklist items still don't count as chores."""
    chores = await plan_by_name(planner, "Daily Chores")
    task = await planner.save_task({"plan_id": chores["id"], "summary": "Clean the garage", "estimated_minutes": 120}, ALEX)
    item = await planner.save_task({"parent_uid": task["uid"], "summary": "Sweep"}, ALEX)
    await planner.set_completed(item["uid"], True, SAM)
    await planner.set_completed(task["uid"], True, SAM)
    before = await _summary(planner)
    assert _by_person(before)["person.sam"] == (1, 120, 1)
    dump = await planner.db.export_portable()
    for row in dump["tables"]["completion_logs"]["rows"]:
        del row["minutes"], row["parent_uid"]
    dump["tables"]["completion_logs"].pop("columns", None)
    await planner.db.restore_portable(dump["tables"], mode=mode)
    assert (await planner.db._fetchone("SELECT COUNT(*) FROM completion_logs"))[0] == 2
    assert await _summary(planner) == before


async def test_undo_takes_it_back_and_a_later_estimate_counts(planner) -> None:
    task = await _did(planner, SAM, "Mop")
    assert _by_person(await _summary(planner))["person.sam"] == (1, 0, 0)
    await planner.save_task({"uid": task["uid"], "estimated_minutes": 20}, ALEX)
    assert _by_person(await _summary(planner))["person.sam"] == (1, 20, 1)
    await planner.set_completed(task["uid"], False, SAM)
    assert (await _summary(planner))["count"] == 0


async def test_weeks_turn_at_the_rollover_hour(planner, clock) -> None:
    clock.set_local(2026, 11, 2, 2, 59)  # Monday, before the 3:00 rollover: still Sunday's work
    await _did(planner, SAM, "Late dishes")
    clock.set_local(2026, 11, 2, 3, 0)
    await _did(planner, SAM, "Early dishes")
    assert [c["summary"] for c in (await _summary(planner))["people"][0]["chores"]] == ["Late dishes"]
    assert [c["summary"] for c in (await _summary(planner, date(2026, 11, 2), date(2026, 11, 8)))["people"][0]["chores"]] == ["Early dishes"]


async def test_people_without_a_person_and_automations(planner) -> None:
    await _did(planner, GUEST, "Water plants")
    await _did(planner, SYSTEM, "Robot vacuum")
    result = await _summary(planner)
    assert _by_person(result) == {"Guest": (1, 0, 0), "person.alex": (0, 0, 0), "person.sam": (0, 0, 0)} and result["automatic"] == 1
    # Once that user has a person, the earlier chores are theirs too.
    linked = await _summary(planner, user_people={"u-guest": "person.sam"})
    assert _by_person(linked) == {"person.sam": (1, 0, 0), "person.alex": (0, 0, 0)}


async def test_maintenance_counts_on_the_day_it_was_done(planner, maint) -> None:  # noqa: F811
    plan = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": plan["id"], "name": "Furnace"}, ALEX)
    task = await maint.save_task({"object_id": furnace["id"], "name": "Replace Filter", "schedule_mode": "rolling", "interval_value": 1, "interval_unit": "days"}, ALEX)
    await maint.complete(task["id"], ALEX, duration_minutes=10)
    await maint.complete(task["id"], ALEX, performed_by="person.sam", completed_at="2026-10-26")  # Monday, picked by date
    await maint.complete(task["id"], ALEX, completed_at="2026-10-25")  # the Sunday before
    await maint.complete(task["id"], SYSTEM, method="auto_recovery")
    result = await _summary(planner)
    assert _by_person(result) == {"person.alex": (1, 10, 1), "person.sam": (1, 0, 0)} and result["automatic"] == 0
    assert result["people"][0]["chores"] == [{"summary": "Furnace: Replace Filter", "count": 1}]
    assert _by_person(await _summary(planner, date(2026, 10, 19), date(2026, 10, 25)))["person.alex"] == (1, 0, 0)


async def test_earlier_completions_get_their_minutes_and_checklists(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "taskdragon.db")
    with monkeypatch.context() as patch:
        patch.setattr(database, "MIGRATIONS", database.MIGRATIONS[:9])
        old = database.TaskDragonDB(path)
        await old.async_open()
        await old.conn.execute("INSERT INTO plans (id, name, archetype, created_at, updated_at) VALUES ('p', 'Chores', 'daily_chores', '2026', '2026')")
        for uid, parent, minutes in (("t", None, 25), ("sub", "t", None)):
            await old.conn.execute(
                "INSERT INTO tasks (uid, plan_id, parent_uid, summary, estimated_minutes, created_at, updated_at) VALUES (?, 'p', ?, ?, ?, '2026', '2026')", (uid, parent, uid, minutes)
            )
        for uid in ("t", "sub", "gone"):
            await old.conn.execute(
                "INSERT INTO completion_logs (task_uid, plan_id, summary, person_entity_id, completed_at) VALUES (?, 'p', ?, 'person.sam', ?)",
                (uid, uid, to_utc_iso(datetime(2026, 10, 27, 9, 0, tzinfo=TZ))),
            )
        await old.async_close()
    db = database.TaskDragonDB(path)
    await db.async_open()
    try:
        assert await db.schema_version() == 11
        rows = await db.finished_tasks(["p"], "2026-10-27", "2026-10-28")
        assert [(row["summary"], row["minutes"]) for row in rows] == [("t", 25), ("gone", None)]
        assert await db.finished_tasks([], "2026", "2027") == await db.finished_maintenance([], "2026", "2027") == []
    finally:
        await db.async_close()
