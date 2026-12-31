"""1.6.7: reminders some days ahead of the due date, and warranty dates on the maintenance calendar."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from conftest import TZ, plan_by_name
from test_maintenance_manager import maint  # noqa: F401

from taskdragon import database, reminders
from taskdragon.calendar_feed import maintenance_events
from taskdragon.planner import Actor, PlannerError
from taskdragon.timeutil import to_utc_iso

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)


async def _task(planner, due: str, days: int | None, **extra) -> dict:
    chores = await plan_by_name(planner, "Daily Chores")
    return await planner.save_task(
        {"plan_id": chores["id"], "summary": "Renew registration", "due_date": due, "remind_target": "assigned", "remind_time": "09:30", "remind_days_before": days, **extra}, ALEX
    )


async def _sent(planner) -> list[tuple[str, int]]:
    """Send what is due right now, the way the coordinator does: ``(due date, days left)`` of each."""
    out = []
    for task in await planner.due_reminders():
        await planner.mark_reminded(task["uid"], task["remind_for"], early=task["days_left"] > 0)
        out.append((task["remind_for"], task["days_left"]))
    return out


async def _at(planner, clock, *when: int) -> list[tuple[str, int]]:
    """What goes out at this time, after the same upkeep the minute tick does."""
    clock.set_local(*when)
    await planner.process_rollover()
    for task in await planner.db.snoozed_until_before(to_utc_iso(clock.now)):
        await planner.unsnooze(task["uid"], reason="time")
    return await _sent(planner)


def test_days_before_is_validated() -> None:
    assert [reminders.clean_days_before(v) for v in (None, "", 0, "0", 1, "14", 365)] == [None, None, None, None, 1, 14, 365]
    for bad in (-1, 366, "soon", [1]):
        with pytest.raises(ValueError, match="1 to 365"):
            reminders.clean_days_before(bad)


def test_the_message_says_how_long_is_left() -> None:
    task = {"summary": "Renew registration", "due_date": "2026-11-10", "due_datetime": datetime(2026, 11, 10, 14, 0, tzinfo=TZ).isoformat()}
    assert reminders.reminder_text(task, "Home", TZ, 14)[1] == "Due in 14 days (Nov 10) · Home"
    assert reminders.reminder_text(task, "Home", TZ, 1)[1] == "Due tomorrow · Home"
    assert reminders.reminder_text(task, "Home", TZ)[1] == "Due at 14:00 · Home"


async def test_both_reminders_go_out_once(planner, clock) -> None:
    task = await _task(planner, "2026-11-10", 7)  # today is 2026-10-27, 09:00
    assert task["remind_days_before"] == 7
    assert await _at(planner, clock, 2026, 11, 2, 9, 30) == []
    assert await _at(planner, clock, 2026, 11, 3, 9, 29) == []
    assert await _at(planner, clock, 2026, 11, 3, 9, 30) == [("2026-11-10", 7)]
    for when in ((3, 9, 31), (4, 9, 30), (9, 9, 30), (10, 9, 29)):
        assert await _at(planner, clock, 2026, 11, *when) == []
    assert await _at(planner, clock, 2026, 11, 10, 9, 30) == [("2026-11-10", 0)]
    assert await _at(planner, clock, 2026, 11, 10, 9, 31) == []
    board = await planner.get_board(actor=ALEX)
    row = next(t for t in board["tasks"] if t["uid"] == task["uid"])
    assert row["remind_days_before"] == 7 and "early_reminded_for" not in row


async def test_a_missed_early_reminder_goes_out_the_next_day(planner, clock) -> None:
    await _task(planner, "2026-11-10", 7)
    # Home Assistant was off all day on the 3rd, and it doesn't ping anyone at 4 in the morning when it comes back.
    assert await _at(planner, clock, 2026, 11, 4, 4, 0) == []
    assert await _at(planner, clock, 2026, 11, 4, 9, 30) == [("2026-11-10", 6)]
    assert await _at(planner, clock, 2026, 11, 5, 9, 30) == []


async def test_an_early_reminder_never_goes_out_on_or_after_the_due_date(planner, clock) -> None:
    await _task(planner, "2026-11-10", 7)
    assert await _at(planner, clock, 2026, 11, 10, 9, 30) == [("2026-11-10", 0)], "only the one for the day itself"
    assert await _at(planner, clock, 2026, 11, 11, 9, 30) == []


async def test_a_yearly_task_comes_back_in_time_to_do_it_early(planner, clock) -> None:
    task = await _task(planner, "2026-10-27", 14, recurrence_mode="calendar", recurrence_rule="FREQ=YEARLY")
    await planner.set_completed(task["uid"], True, ALEX)
    assert (await planner.db.get_task(task["uid"]))["due_date"] == "2027-10-27"
    assert await _at(planner, clock, 2027, 10, 12, 9, 30) == []
    assert (await planner.db.get_task(task["uid"]))["status"] == "completed"
    assert await _at(planner, clock, 2027, 10, 13, 9, 0) == []
    assert (await planner.db.get_task(task["uid"]))["status"] == "needs_action", "open again, so it can be ticked off"
    assert await _at(planner, clock, 2027, 10, 13, 9, 30) == [("2027-10-27", 14)]
    done = await planner.set_completed(task["uid"], True, ALEX)
    assert done["next_due"] == "2028-10-27" and done["task"]["streak"] == 2
    assert await _at(planner, clock, 2027, 10, 14, 9, 30) == await _at(planner, clock, 2027, 10, 27, 9, 30) == []
    assert (await planner.db.get_task(task["uid"]))["status"] == "completed", "not opened again for the one already done"


@pytest.mark.parametrize(("rule", "days", "next_due"), [("FREQ=DAILY", 1, "2026-10-28"), ("FREQ=WEEKLY;BYDAY=TU", 7, "2026-11-03"), ("FREQ=DAILY", 5, "2026-10-28")])
async def test_finishing_a_task_does_not_bring_it_straight_back(planner, clock, rule: str, days: int, next_due: str) -> None:
    task = await _task(planner, "2026-10-27", days, recurrence_mode="calendar", recurrence_rule=rule)
    await planner.set_completed(task["uid"], True, ALEX)
    assert await _at(planner, clock, 2026, 10, 27, 9, 30) == []
    row = await planner.db.get_task(task["uid"])
    assert (row["status"], row["due_date"]) == ("completed", next_due)
    due = date.fromisoformat(next_due)
    assert await _at(planner, clock, due.year, due.month, due.day, 9, 30) == [(next_due, 0)], "the due date's own reminder still comes"


async def test_undoing_a_completion_does_not_repeat_it(planner, clock) -> None:
    task = await _task(planner, "2026-11-10", 7, recurrence_mode="calendar", recurrence_rule="FREQ=WEEKLY;BYDAY=TU")
    assert await _at(planner, clock, 2026, 11, 3, 9, 30) == [("2026-11-10", 7)]
    await planner.set_completed(task["uid"], True, ALEX)
    await planner.set_completed(task["uid"], False, ALEX)
    assert (await planner.db.get_task(task["uid"]))["due_date"] == "2026-11-10"
    assert await _at(planner, clock, 2026, 11, 3, 9, 31) == []
    skipped = await planner.skip_occurrence(task["uid"])
    assert skipped["next_due"] == "2026-11-17"
    await planner.undo(planner.stash_undo("skip", skipped["undo"], ALEX), ALEX)
    assert await _at(planner, clock, 2026, 11, 3, 9, 32) == []
    assert await _at(planner, clock, 2026, 11, 10, 9, 30) == [("2026-11-10", 0)]


async def test_snoozing_the_early_one_keeps_the_due_date_one(planner, clock) -> None:
    task = await _task(planner, "2026-11-10", 7)
    assert await _at(planner, clock, 2026, 11, 3, 9, 30) == [("2026-11-10", 7)]
    await planner.snooze_reminder(task["uid"], clock.now + timedelta(hours=1), ALEX)
    assert await _at(planner, clock, 2026, 11, 3, 10, 29) == []
    assert await _at(planner, clock, 2026, 11, 3, 10, 30) == [("2026-11-10", 7)]
    assert await _at(planner, clock, 2026, 11, 3, 10, 31) == await _at(planner, clock, 2026, 11, 4, 9, 30) == []
    # Tapped late at night, long after it arrived: still an hour.
    await planner.snooze_reminder(task["uid"], clock.now + timedelta(hours=14), ALEX)
    assert await _at(planner, clock, 2026, 11, 4, 23, 30) == [("2026-11-10", 6)]
    assert await _at(planner, clock, 2026, 11, 10, 9, 30) == [("2026-11-10", 0)]
    await planner.snooze_reminder(task["uid"], clock.now + timedelta(hours=1), ALEX)
    assert await _at(planner, clock, 2026, 11, 10, 10, 30) == [("2026-11-10", 0)]


async def test_an_old_notification_does_not_silence_a_moved_task(planner, clock) -> None:
    """Snooze on a reminder still on the phone, after the task was moved to a later date."""
    task = await _task(planner, "2026-10-27", None)
    assert await _at(planner, clock, 2026, 10, 27, 9, 30) == [("2026-10-27", 0)]
    await planner.save_task({"uid": task["uid"], "due_date": "2026-10-30"}, ALEX)
    await planner.snooze_reminder(task["uid"], clock.now + timedelta(hours=1), ALEX)
    assert await _at(planner, clock, 2026, 10, 27, 10, 30) == []
    assert await _at(planner, clock, 2026, 10, 30, 9, 30) == [("2026-10-30", 0)]


async def test_changes_start_it_afresh_unless_its_time_has_gone(planner, clock) -> None:
    late = await _task(planner, "2026-10-30", 7)
    assert await _at(planner, clock, 2026, 10, 28, 9, 30) == [], "a week before was last Friday"
    await planner.save_task({"uid": late["uid"], "due_date": "2026-11-20"}, ALEX)
    assert await _at(planner, clock, 2026, 11, 13, 9, 30) == [("2026-11-20", 7)]
    await planner.save_task({"uid": late["uid"], "summary": "Renew the registration"}, ALEX)
    assert await _at(planner, clock, 2026, 11, 13, 9, 31) == []
    await planner.save_task({"uid": late["uid"], "remind_days_before": 2}, ALEX)
    assert await _at(planner, clock, 2026, 11, 18, 9, 30) == [("2026-11-20", 2)]
    await planner.save_task({"uid": late["uid"], "due_date": "2026-11-27", "remind_days_before": None}, ALEX)
    assert await _at(planner, clock, 2026, 11, 25, 9, 30) == []
    with pytest.raises(PlannerError, match="1 to 365"):
        await planner.save_task({"uid": late["uid"], "remind_days_before": 400}, ALEX)


async def test_an_existing_database_gains_the_columns(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "taskdragon.db")
    with monkeypatch.context() as patch:
        patch.setattr(database, "MIGRATIONS", database.MIGRATIONS[:8])
        old = database.TaskDragonDB(path)
        await old.async_open()
        assert await old.schema_version() == 8
        await old.conn.execute("INSERT INTO plans (id, name, archetype, created_at, updated_at) VALUES ('p', 'Chores', 'daily_chores', '2026', '2026')")
        await old.conn.execute(
            "INSERT INTO tasks (uid, plan_id, summary, due_date, remind_target, reminded_for, created_at, updated_at) VALUES ('t', 'p', 'Bins', '2026-10-27', 'assigned', '2026-10-27', '2026', '2026')"
        )
        await old.async_close()
    db = database.TaskDragonDB(path)
    await db.async_open()
    try:
        assert await db.schema_version() == 11
        task = await db.get_task("t")
        assert (task["reminded_for"], task["remind_days_before"], task["early_reminded_for"]) == ("2026-10-27", None, None)
    finally:
        await db.async_close()


async def test_warranties_are_on_the_calendar(planner, maint) -> None:  # noqa: F811
    plan = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": plan["id"], "name": "Furnace", "warranty_expiry_date": "2026-11-15"}, ALEX)
    await maint.save_object({"plan_id": plan["id"], "name": "Mower"}, ALEX)
    old = await maint.save_object({"plan_id": plan["id"], "name": "Old fridge", "warranty_expiry_date": "2026-11-16"}, ALEX)
    await planner.db.update_row(database.MOBJECTS, old["id"], {"archived": 1})
    rows = await maint.warranties(plan["id"])
    assert rows == [{"id": furnace["id"], "name": "Furnace", "expires": "2026-11-15"}]
    start = datetime(2026, 11, 1, tzinfo=TZ)
    [event] = maintenance_events([], tz=TZ, start=start, end=start + timedelta(days=30), warranties=rows)
    assert (event.uid, event.summary, event.start, event.end) == (f"warranty-{furnace['id']}", "Furnace: warranty expires", date(2026, 11, 15), date(2026, 11, 16))
    assert maintenance_events([], tz=TZ, start=start, end=start + timedelta(days=7), warranties=rows) == []
