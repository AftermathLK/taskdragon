"""Phone reminders for tasks (no Home Assistant imports, so it can be unit tested).

A task with ``remind_target`` set is announced once per occurrence, on its due
date: at ``remind_time`` if one is set, otherwise at the task's due time, or
otherwise at a time that suits its time-of-day bucket (morning 08:00,
afternoon 13:00, evening 18:00, anytime 09:00). ``reminded_for`` records the
date that was announced, so a repeating task is announced again once it rolls
over to its next date. A calendar-repeating task nobody ticked off keeps its old
due date, so it is announced again each day its schedule comes round
(:func:`occurrence_date`) instead of going quiet until someone finishes it.

``remind_days_before`` adds a reminder that many days ahead, at the same time of day,
once per due date (``early_reminded_for``). The one on the due date still follows.

Home Assistant only logs a push it couldn't deliver, so phones that can confirm
a notification are asked to, and one that doesn't is sent it again
(:data:`RETRY_AFTER`).

Targets are ``assigned`` (the phones of whoever the task is assigned to, or of
the whole household when nobody is) or a single ``notify.*`` service. The
notification carries two buttons, Done and Snooze; the Home Assistant
companion app reports a tap as a ``mobile_app_notification_action`` event
whose action is one of :data:`ACTION_DONE` / :data:`ACTION_SNOOZE` followed by
the task uid.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from . import recurrence
from .const import ANDROID_ALERT, BUCKET_ANYTIME, RECURRENCE_CALENDAR
from .timeutil import parse_date, parse_datetime

REMIND_ASSIGNED = "assigned"
REMIND_TARGET_RE = re.compile(r"^notify\.[a-z0-9_]{1,120}$")
_CLOCK_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*$")
_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A reminder Home Assistant couldn't send on time (it was off, the task was snoozed
# past it in the app) is dropped once it's this late rather than arriving hours afterwards.
STALE_AFTER = timedelta(hours=6)
BUCKET_TIMES = {"morning": time(8), "afternoon": time(13), "evening": time(18), BUCKET_ANYTIME: time(9)}
ACTION_DONE = "TASKDRAGON_DONE_"
ACTION_SNOOZE = "TASKDRAGON_SNOOZE_"
ACTION_MAINT_DONE = "TASKDRAGON_MAINT_DONE_"
SNOOZE_MINUTES = 60
# A reminder the phone hasn't confirmed is sent again this long after it first went out.
RETRY_AFTER = (timedelta(minutes=2), timedelta(minutes=10))
GIVE_UP_AFTER = timedelta(minutes=15)
# In a task's ``extra``: the reminder that Snooze was tapped on, as ``{"for": occurrence date, "until": wake time}``,
# with ``"early": True`` if it was the one ahead of the due date.
SNOOZED_REMINDER = "snoozed_reminder"
TAG_PREFIX = "taskdragon-task-"
MAX_DAYS_BEFORE = 365

WAIT = "wait"  # not yet time
SEND = "send"  # time to send
STALE = "stale"  # too late to be useful; mark it handled without sending
NONE = "none"  # nothing to send (no target, no due date)


def clean_target(value: Any) -> str | None:
    """``assigned``, a ``notify.*`` service, or ``None``; anything else raises ``ValueError``."""
    text = str(value or "").strip()
    if not text:
        return None
    if text == REMIND_ASSIGNED or REMIND_TARGET_RE.match(text):
        return text
    raise ValueError("Reminders go to a phone, like notify.mobile_app_pixel")


def clean_time(value: Any) -> str | None:
    """``HH:MM`` (24-hour) or ``None``; anything else raises ``ValueError``."""
    text = str(value or "").strip()
    if not text:
        return None
    match = _CLOCK_RE.match(text)
    if match is None or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ValueError("Times look like 14:30")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def clean_days_before(value: Any) -> int | None:
    """How many days ahead to remind as well, or ``None`` for only on the due date."""
    if value in (None, "", 0, "0"):
        return None
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = 0
    if not 1 <= days <= MAX_DAYS_BEFORE:
        raise ValueError(f"Reminders can go out 1 to {MAX_DAYS_BEFORE} days before")
    return days


def reminder_clock(task: Mapping[str, Any], tz: tzinfo) -> time:
    """The time of day the reminder goes out on the due date."""
    if task.get("remind_time"):
        try:
            hour, minute = (int(part) for part in str(clean_time(task["remind_time"])).split(":"))
            return time(hour, minute)
        except (ValueError, TypeError):
            pass
    due = parse_date(task.get("due_date"))
    moment = parse_datetime(task.get("due_datetime"), tz)
    if moment is not None and due is not None:
        local = moment.astimezone(tz)
        if local.date() == due:
            return local.time().replace(second=0, microsecond=0)
    return BUCKET_TIMES.get(task.get("time_of_day_bucket") or BUCKET_ANYTIME, BUCKET_TIMES[BUCKET_ANYTIME])


def occurrence_date(task: Mapping[str, Any], today: date) -> date | None:
    """The date of the occurrence to remind about, or ``None`` without a due date.

    That's the due date, except for a calendar-repeating task left unfinished past it:
    then it's the last day its schedule came round.
    """
    due = parse_date(task.get("due_date"))
    if due is None or due >= today or task.get("recurrence_mode") != RECURRENCE_CALENDAR or not task.get("recurrence_rule"):
        return due
    anchor = parse_date((task.get("extra") or {}).get("recurrence_anchor")) or due
    try:
        return recurrence.latest_calendar_occurrence(task["recurrence_rule"], anchor, due, today) or due
    except ValueError:
        return due


def reminder_moment(task: Mapping[str, Any], tz: tzinfo, today: date | None = None) -> datetime | None:
    """When the reminder for the task's occurrence on its due date (or as of ``today``) is due, or ``None`` without one."""
    occurrence = occurrence_date(task, today) if today else parse_date(task.get("due_date"))
    if occurrence is None:
        return None
    return datetime.combine(occurrence, reminder_clock(task, tz), tzinfo=tz)


def snoozed_reminder(task: Mapping[str, Any], tz: tzinfo) -> tuple[date, datetime] | None:
    """The occurrence whose reminder was snoozed on the phone and when it comes back, or ``None``.

    It no longer counts once that reminder went out again, or the task was finished and moved on to a later date.
    """
    saved = (task.get("extra") or {}).get(SNOOZED_REMINDER)
    due = parse_date(task.get("due_date"))
    if not isinstance(saved, Mapping) or saved.get("early") or due is None or task.get("reminded_for"):
        return None
    occurrence, wake = parse_date(saved.get("for")), parse_datetime(saved.get("until"), tz)
    if occurrence is None or wake is None or occurrence < due:
        return None
    return occurrence, wake


def next_reminder(task: Mapping[str, Any], tz: tzinfo, today: date) -> tuple[date, datetime] | None:
    """The occurrence to remind about next and when, or ``None`` without a due date.

    A snoozed reminder is due when it wakes, however long after its original time that is.
    """
    snoozed = snoozed_reminder(task, tz)
    if snoozed is not None:
        return snoozed
    moment = reminder_moment(task, tz, today)
    return (moment.date(), moment) if moment is not None else None


def reminder_state(task: Mapping[str, Any], now: datetime, tz: tzinfo) -> str:
    """What to do about a task's reminder right now: :data:`WAIT`, :data:`SEND`, :data:`STALE` or :data:`NONE`."""
    upcoming = next_reminder(task, tz, now.astimezone(tz).date())
    if not task.get("remind_target") or upcoming is None or task.get("reminded_for") == upcoming[0].isoformat():
        return NONE
    moment = upcoming[1]
    if now < moment:
        return WAIT
    return STALE if now - moment > STALE_AFTER else SEND


def early_day(task: Mapping[str, Any]) -> date | None:
    """The day the reminder ahead of the task's due date goes out, or ``None`` without one."""
    due, days = parse_date(task.get("due_date")), task.get("remind_days_before")
    return due - timedelta(days=int(days)) if due is not None and days else None


def early_reminder(task: Mapping[str, Any], now: datetime, tz: tzinfo) -> date | None:
    """The due date to announce ahead of time right now, or ``None``.

    One that couldn't go out on its day (Home Assistant was off, the task was snoozed) goes out at the same
    time on a later day, as long as that is still before the due date. A snoozed one is due when it wakes.
    """
    today = now.astimezone(tz).date()
    first, due = early_day(task), parse_date(task.get("due_date"))
    if first is None or not task.get("remind_target") or not first <= today < due or task.get("early_reminded_for") == due.isoformat():
        return None
    times = [datetime.combine(today, reminder_clock(task, tz), tzinfo=tz)]
    saved = (task.get("extra") or {}).get(SNOOZED_REMINDER)
    if isinstance(saved, Mapping) and saved.get("early") and saved.get("for") == due.isoformat():
        wake = parse_datetime(saved.get("until"), tz)
        if wake is not None:
            if now < wake:
                return None
            times.append(wake)
    return due if any(moment <= now <= moment + STALE_AFTER for moment in times) else None


def early_already_past(task: Mapping[str, Any], now: datetime, tz: tzinfo, *, whole_day: bool = False) -> str | None:
    """The due date to mark as announced, because the time to announce it ahead has gone by; otherwise ``None``.

    With ``whole_day`` that day counts as gone by from its start: whoever just finished a weekly task
    shouldn't get next week's early reminder an hour later.
    """
    first = early_day(task)
    if first is None:
        return None
    local = now.astimezone(tz)
    past = first <= local.date() if whole_day else datetime.combine(first, reminder_clock(task, tz), tzinfo=tz) <= now
    return str(task["due_date"]) if past else None


def already_past(task: Mapping[str, Any], now: datetime, tz: tzinfo) -> bool:
    """Whether the current occurrence's reminder time has gone by (a new or changed reminder skips it)."""
    moment = reminder_moment(task, tz, now.astimezone(tz).date())
    return moment is not None and moment <= now


def reminder_text(task: Mapping[str, Any], plan_name: str | None, tz: tzinfo, days_left: int = 0) -> tuple[str, str]:
    """The notification's title and message. ``days_left`` is for one that goes out ahead of the due date."""
    title = str(task.get("summary") or "Task")[:120]
    when = "Due today"
    moment = parse_datetime(task.get("due_datetime"), tz)
    due = parse_date(task.get("due_date"))
    if moment is not None and due is not None and moment.astimezone(tz).date() == due:
        when = f"Due at {moment.astimezone(tz).strftime('%H:%M')}"
    if days_left > 0 and due is not None:
        when = "Due tomorrow" if days_left == 1 else f"Due in {days_left} days ({due.strftime('%b')} {due.day})"
    parts = [when]
    if task.get("recurrence_label"):
        parts.append(str(task["recurrence_label"]))
    if plan_name:
        parts.append(str(plan_name))
    return title, " · ".join(parts)


def notification_data(uid: str, link: str) -> dict[str, Any]:
    """Companion-app extras: tap to open TaskDragon, replace an older reminder for the same task, two buttons."""
    return {
        **ANDROID_ALERT,
        "tag": f"{TAG_PREFIX}{uid}",
        "group": "taskdragon",
        "url": link,
        "clickAction": link,
        "actions": [
            {"action": f"{ACTION_DONE}{uid}", "title": "Done"},
            {"action": f"{ACTION_SNOOZE}{uid}", "title": f"Snooze {SNOOZE_MINUTES} min"},
        ],
    }


def maintenance_actions(task_id: str) -> list[dict[str, str]]:
    """The button on a maintenance notification."""
    return [{"action": f"{ACTION_MAINT_DONE}{task_id}", "title": "Done"}]


def parse_maintenance_done(action: Any) -> str | None:
    """The maintenance task whose Done button was tapped, or ``None`` for any other button."""
    text = str(action or "")
    task_id = text[len(ACTION_MAINT_DONE):] if text.startswith(ACTION_MAINT_DONE) else ""
    return task_id if _UID_RE.match(task_id) else None


def confirmed_uid(event_data: Mapping[str, Any]) -> str | None:
    """The task whose reminder a phone says it received, or ``None`` for someone else's notification."""
    tag = str(event_data.get("tag") or "")
    uid = tag[len(TAG_PREFIX):] if tag.startswith(TAG_PREFIX) else ""
    return uid if _UID_RE.match(uid) else None


def parse_action(action: Any) -> tuple[str, str] | None:
    """``("done" | "snooze", uid)`` for one of our notification buttons, else ``None``."""
    text = str(action or "")
    for prefix, kind in ((ACTION_DONE, "done"), (ACTION_SNOOZE, "snooze")):
        if text.startswith(prefix):
            uid = text[len(prefix):]
            return (kind, uid) if _UID_RE.match(uid) else None
    return None
