"""Events for the native ``calendar.*`` entities (pure logic, no Home Assistant imports).

Each plan that gets a native entity, except pantries (which have no dates), gets
a read-only calendar:

* Tasks with a due date. A due time becomes a timed event lasting the task's
  estimate (30 minutes without one); a due date alone is an all-day event.
  Snoozed tasks and items of archived trips are hidden, as on the to-do list.
  Completed tasks drop off, except a completed recurring task, whose due date
  already moved on to its next occurrence.
* Calendar-recurring tasks (an RRULE) also show their coming repeats, worked out
  the way completing the task would: the first repeat is the first occurrence
  after both the current due date and today. Rolling tasks ("N days after it was
  done") only show the current due date, because the next one depends on when
  it really gets done.
* Maintenance plans show each task's next due date, and the day each object's
  warranty expires, as all-day events.
* Packing plans also show their trips, from start to end date.
* Renewal lists show each renewal's date and its coming ones, and the last day to cancel for the
  current one unless somebody already decided to keep it. Prices are left out.

Cook and prep tasks made from Mealie meal plans live on the chores plan, so
planned meals appear on that plan's calendar.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from . import recurrence, renewals
from .const import (
    ARCHETYPE_DAILY,
    ARCHETYPE_HOARD,
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_PANTRY,
    ARCHETYPE_PROJECTS,
    ARCHETYPE_QUICK,
    ARCHETYPE_RENEWALS,
    RECURRENCE_CALENDAR,
    RECURRENCE_NONE,
    STATUS_COMPLETED,
    STATUS_SNOOZED,
    TRIP_ARCHIVED,
)
from .timeutil import parse_date, parse_datetime

DEFAULT_MINUTES = 30
HORIZON_DAYS = 400  # repeats are never projected further ahead than this
MAX_REPEATS = 500  # per task and request
NEXT_EVENT_WINDOWS = (35, HORIZON_DAYS)  # days searched for a calendar's next event

# Calendars of these plans are enabled when first created; shopping and packing calendars start disabled.
ENABLED_BY_DEFAULT = (ARCHETYPE_QUICK, ARCHETYPE_DAILY, ARCHETYPE_PROJECTS, ARCHETYPE_MAINTENANCE, ARCHETYPE_RENEWALS)


@dataclass(frozen=True)
class FeedEvent:
    """One calendar event: ``start``/``end`` are dates (all day, end exclusive) or aware datetimes."""

    uid: str
    summary: str
    start: date | datetime
    end: date | datetime
    description: str | None = None
    recurrence_id: str | None = None

    def start_at(self, tz: tzinfo) -> datetime:
        return self.start if isinstance(self.start, datetime) else datetime.combine(self.start, time(), tz)

    def end_at(self, tz: tzinfo) -> datetime:
        return self.end if isinstance(self.end, datetime) else datetime.combine(self.end, time(), tz)


def has_calendar(plan: Mapping[str, Any]) -> bool:
    """Calendar state and events are readable by every Home Assistant user, like to-do entities:
    private plans and wishlists never get one. Pantries have no dates."""
    return not plan.get("is_private") and plan.get("archetype") not in (ARCHETYPE_HOARD, ARCHETYPE_PANTRY)


def _summary(task: Mapping[str, Any], trip_names: Mapping[str, str]) -> str:
    summary = str(task["summary"])
    if task.get("quantity"):
        summary = f"{summary} ({task['quantity']})"
    trip = trip_names.get(task.get("trip_id") or "")
    return f"[{trip}] {summary}" if trip else summary


def _description(task: Mapping[str, Any]) -> str | None:
    parts = [str(task.get("description") or "").strip()]
    label = recurrence.describe(task["recurrence_mode"], task.get("recurrence_rule"), task.get("recurrence_interval_days"))
    if label:
        parts.append(f"Repeats: {label}")
    text = "\n\n".join(part for part in parts if part)
    return text or None


def _repeats(task: Mapping[str, Any], due: date, today: date, until: date) -> list[date]:
    """Coming repeats of a calendar-recurring task, after its current due date."""
    if task["recurrence_mode"] != RECURRENCE_CALENDAR or not task.get("recurrence_rule"):
        return []
    last = min(until, today + timedelta(days=HORIZON_DAYS))
    after = max(due, today)
    if last <= after:
        return []
    anchor = parse_date((task.get("extra") or {}).get("recurrence_anchor")) or due
    try:
        return recurrence.calendar_occurrences(task["recurrence_rule"], anchor, after, last, MAX_REPEATS)
    except ValueError:
        return []


def task_events(
    tasks: Iterable[Mapping[str, Any]],
    *,
    tz: tzinfo,
    today: date,
    start: datetime,
    end: datetime,
    trips: Sequence[Mapping[str, Any]] = (),
) -> list[FeedEvent]:
    """Events of a task plan's tasks (and a packing plan's trips) overlapping ``start``–``end``."""
    archived = {trip["id"] for trip in trips if trip["status"] == TRIP_ARCHIVED}
    trip_names = {trip["id"]: trip["name"] for trip in trips}
    until = end.astimezone(tz).date()
    events: list[FeedEvent] = []
    for task in tasks:
        due = parse_date(task.get("due_date"))
        if due is None or task.get("parent_uid") or task["status"] == STATUS_SNOOZED or task.get("trip_id") in archived:
            continue
        recurring = task["recurrence_mode"] != RECURRENCE_NONE
        if task["status"] == STATUS_COMPLETED and not (recurring and due > today):
            continue
        summary = _summary(task, trip_names)
        description = _description(task)
        moment = parse_datetime(task.get("due_datetime"))
        local = moment.astimezone(tz) if moment else None
        length = timedelta(minutes=int(task.get("estimated_minutes") or DEFAULT_MINUTES))
        for day in [due, *_repeats(task, due, today, until)]:
            if local is not None:
                begins = datetime.combine(day, local.time(), tz)
                event = FeedEvent(task["uid"], summary, begins, begins + length, description, day.isoformat() if recurring else None)
            else:
                event = FeedEvent(task["uid"], summary, day, day + timedelta(days=1), description, day.isoformat() if recurring else None)
            if _overlaps(event, start, end, tz):
                events.append(event)
    for trip in trips:
        first = parse_date(trip.get("start_date"))
        if first is None or trip["id"] in archived:
            continue
        last = parse_date(trip.get("end_date")) or first
        event = FeedEvent(f"trip-{trip['id']}", str(trip["name"]), first, max(last, first) + timedelta(days=1), "Trip")
        if _overlaps(event, start, end, tz):
            events.append(event)
    return sort_events(events, tz)


def maintenance_events(
    items: Iterable[Mapping[str, Any]], *, tz: tzinfo, start: datetime, end: datetime, warranties: Iterable[Mapping[str, Any]] = ()
) -> list[FeedEvent]:
    """All-day events for maintenance tasks' next due dates and objects' warranties
    (rows from ``MaintenanceManager.todo_items`` and ``MaintenanceManager.warranties``)."""
    events = []
    for item in items:
        due = parse_date(item.get("due"))
        if due is None:
            continue
        status = str(item.get("status") or "").replace("_", " ").title()
        description = " · ".join(part for part in (status, item.get("countdown")) if part) or None
        event = FeedEvent(item["id"], str(item["summary"]), due, due + timedelta(days=1), description)
        if _overlaps(event, start, end, tz):
            events.append(event)
    for obj in warranties:
        expires = parse_date(obj.get("expires"))
        if expires is None:
            continue
        event = FeedEvent(f"warranty-{obj['id']}", f"{obj['name']}: warranty expires", expires, expires + timedelta(days=1), "Warranty")
        if _overlaps(event, start, end, tz):
            events.append(event)
    return sort_events(events, tz)


def renewal_events(rows: Iterable[Mapping[str, Any]], *, tz: tzinfo, today: date, start: datetime, end: datetime) -> list[FeedEvent]:
    """All-day events for active renewals (rows of the ``renewals`` table)."""
    until = min(end.astimezone(tz).date(), today + timedelta(days=HORIZON_DAYS))
    events = []
    for row in rows:
        due = parse_date(row.get("due_date"))
        if due is None:
            continue
        repeating = renewals.repeats(row)
        parts = [str(row.get("provider") or ""), "On autopay" if row.get("autopay") else ""]
        description = " · ".join(part for part in parts if part) or None
        for day in dict.fromkeys([due, *renewals.due_dates(row, due, until)][:MAX_REPEATS]):
            summary = f"{row['title']}: {renewals.verb(row)}"
            events.append(FeedEvent(f"renewal-{row['id']}", summary, day, day + timedelta(days=1), description, day.isoformat() if repeating else None))
        last = renewals.cancel_by(row)
        if last is not None and not renewals.kept(row):
            events.append(FeedEvent(f"renewal-cancel-{row['id']}", f"{row['title']}: last day to cancel", last, last + timedelta(days=1), description))
    return sort_events([event for event in events if _overlaps(event, start, end, tz)], tz)


def next_event(events: Iterable[FeedEvent], now: datetime, tz: tzinfo) -> FeedEvent | None:
    """The event in progress or the next one to start (what a calendar entity's state shows)."""
    upcoming = [event for event in events if event.end_at(tz) > now]
    return min(upcoming, key=lambda event: (event.start_at(tz), event.summary), default=None)


def sort_events(events: Iterable[FeedEvent], tz: tzinfo) -> list[FeedEvent]:
    return sorted(events, key=lambda event: (event.start_at(tz), event.summary.lower()))


def _overlaps(event: FeedEvent, start: datetime, end: datetime, tz: tzinfo) -> bool:
    return event.start_at(tz) < end and event.end_at(tz) > start
