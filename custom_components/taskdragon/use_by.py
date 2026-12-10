"""Use-by dates on pantry items (no Home Assistant imports, so it can be unit tested).

A pantry item can carry a ``use_by`` date. From :data:`USE_SOON_DAYS` days
before it, the item counts as *use soon* until it's marked Out or restocked.

A pantry can remind a phone, or the household's phones, once a day at its own
time (``use_by_target`` and ``use_by_time`` in the plan's settings). To stay
useful rather than nagging, it only does so on a day when something has just
reached *use soon* or is at its last day; the message then lists everything
that's due.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, time
from typing import Any

from .const import ANDROID_ALERT, STOCK_OUT
from .timeutil import parse_date

USE_SOON_DAYS = 3
REMIND_AT = (USE_SOON_DAYS, 0)  # days left that set off a reminder
REMIND_TIME = time(9)
LISTED_ITEMS = 8  # named in a reminder; the rest are counted


def days_left(item: Mapping[str, Any], today: date) -> int | None:
    """Days until the use-by date (negative once it has passed); ``None`` without one, or when it's all gone."""
    use_by = parse_date(item.get("use_by"))
    if use_by is None or item.get("stock_state") == STOCK_OUT:
        return None
    return (use_by - today).days


def use_soon(items: Iterable[Mapping[str, Any]], today: date) -> list[tuple[Mapping[str, Any], int]]:
    """What to use up now, soonest first, with the days each has left."""
    rows = [(item, left) for item in items if (left := days_left(item, today)) is not None and left <= USE_SOON_DAYS]
    return sorted(rows, key=lambda row: (row[1], str(row[0]["name"]).lower()))


def reminder_due(rows: Sequence[tuple[Mapping[str, Any], int]]) -> bool:
    """Whether today's list has something worth a notification."""
    return any(left in REMIND_AT for _item, left in rows)


def in_words(left: int) -> str:
    if left < 0:
        return "1 day past" if left == -1 else f"{-left} days past"
    return {0: "today", 1: "tomorrow"}.get(left, f"in {left} days")


def reminder_text(rows: Sequence[tuple[Mapping[str, Any], int]]) -> tuple[str, str]:
    """The notification's title and message: ``Milk (today), Spinach (in 3 days)``."""
    names = [f"{str(item['name'])[:60]} ({in_words(left)})" for item, left in rows[:LISTED_ITEMS]]
    if len(rows) > LISTED_ITEMS:
        names.append(f"{len(rows) - LISTED_ITEMS} more")
    return "Use it up soon", ", ".join(names)


def notification_data(plan_id: str, link: str) -> dict[str, Any]:
    """Companion-app extras: tap to open the pantry, replace yesterday's reminder."""
    return {**ANDROID_ALERT, "tag": f"taskdragon-useby-{plan_id}", "group": "taskdragon", "url": link, "clickAction": link}
