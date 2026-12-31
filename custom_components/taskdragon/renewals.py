"""Renewals: subscriptions, policies, registrations, memberships and documents that run out
(no Home Assistant imports, so it can be unit tested). Storage and editing are in :mod:`.renewal_manager`.

A renewal has a ``due_date`` and, unless it's a one-off like a passport, repeats every so many weeks,
months or years. Dates count from ``anchor_date``, so one due on the 31st goes back to the 31st after February.

* **Paid by hand**: it stays due, then overdue, until somebody marks it renewed.
* **Autopay**: nothing to do on the day, so it moves to its next date by itself once the date has passed.
* **Notice to cancel**: ``cancel_notice_days`` before the due date is the last day to cancel. *Keep it*
  (``kept_for``) settles that for one due date; the next one asks again.

Reminders come in stages (:func:`stages`): ``remind_days`` ahead and on the day itself, for the last day to
cancel and for the due date. On autopay the charge is only announced ahead. ``alerted`` records the last
stage dealt with, so each goes out once per due date.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .const import ANDROID_ALERT, RENEWAL_ACTIVE, RENEWAL_CANCELLED, RENEWAL_EXPIRED, RENEWAL_WARRANTY
from .maintenance import UNIT_DAYS, nth_occurrence
from .timeutil import parse_date

REMIND_TIME = time(9)
REMIND_FOR = timedelta(hours=12)  # how late in the day a reminder can still go out; after that it waits for the next day
REMIND_OFF = "off"  # a list's or renewal's reminder target when nobody should be told
DEFAULT_REMIND_DAYS = 7
SOON_DAYS = 30  # what the "due in 30 days" sensor counts

OK = "ok"
DUE_SOON = "due_soon"  # within its own reminder days
DECIDE = "decide"  # the last day to cancel is coming up
OVERDUE = "overdue"
ATTENTION = (DECIDE, OVERDUE)

AHEAD, STAGE_DECIDE, DAY, LAST_DAY = "ahead", "decide", "day", "last_day"
_RANK = {AHEAD: 0, STAGE_DECIDE: 1, DAY: 2, LAST_DAY: 3}  # which one is sent when two fall on the same day

ACTION_PREFIX = "TASKDRAGON_RENEW_"
_ACTION_RE = re.compile(r"^TASKDRAGON_RENEW_(DONE|KEEP|STOP)_(\d{4})(\d{2})(\d{2})_([A-Za-z0-9-]{1,64})$")
ACTION_KINDS = {"DONE": "renew", "KEEP": "keep", "STOP": "cancel"}


# ---------------------------------------------------------------------------
# Dates and cost
# ---------------------------------------------------------------------------
def repeats(row: Mapping[str, Any]) -> bool:
    return bool(row.get("repeat_every") and row.get("repeat_unit"))


def due_dates(row: Mapping[str, Any], first: date, last: date) -> list[date]:
    """The renewal's dates from ``first`` through ``last``, counted from its anchor."""
    due = parse_date(row.get("due_date"))
    if due is None:
        return []
    if not repeats(row):
        return [due] if first <= due <= last else []
    anchor = parse_date(row.get("anchor_date")) or due
    every, unit = int(row["repeat_every"]), str(row["repeat_unit"])
    number = max(0, int((first - anchor).days / (every * UNIT_DAYS[unit])) - 1)
    out: list[date] = []
    while (day := nth_occurrence(anchor, every, unit, number)) <= last:
        if day >= first:
            out.append(day)
        number += 1
    return out


def next_due(row: Mapping[str, Any], today: date) -> date | None:
    """The date after the current one that isn't already past, or ``None`` for a one-off."""
    due = parse_date(row.get("due_date"))
    if due is None or not repeats(row):
        return None
    first = max(due + timedelta(days=1), today)
    span = timedelta(days=int(int(row["repeat_every"]) * UNIT_DAYS[str(row["repeat_unit"])]) + 32)
    return due_dates(row, first, first + span)[0]


def yearly_cost(row: Mapping[str, Any]) -> float | None:
    """What it comes to in a year, or ``None`` without a price or for a one-off."""
    if row.get("amount") is None or not repeats(row):
        return None
    every, unit = int(row["repeat_every"]), str(row["repeat_unit"])
    per_year = {"weeks": UNIT_DAYS["years"] / 7, "months": 12.0, "years": 1.0}[unit]
    return float(row["amount"]) * per_year / every


def totals(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The active renewals' cost per month and year, how much of it is on autopay, and how many have no price."""
    yearly = autopay = 0.0
    priced = unpriced = 0
    for row in rows:
        if row.get("status") != RENEWAL_ACTIVE or not repeats(row):
            continue
        cost = yearly_cost(row)
        if cost is None:
            unpriced += 1
            continue
        priced += 1
        yearly += cost
        autopay += cost if row.get("autopay") else 0.0
    return {
        "monthly": round(yearly / 12, 2),
        "yearly": round(yearly, 2),
        "autopay_yearly": round(autopay, 2),
        "priced": priced,
        "unpriced": unpriced,
    }


def cancel_by(row: Mapping[str, Any]) -> date | None:
    """The last day to cancel before the current due date, or ``None`` when no notice is needed."""
    due, notice = parse_date(row.get("due_date")), row.get("cancel_notice_days")
    return due - timedelta(days=int(notice)) if due is not None and notice else None


def kept(row: Mapping[str, Any]) -> bool:
    """Whether somebody already decided to keep it this time round."""
    return bool(row.get("kept_for")) and row.get("kept_for") == row.get("due_date")


def can_still_cancel(row: Mapping[str, Any], today: date) -> bool:
    """Whether the choice to keep or cancel it is still open for the current due date."""
    last = cancel_by(row)
    return last is not None and last >= today and not kept(row)


def runs_out_quietly(row: Mapping[str, Any]) -> bool:
    """A one-off warranty just ends: there's nothing to renew, so it's never overdue."""
    return row.get("category") == RENEWAL_WARRANTY and not repeats(row)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Status:
    status: str  # OK, DUE_SOON, DECIDE, OVERDUE, or the stored status of one that ended
    days_left: int
    cancel_by: date | None
    cancel_days_left: int | None

    @property
    def needs_attention(self) -> bool:
        return self.status in ATTENTION


def status_of(row: Mapping[str, Any], today: date) -> Status:
    due = parse_date(row.get("due_date")) or today
    left = (due - today).days
    last = cancel_by(row)
    cancel_left = (last - today).days if last is not None else None
    ahead = int(row.get("remind_days") or 0)
    if row.get("status") in (RENEWAL_CANCELLED, RENEWAL_EXPIRED):
        name = str(row["status"])
    elif left < 0 and not row.get("autopay") and not runs_out_quietly(row):
        name = OVERDUE
    elif cancel_left is not None and not kept(row) and 0 <= cancel_left <= ahead:
        name = DECIDE
    elif left <= ahead:
        name = DUE_SOON
    else:
        name = OK
    return Status(name, left, last, cancel_left)


def needs_action(row: Mapping[str, Any], status: Status) -> bool:
    """Whether somebody has something to do about it now: pay it, renew it, or decide whether to cancel."""
    if status.needs_attention:
        return True
    return status.status == DUE_SOON and not row.get("autopay") and not runs_out_quietly(row)


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Stage:
    day: date
    name: str

    @property
    def order(self) -> tuple[str, int]:
        return self.day.isoformat(), _RANK[self.name]


def stages(row: Mapping[str, Any]) -> list[Stage]:
    """The reminders for the current due date, in the order they come up."""
    due = parse_date(row.get("due_date"))
    if due is None:
        return []
    ahead = timedelta(days=int(row.get("remind_days") or 0))
    out: list[Stage] = []
    last = cancel_by(row)
    if last is not None and not kept(row):
        if ahead:
            out.append(Stage(last - ahead, STAGE_DECIDE))
        out.append(Stage(last, LAST_DAY))
    if ahead:
        out.append(Stage(due - ahead, AHEAD))
    if not row.get("autopay") or not ahead:
        out.append(Stage(due, DAY))
    return sorted(out, key=lambda stage: stage.order)


def _marker(row: Mapping[str, Any], stage: Stage) -> str:
    return f"{row['due_date']}|{stage.day.isoformat()}|{_RANK[stage.name]}"


def _handled(row: Mapping[str, Any]) -> tuple[str, int]:
    """The last stage dealt with for the current due date, comparable with :attr:`Stage.order`."""
    parts = str(row.get("alerted") or "").split("|")
    if len(parts) == 3 and parts[0] == row.get("due_date") and parts[2].isdigit():
        return parts[1], int(parts[2])
    return "", -1


def due_stage(row: Mapping[str, Any], now_local: datetime, clock: time) -> tuple[Stage | None, str | None]:
    """The reminder to send now, and what to store in ``alerted`` (``None`` for no change).

    The time of day is ``clock``. A stage whose day went by while Home Assistant was off goes out on a later
    day, except one about cancelling once it's too late to cancel.
    """
    today = now_local.date()
    start = datetime.combine(today, clock, now_local.tzinfo)
    if not start <= now_local <= start + REMIND_FOR:
        return None, None
    reached = [stage for stage in stages(row) if stage.day <= today and stage.order > _handled(row)]
    if not reached:
        return None, None
    marker = _marker(row, reached[-1])
    useful = [stage for stage in reached if stage.name not in (STAGE_DECIDE, LAST_DAY) or can_still_cancel(row, today)]
    return (useful[-1] if useful else None), marker


def already_reached(row: Mapping[str, Any], now_local: datetime, clock: time, *, whole_day: bool = False) -> str | None:
    """What to store in ``alerted`` for a renewal that was just added, edited or renewed.

    Whoever did that knows where it stands, so stages that have come up already aren't announced.
    With ``whole_day`` today's count too, even if their time of day is still to come.
    """
    today = now_local.date()
    past_today = whole_day or now_local.time() >= clock
    reached = [stage for stage in stages(row) if stage.day < today or (stage.day == today and past_today)]
    return _marker(row, reached[-1]) if reached else None


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------
def money(value: float | None, currency: str) -> str:
    return "" if value is None else f"{currency}{value:,.2f}".replace(".00", "")


def day_text(day: date, today: date) -> str:
    """``Mar 5``, with the year when it isn't this one."""
    text = f"{day.strftime('%b')} {day.day}"
    return text if day.year == today.year else f"{text}, {day.year}"


def _when(left: int, day: date, today: date) -> str:
    if left == 0:
        return "today"
    return f"tomorrow ({day_text(day, today)})" if left == 1 else f"in {left} days ({day_text(day, today)})"


def verb(row: Mapping[str, Any]) -> str:
    """What happens on the date: it runs out, renews by itself, or is due to be paid."""
    if not repeats(row):
        return "expires"
    return "renews" if row.get("autopay") else "due"


def alert_message(row: Mapping[str, Any], today: date, currency: str = "$") -> str:
    """``Last day to cancel is in 7 days (Mar 1). Renews in 21 days (Mar 15), $300 on autopay.``"""
    due = parse_date(row["due_date"]) or today
    left = (due - today).days
    if left < 0:
        text = ("Was due " if repeats(row) else "Expired ") + day_text(due, today)
    else:
        text = f"{verb(row).capitalize()} {_when(left, due, today)}"
    if row.get("amount"):
        text += f", {money(row['amount'], currency)}" + (" on autopay" if row.get("autopay") else "")
    text += "."
    last = cancel_by(row)
    if last is None or not can_still_cancel(row, today):
        return text
    if last == today:
        return f"Today is the last day to cancel. {text}"
    return f"Last day to cancel is {_when((last - today).days, last, today)}. {text}"


def alert_actions(row: Mapping[str, Any], today: date) -> list[dict[str, str]]:
    """The notification's buttons. Each names the due date, so an old notification can't act on a later one."""

    def button(kind: str, title: str) -> dict[str, str]:
        return {"action": f"{ACTION_PREFIX}{kind}_{str(row['due_date']).replace('-', '')}_{row['id']}", "title": title}

    if can_still_cancel(row, today):
        return [button("KEEP", "Keep it"), button("STOP", "I cancelled it")]
    if repeats(row) and not row.get("autopay"):
        return [button("DONE", "Renewed")]
    return []  # a one-off needs its new date, and autopay needs nothing


def notification_data(row: Mapping[str, Any], today: date, link: str) -> dict[str, Any]:
    """Companion-app extras: tap to open the renewal, replace its older reminder, and the buttons."""
    data: dict[str, Any] = {**ANDROID_ALERT, "tag": f"taskdragon-renewal-{row['id']}", "group": "taskdragon", "url": link, "clickAction": link}
    actions = alert_actions(row, today)
    if actions:
        data["actions"] = actions
    return data


def parse_action(action: Any) -> tuple[str, str, str] | None:
    """``("renew" | "keep" | "cancel", due date, renewal id)`` for one of our buttons, else ``None``."""
    match = _ACTION_RE.match(str(action or ""))
    if match is None:
        return None
    kind, year, month, day, renewal_id = match.groups()
    return ACTION_KINDS[kind], f"{year}-{month}-{day}", renewal_id
