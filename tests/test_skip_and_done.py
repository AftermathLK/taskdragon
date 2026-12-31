"""1.6.6: skipping one occurrence of a repeating task, and Done on maintenance notifications."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from conftest import TZ, plan_by_name
from test_maintenance_manager import maint  # noqa: F401

from taskdragon import recurrence, reminders
from taskdragon.planner import Actor, PlannerError
from taskdragon.timeutil import to_utc_iso

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")


async def _chore(planner, rule: str = "FREQ=WEEKLY;BYDAY=TU", due: str = "2026-10-27", **extra) -> dict:
    chores = await plan_by_name(planner, "Daily Chores")
    return await planner.save_task(
        {"plan_id": chores["id"], "summary": "Vacuum", "due_date": due, "recurrence_mode": "calendar", "recurrence_rule": rule, **extra}, ALEX
    )


async def _undo(planner, result: dict, actor: Actor = ALEX) -> None:
    await planner.undo(planner.stash_undo("skip", result["undo"], actor), actor)


# ---------------------------------------------------------------------------
# Skip this one
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("rule", "due", "expected"),
    [
        ("FREQ=WEEKLY;BYDAY=TU", "2026-10-27", "2026-11-03"),  # due today
        ("FREQ=WEEKLY;BYDAY=TU", "2026-11-03", "2026-11-10"),  # next week's, skipped in advance
        ("FREQ=WEEKLY;BYDAY=TU", "2026-10-20", "2026-10-27"),  # last week's: today's is still to do
        ("FREQ=WEEKLY;BYDAY=TH", "2026-10-15", "2026-10-29"),  # missed twice: never lands in the past
        ("FREQ=DAILY", "2026-10-26", "2026-10-27"),  # yesterday's doesn't take today's along
        ("FREQ=DAILY", "2026-10-27", "2026-10-28"),
        ("FREQ=MONTHLY;BYMONTHDAY=31", "2026-10-31", "2026-11-30"),
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=TU", "2026-10-27", "2026-11-10"),
    ],
)
async def test_skip_moves_to_the_next_date(planner, rule: str, due: str, expected: str) -> None:
    task = await _chore(planner, rule, due)  # today is Tuesday 2026-10-27
    result = await planner.skip_occurrence(task["uid"], due)
    assert result["skipped"] and result["next_due"] == result["task"]["due_date"] == expected
    assert result["task"]["status"] == "needs_action"
    assert await planner.db.completion_history(task["uid"]) == [], "nothing is logged as done"
    await _undo(planner, result)
    assert (await planner.db.get_task(task["uid"]))["due_date"] == due


def test_skipping_a_task_that_repeats_after_completion() -> None:
    def skip(due: date | None) -> date | None:
        return recurrence.date_after_skipping(mode="rolling", rule=None, interval_days=30, current_due=due, anchor=None, today=date(2026, 10, 27))

    assert skip(date(2026, 10, 27)) == skip(date(2026, 10, 1)) == skip(None) == date(2026, 11, 26)
    assert skip(date(2026, 10, 30)) == date(2026, 11, 29)


async def test_skip_keeps_the_streak_and_the_time_of_day(planner, clock) -> None:
    task = await _chore(planner, due_datetime=datetime(2026, 10, 27, 18, 0, tzinfo=TZ).isoformat())
    await planner.db.update_task(task["uid"], {"streak": 4})
    result = await planner.skip_occurrence(task["uid"])
    # Clocks go back on 1 November: 18:00 stays 18:00.
    assert result["task"]["due_datetime"] == to_utc_iso(datetime(2026, 11, 3, 18, 0, tzinfo=TZ))
    clock.set_local(2026, 10, 30, 9, 0)
    await planner.process_rollover()
    assert (await planner.db.get_task(task["uid"]))["streak"] == 4
    clock.set_local(2026, 11, 3, 19, 0)
    await planner.set_completed(task["uid"], True, ALEX)
    assert (await planner.db.get_task(task["uid"]))["streak"] == 5


async def test_a_double_tap_skips_once(planner) -> None:
    task = await _chore(planner)
    assert (await planner.skip_occurrence(task["uid"], "2026-10-27"))["skipped"]
    again = await planner.skip_occurrence(task["uid"], "2026-10-27")
    assert not again["skipped"] and again["undo"] is None and again["next_due"] == "2026-11-03"
    # Somebody finished it while it was still on this screen.
    done = await _chore(planner)
    await planner.set_completed(done["uid"], True, SAM)
    late = await planner.skip_occurrence(done["uid"], "2026-10-27")
    assert not late["skipped"] and late["task"]["status"] == "completed" and late["next_due"] == "2026-11-03"


async def test_skip_wakes_it_and_restarts_its_checklist(planner) -> None:
    task = await _chore(planner)
    ticked = await planner.save_task({"parent_uid": task["uid"], "summary": "Stairs"}, ALEX)
    await planner.save_task({"parent_uid": task["uid"], "summary": "Hall"}, ALEX)
    await planner.set_completed(ticked["uid"], True, ALEX)
    waiting = await _chore(planner, "FREQ=DAILY", blocked_by=[task["uid"]])
    await planner.snooze_context(task["uid"], "person_home", {"person": "person.sam"}, ALEX)

    result = await planner.skip_occurrence(task["uid"], "2026-10-27")
    assert result["task"]["status"] == "needs_action" and result["task"]["snoozed_until"] is None
    assert await planner.db.list_snooze_rules() == []
    assert {c["status"] for c in await planner.db.descendants(task["uid"])} == {"needs_action"}
    assert (await planner.db.get_task(waiting["uid"]))["status"] == "blocked", "it wasn't done, so what waits for it still waits"

    await _undo(planner, result)
    back = await planner.db.get_task(task["uid"])
    assert (back["due_date"], back["status"], back["status_before_snooze"]) == ("2026-10-27", "snoozed", "needs_action")
    assert [r["rule_type"] for r in await planner.db.list_snooze_rules()] == ["person_home"]
    assert (await planner.db.get_task(ticked["uid"]))["status"] == "completed"
    # A blocked task can be skipped too, and stays blocked.
    assert (await planner.skip_occurrence(waiting["uid"]))["task"]["status"] == "blocked"


async def test_what_cannot_be_skipped_or_undone(planner) -> None:
    once = await _chore(planner, recurrence_mode="none")
    with pytest.raises(PlannerError, match="repeating"):
        await planner.skip_occurrence(once["uid"])
    last = await _chore(planner, "FREQ=WEEKLY;BYDAY=TU;UNTIL=20261028")
    with pytest.raises(PlannerError, match="last time"):
        await planner.skip_occurrence(last["uid"])
    assert (await planner.db.get_task(last["uid"]))["due_date"] == "2026-10-27"

    task = await _chore(planner)
    result = await planner.skip_occurrence(task["uid"])
    await planner.save_task({"uid": task["uid"], "due_date": "2026-11-05"}, ALEX)
    with pytest.raises(PlannerError, match="changed"):
        await _undo(planner, result)
    assert (await planner.db.get_task(task["uid"]))["due_date"] == "2026-11-05"

    private = await planner.create_plan({"name": "Mine", "archetype": "quick_list", "is_private": True}, ALEX)
    secret = await _chore(planner, plan_id=private["id"])
    result = await planner.skip_occurrence(secret["uid"])
    with pytest.raises(PlannerError):
        await _undo(planner, result, SAM)


async def test_a_skipped_occurrence_is_not_reminded(planner, clock) -> None:
    task = await _chore(planner, remind_target="assigned", remind_time="18:00")
    await planner.skip_occurrence(task["uid"])
    clock.set_local(2026, 10, 27, 18, 0)
    assert await planner.due_reminders() == []
    clock.set_local(2026, 11, 3, 18, 0)
    assert [t["uid"] for t in await planner.due_reminders()] == [task["uid"]]


# ---------------------------------------------------------------------------
# Done on a maintenance notification
# ---------------------------------------------------------------------------
def test_the_maintenance_button_is_told_apart() -> None:
    [button] = reminders.maintenance_actions("abc-123")
    assert button == {"action": "TASKDRAGON_MAINT_DONE_abc-123", "title": "Done"}
    assert reminders.parse_maintenance_done(button["action"]) == "abc-123"
    assert reminders.parse_action(button["action"]) is None
    for other in ("TASKDRAGON_DONE_abc-123", "TASKDRAGON_MAINT_DONE_", "TASKDRAGON_MAINT_DONE_a b", None, 3):
        assert reminders.parse_maintenance_done(other) is None


async def test_done_counts_once_while_the_task_needs_doing(planner, maint) -> None:  # noqa: F811
    plan = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": plan["id"], "name": "Furnace"}, ALEX)
    part = await maint.save_part({"plan_id": plan["id"], "object_id": furnace["id"], "part_name": "Filter", "current_stock": 5}, ALEX)
    task = await maint.save_task(
        {"object_id": furnace["id"], "name": "Replace Filter", "schedule_mode": "rolling", "interval_value": 3, "interval_unit": "months", "next_due": "2026-10-27", "parts": [{"part_id": part["id"], "quantity": 1}]}, ALEX
    )
    [transition] = await maint.tick()
    assert transition["task_id"] == task["id"] and transition["require_nfc"] is False

    assert await maint.complete_from_notification(task["id"], SAM) is True
    # The other phone still shows the notification, and so does this one until it's dismissed.
    assert await maint.complete_from_notification(task["id"], ALEX) is False
    history = [e for e in await maint.db.rows(maint_events()) if e["task_id"] == task["id"] and e["kind"] == "completed"]
    assert [e["user_name"] for e in history] == ["Sam"]
    assert (await maint._part(part["id"]))["current_stock"] == 4


def maint_events():
    from taskdragon.database import MEVENTS

    return MEVENTS


async def test_done_respects_nfc_and_private_plans(planner, maint) -> None:  # noqa: F811
    plan = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": plan["id"], "name": "Furnace"}, ALEX)
    scan = await maint.save_task({"object_id": furnace["id"], "name": "Inspect", "schedule_mode": "planned", "interval_value": 1, "interval_unit": "years", "next_due": "2026-10-27", "require_nfc": True}, ALEX)
    assert [t["require_nfc"] for t in await maint.tick()] == [True]
    with pytest.raises(PlannerError, match="NFC"):
        await maint.complete_from_notification(scan["id"], ALEX)

    private = await planner.create_plan({"name": "My garage", "archetype": "home_maintenance", "is_private": True}, SAM)
    car = await maint.save_object({"plan_id": private["id"], "name": "Car"}, SAM)
    oil = await maint.save_task({"object_id": car["id"], "name": "Oil", "schedule_mode": "rolling", "interval_value": 6, "interval_unit": "months", "next_due": "2026-10-27"}, SAM)
    with pytest.raises(PlannerError):
        await maint.complete_from_notification(oil["id"], ALEX)
    assert (await maint._task(oil["id"]))["last_done"] is None
