"""Store-arrival nudges (no Home Assistant imports, so it can be unit tested).

A shopping list can be tied to a Home Assistant zone (``zone_entity_id`` in the
plan's settings). When a household member enters that zone, whatever is still
open on the list is sent to that person's phone, and nobody else's.

After a nudge the person isn't nudged for that zone again for
:data:`COOLDOWN`, so driving around the car park or a jumpy GPS fix doesn't
repeat it. The notification's *Not today* button keeps the zone quiet until
midnight; the companion app reports the tap as a
``mobile_app_notification_action`` event whose action is
:data:`ACTION_MUTE` followed by the zone's object id.

Quiet times are kept as ``{"person.alex|zone.costco": "<UTC ISO time>"}``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, time, timedelta
from typing import Any

from .const import AISLES, ANDROID_ALERT, ARCHETYPE_SHOPPING
from .timeutil import parse_datetime, to_utc_iso

ZONE_RE = re.compile(r"^zone\.[a-z0-9_]{1,100}$")
COOLDOWN = timedelta(hours=2)
ACTION_MUTE = "TASKDRAGON_STORE_MUTE_"
LISTED_ITEMS = 6  # named per list; the rest are counted
ITEM_CHARS = 60


def clean_zone(value: Any) -> str | None:
    """A ``zone.*`` entity id or ``None``; anything else raises ``ValueError``."""
    text = str(value or "").strip()
    if not text:
        return None
    if ZONE_RE.match(text):
        return text
    raise ValueError("Stores are Home Assistant zones, like zone.costco")


def plan_zone(plan: Mapping[str, Any]) -> str | None:
    """The zone a plan's nudges belong to (shopping lists only)."""
    if plan.get("archetype") != ARCHETYPE_SHOPPING or plan.get("archived") or plan.get("is_template"):
        return None
    return (plan.get("settings") or {}).get("zone_entity_id") or None


def arrivals(before: Iterable[str] | None, after: Iterable[str] | None) -> list[str]:
    """Who entered a zone, from its ``persons`` attribute before and after a change."""
    return sorted(set(after or ()) - set(before or ()))


# ----------------------------------------------------------------------
# Quiet times
# ----------------------------------------------------------------------
def _key(person: str, zone: str) -> str:
    return f"{person}|{zone}"


def is_quiet(quiet: Mapping[str, Any], person: str, zone: str, now: datetime) -> bool:
    until = parse_datetime(quiet.get(_key(person, zone)))
    return until is not None and now < until


def quieted(quiet: Mapping[str, Any], person: str, zone: str, until: datetime, now: datetime) -> dict[str, str]:
    """``quiet`` with one more quiet time (never shortened) and the expired ones dropped."""
    kept: dict[str, str] = {}
    for key, value in quiet.items():
        moment = parse_datetime(value)
        if moment is not None and moment > now:
            kept[key] = to_utc_iso(moment)
    current = parse_datetime(kept.get(_key(person, zone)))
    kept[_key(person, zone)] = to_utc_iso(max(until, current) if current else until)
    return kept


def end_of_day(now_local: datetime) -> datetime:
    """The coming midnight."""
    return datetime.combine(now_local.date() + timedelta(days=1), time(), tzinfo=now_local.tzinfo)


# ----------------------------------------------------------------------
# The notification
# ----------------------------------------------------------------------
def by_aisle(items: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Items in the order the shopping list shows its aisles."""
    order = {aisle: index for index, aisle in enumerate(AISLES)}
    return sorted(items, key=lambda item: order.get(item.get("category") or "", len(order)))


def _item_label(item: Mapping[str, Any]) -> str:
    name = str(item.get("summary") or "Item").strip()
    if len(name) > ITEM_CHARS:
        name = name[: ITEM_CHARS - 1].rstrip() + "…"
    quantity = str(item.get("quantity") or "").strip()
    return f"{name} ({quantity})" if quantity else name


def nudge_text(zone_name: str, lists: Sequence[tuple[str, Sequence[Mapping[str, Any]]]]) -> tuple[str, str]:
    """The notification's title and message for ``[(list name, its open items), ...]``."""
    total = sum(len(items) for _name, items in lists)
    lines = []
    for name, items in lists:
        listed = [_item_label(item) for item in by_aisle(items)]
        text = ", ".join(listed[:LISTED_ITEMS])
        if len(listed) > LISTED_ITEMS:
            text += f" and {len(listed) - LISTED_ITEMS} more"
        lines.append(f"{name}: {text}")
    return f"{zone_name}: {total} thing{'' if total == 1 else 's'} to get", "\n".join(lines)


def nudge_data(zone: str, link: str, *, mute_button: bool) -> dict[str, Any]:
    """Companion-app extras: tap to open the list, replace an older nudge for the same store."""
    data: dict[str, Any] = {
        **ANDROID_ALERT,
        "tag": f"taskdragon-store-{zone.partition('.')[2]}",
        "group": "taskdragon",
        "url": link,
        "clickAction": link,
    }
    if mute_button:
        data["actions"] = [{"action": f"{ACTION_MUTE}{zone.partition('.')[2]}", "title": "Not today"}]
    return data


def parse_mute(action: Any) -> str | None:
    """The zone of a tapped *Not today* button, else ``None``."""
    text = str(action or "")
    if not text.startswith(ACTION_MUTE):
        return None
    zone = f"zone.{text[len(ACTION_MUTE):]}"
    return zone if ZONE_RE.match(zone) else None
