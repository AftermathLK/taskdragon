"""Events behind the native calendar entities (pure logic)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from taskdragon.calendar_feed import has_calendar, maintenance_events, next_event, task_events
from taskdragon.recurrence import calendar_occurrences

TZ = ZoneInfo("America/Chicago")
TODAY = date(2026, 10, 27)  # a Tuesday
START = datetime(2026, 10, 1, tzinfo=TZ)
END = datetime(2026, 11, 30, tzinfo=TZ)


def _task(uid: str = "t1", **fields) -> dict:
    return {
        "uid": uid,
        "summary": "Water plants",
        "status": "needs_action",
        "due_date": None,
        "due_datetime": None,
        "recurrence_mode": "none",
        "recurrence_rule": None,
        "recurrence_interval_days": None,
        "estimated_minutes": None,
        "description": None,
        "quantity": None,
        "trip_id": None,
        "parent_uid": None,
        "extra": {},
        **fields,
    }


def _events(tasks, **kwargs):
    return task_events(tasks, tz=TZ, today=TODAY, start=kwargs.pop("start", START), end=kwargs.pop("end", END), **kwargs)


def test_all_day_and_timed_tasks() -> None:
    timed, all_day = _events(  # sorted by start
        [
            _task("a", due_date="2026-10-28", description="Front porch"),
            _task("b", summary="Dentist", due_date="2026-10-27", due_datetime="2026-10-27T15:00:00.000000+00:00", estimated_minutes=45),
        ]
    )
    assert (timed.uid, timed.start, timed.end) == ("b", datetime(2026, 10, 27, 10, 0, tzinfo=TZ), datetime(2026, 10, 27, 10, 45, tzinfo=TZ))
    assert (all_day.uid, all_day.start, all_day.end) == ("a", date(2026, 10, 28), date(2026, 10, 29))
    assert all_day.description == "Front porch" and all_day.recurrence_id is None
    # Without an estimate a timed task lasts 30 minutes.
    [plain] = _events([_task(due_date="2026-10-27", due_datetime="2026-10-27T15:00:00.000000+00:00")])
    assert plain.end - plain.start == timedelta(minutes=30)


def test_calendar_recurrence_projects_coming_repeats_across_dst() -> None:
    weekly = _task(
        due_date="2026-10-27",
        due_datetime="2026-10-27T15:00:00.000000+00:00",  # 10:00 CDT
        recurrence_mode="calendar",
        recurrence_rule="FREQ=WEEKLY;BYDAY=TU",
        extra={"recurrence_anchor": "2026-10-06"},
    )
    events = _events([weekly], end=datetime(2026, 11, 20, tzinfo=TZ))
    assert [e.start.date() for e in events] == [date(2026, 10, 27), date(2026, 11, 3), date(2026, 11, 10), date(2026, 11, 17)]
    assert all(e.start.hour == 10 for e in events)  # still 10:00 local after the clocks change on Nov 1
    assert [e.recurrence_id for e in events][:2] == ["2026-10-27", "2026-11-03"]
    assert "Repeats: Weekly on Tue" in events[0].description


def test_overdue_recurring_task_skips_the_occurrences_completion_would_skip() -> None:
    overdue = _task(due_date="2026-10-20", recurrence_mode="calendar", recurrence_rule="FREQ=WEEKLY;BYDAY=TU")
    days = [e.start for e in _events([overdue], end=datetime(2026, 11, 11, tzinfo=TZ))]
    # Completing it today would schedule the next one after today, so today's Tuesday never happens.
    assert days == [date(2026, 10, 20), date(2026, 11, 3), date(2026, 11, 10)]


def test_completed_snoozed_subtasks_and_rolling() -> None:
    events = _events(
        [
            _task("done", due_date="2026-10-26", status="completed"),
            _task("next", due_date="2026-11-03", status="completed", recurrence_mode="calendar", recurrence_rule="FREQ=WEEKLY;BYDAY=TU"),
            _task("snoozed", due_date="2026-10-28", status="snoozed"),
            _task("child", due_date="2026-10-28", parent_uid="next"),
            _task("rolling", due_date="2026-10-30", recurrence_mode="rolling", recurrence_interval_days=7),
            _task("undated"),
        ],
        end=datetime(2026, 11, 12, tzinfo=TZ),
    )
    assert [(e.uid, e.start) for e in events] == [
        ("rolling", date(2026, 10, 30)),  # rolling repeats depend on when it really gets done
        ("next", date(2026, 11, 3)),  # a completed recurring task shows its next occurrence
        ("next", date(2026, 11, 10)),
    ]


def test_window_filtering_and_bad_rules() -> None:
    tasks = [_task("old", due_date="2026-09-01"), _task("later", due_date="2027-03-01"), _task("bad", due_date="2026-10-28", recurrence_mode="calendar", recurrence_rule="FREQ=HOURLY")]
    assert [e.uid for e in _events(tasks)] == ["bad"]  # a rule the planner rejects shows just the due date


def test_packing_trips_and_archived_trip_items() -> None:
    trips = [
        {"id": "beach", "name": "Beach", "start_date": "2026-11-06", "end_date": "2026-11-09", "status": "upcoming"},
        {"id": "old", "name": "Old trip", "start_date": "2026-10-02", "end_date": None, "status": "archived"},
    ]
    events = _events(
        [_task("sun", summary="Sunscreen", quantity="2", due_date="2026-11-05", trip_id="beach"), _task("gone", due_date="2026-10-02", trip_id="old")],
        trips=trips,
    )
    assert [(e.uid, e.summary, e.start, e.end) for e in events] == [
        ("sun", "[Beach] Sunscreen (2)", date(2026, 11, 5), date(2026, 11, 6)),
        ("trip-beach", "Beach", date(2026, 11, 6), date(2026, 11, 10)),
    ]


def test_maintenance_events() -> None:
    items = [
        {"id": "m1", "summary": "Furnace: Replace Filter", "status": "due_soon", "countdown": "5 days", "due": "2026-11-01"},
        {"id": "m2", "summary": "Softener: Refill Salt", "status": "triggered", "countdown": "120 gal", "due": None},
    ]
    [event] = maintenance_events(items, tz=TZ, start=START, end=END)
    assert (event.uid, event.start, event.end, event.description) == ("m1", date(2026, 11, 1), date(2026, 11, 2), "Due Soon · 5 days")


def test_next_event_prefers_the_one_in_progress() -> None:
    events = _events([_task("tomorrow", due_date="2026-10-28"), _task("today", due_date="2026-10-27"), _task("past", due_date="2026-10-20")])
    now = datetime(2026, 10, 27, 9, 0, tzinfo=TZ)
    assert next_event(events, now, TZ).uid == "today"
    assert next_event(events, datetime(2026, 10, 28, 0, 0, tzinfo=TZ), TZ).uid == "tomorrow"
    assert next_event([], now, TZ) is None


def test_which_plans_get_a_calendar() -> None:
    assert has_calendar({"archetype": "daily_chores", "is_private": False})
    assert has_calendar({"archetype": "home_maintenance", "is_private": False})
    assert not has_calendar({"archetype": "daily_chores", "is_private": True})
    assert not has_calendar({"archetype": "wishlist_hoard", "is_private": False})
    assert not has_calendar({"archetype": "pantry_spices", "is_private": False})


def test_calendar_occurrences_limits() -> None:
    assert calendar_occurrences("FREQ=DAILY;COUNT=3", date(2026, 10, 1), date(2026, 9, 1), date(2026, 12, 1)) == [
        date(2026, 10, 1),
        date(2026, 10, 2),
        date(2026, 10, 3),
    ]
    assert len(calendar_occurrences("FREQ=DAILY", date(2026, 1, 1), date(2026, 1, 1), date(2027, 1, 1), limit=10)) == 10
