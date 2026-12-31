"""Household counts behind the native ``sensor.*`` and ``binary_sensor.*`` entities, and the card's
*Who did what* summary (pure logic).

Sensor state and attributes are readable by every Home Assistant user, so only
household plans count: private plans, wishlists (secret gifts) and templates are
left out, the same boundary the native to-do entities keep.

* Tasks: open top-level tasks of quick lists, chore plans and projects that are
  due today or overdue, in total and per household member they are assigned to.
* Maintenance: overdue, due-soon and triggered tasks.
* Pantry: items marked low or out, and items to use up soon.
* Renewals: due within 30 days, overdue, and with a last day to cancel coming up. Prices are left out.
* Points: each person's balance, while points are turned on.
* Water softeners: the learned salt model (level, days until the refill warning
  and until empty).

*Who did what* (:func:`who_did_what`) keeps the same boundary, whoever opens it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from . import renewals as r
from .const import (
    ARCHETYPE_DAILY,
    ARCHETYPE_HOARD,
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_PANTRY,
    ARCHETYPE_PROJECTS,
    ARCHETYPE_QUICK,
    ARCHETYPE_RENEWALS,
    MAINT_SEVERITY,
    OBJECT_SOFTENER,
    RENEWAL_ACTIVE,
    STATUS_BLOCKED,
    STATUS_IN_PROCESS,
    STATUS_NEEDS_ACTION,
    STOCK_LOW,
    STOCK_OUT,
)
from .database import MOBJECTS, RENEWALS
from .points import fair_share
from .timeutil import parse_datetime, to_utc_iso
from .use_by import use_soon

TASK_ARCHETYPES = (ARCHETYPE_QUICK, ARCHETYPE_DAILY, ARCHETYPE_PROJECTS)
OPEN_TASK_STATUSES = (STATUS_NEEDS_ACTION, STATUS_IN_PROCESS, STATUS_BLOCKED)
TOP_CHORES = 3  # per person in "Who did what"
LIST_LIMIT = 20  # items listed in an attribute; the state always has the full count
SALT_KEYS = ("known", "level", "label", "days_until_refill", "days_until_empty", "below_warning", "confidence", "daily_use", "unit")


def counts_toward_stats(plan: Mapping[str, Any]) -> bool:
    return not plan.get("is_private") and not plan.get("is_template") and plan.get("archetype") != ARCHETYPE_HOARD


def _task_row(task: Mapping[str, Any], plan_names: Mapping[str, str]) -> dict[str, Any]:
    return {
        "summary": task["summary"],
        "plan": plan_names.get(task["plan_id"]),
        "due": task["due_date"],
        "assigned_to": list(task.get("assigned_to") or []),
    }


async def household_snapshot(db: Any, planner: Any, maintenance: Any, household: Sequence[str]) -> dict[str, Any]:
    """Everything the sensors show, gathered in one pass.

    ``maintenance`` is the :class:`~.maintenance_manager.MaintenanceManager`;
    ``household`` the person entities that get a "tasks left" sensor.
    """
    day = planner.today()
    today = day.isoformat()
    plans = [plan for plan in await db.list_plans() if counts_toward_stats(plan)]
    names = {plan["id"]: plan["name"] for plan in plans}
    by_kind: dict[str, list[str]] = {}
    for plan in plans:
        by_kind.setdefault(plan["archetype"], []).append(plan["id"])

    task_plans = [pid for kind in TASK_ARCHETYPES for pid in by_kind.get(kind, [])]
    tasks = await db.list_tasks(plan_ids=task_plans, statuses=OPEN_TASK_STATUSES, top_level_only=True)
    due_today = [t for t in tasks if t["due_date"] == today]
    overdue = sorted((t for t in tasks if t["due_date"] and t["due_date"] < today), key=lambda t: t["due_date"])
    people: dict[str, dict[str, Any]] = {}
    for person in household:
        mine_today = [t for t in due_today if person in (t.get("assigned_to") or [])]
        mine_overdue = [t for t in overdue if person in (t.get("assigned_to") or [])]
        people[person] = {
            "remaining": len(mine_today) + len(mine_overdue),
            "due_today": len(mine_today),
            "overdue": len(mine_overdue),
            "tasks": [_task_row(t, names) for t in (mine_overdue + mine_today)[:LIST_LIMIT]],
        }

    maint_plans = by_kind.get(ARCHETYPE_MAINTENANCE, [])
    maint = {"overdue": 0, "due_soon": 0, "triggered": 0, "tasks": []}
    attention: list[dict[str, Any]] = []
    for plan_id, entry in (await maintenance.summary(maint_plans) if maint_plans else {}).items():
        for key in ("overdue", "due_soon", "triggered"):
            maint[key] += entry[key]
        attention.extend({**row, "plan": names.get(plan_id)} for row in entry["attention"])
    attention.sort(key=lambda row: (-MAINT_SEVERITY[row["status"]], row["due"] or "9999"))
    maint["tasks"] = [
        {k: row.get(k) for k in ("code", "name", "object_name", "plan", "status", "countdown", "due")} for row in attention[:LIST_LIMIT]
    ]

    pantry = {"low": 0, "out": 0, "items": [], "use_soon": 0, "past_use_by": 0, "use_soon_items": []}
    stocked: list[dict[str, Any]] = []
    for plan_id in by_kind.get(ARCHETYPE_PANTRY, []):
        items = await db.list_pantry(plan_id)
        stocked.extend(items)
        for item in items:
            if item["stock_state"] in (STOCK_LOW, STOCK_OUT):
                pantry["low" if item["stock_state"] == STOCK_LOW else "out"] += 1
                if len(pantry["items"]) < LIST_LIMIT:
                    pantry["items"].append({"name": item["name"], "state": item["stock_state"], "plan": names.get(plan_id)})

    expiring = use_soon(stocked, day)
    pantry["use_soon"] = len(expiring)
    pantry["past_use_by"] = sum(left < 0 for _item, left in expiring)
    pantry["use_soon_items"] = [
        {"name": item["name"], "use_by": item["use_by"], "days_left": left, "plan": names.get(item["plan_id"])} for item, left in expiring[:LIST_LIMIT]
    ]

    due_rows: list[dict[str, Any]] = []
    for row in await db.rows(RENEWALS, {"plan_id": by_kind.get(ARCHETYPE_RENEWALS, []), "status": RENEWAL_ACTIVE}, order=("due_date", "title")):
        status = r.status_of(row, day)
        due_rows.append(
            {
                "title": row["title"],
                "plan": names.get(row["plan_id"]),
                "due": row["due_date"],
                "days_left": status.days_left,
                "status": status.status,
                "autopay": row["autopay"],
                "cancel_by": status.cancel_by.isoformat() if status.cancel_by and r.can_still_cancel(row, day) else None,
            }
        )
    coming = [row for row in due_rows if 0 <= row["days_left"] <= r.SOON_DAYS]
    late = [row for row in due_rows if row["status"] == r.OVERDUE]
    deciding = [row for row in due_rows if row["status"] == r.DECIDE]

    softeners: dict[str, dict[str, Any]] = {}
    if maint_plans:
        for obj in await db.rows(MOBJECTS, {"plan_id": maint_plans, "object_type": OBJECT_SOFTENER, "archived": 0}, order=("number",)):
            salt = maintenance.salt_summary(obj)
            softeners[obj["id"]] = {"name": obj["name"], "plan": names.get(obj["plan_id"]), **{k: salt.get(k) for k in SALT_KEYS}}
            if salt.get("known"):
                softeners[obj["id"]]["percent"] = round(float(salt["fraction"]) * 100, 1)

    return {
        "today": today,
        "tasks": {
            "due_today": len(due_today),
            "overdue": len(overdue),
            "due_today_tasks": [_task_row(t, names) for t in due_today[:LIST_LIMIT]],
            "overdue_tasks": [_task_row(t, names) for t in overdue[:LIST_LIMIT]],
        },
        "people": people,
        "maintenance": maint,
        "pantry": pantry,
        "renewals": {
            "due_soon": len(coming),
            "overdue": len(late),
            "to_decide": len(deciding),
            "due_soon_items": coming[:LIST_LIMIT],
            "overdue_items": late[:LIST_LIMIT],
            "to_decide_items": deciding[:LIST_LIMIT],
        },
        "softeners": softeners,
        "points": await planner.rewards.sensor_data() if planner.rewards is not None else {},
    }


async def who_did_what(
    db: Any, planner: Any, start: date, end: date, *, household: Sequence[str], user_people: Mapping[str, str]
) -> dict[str, Any]:
    """What each person finished from ``start`` through ``end``: how much, how long it takes and which chores most.

    Counts quick lists, chores, projects and maintenance on household plans, for whoever ticked them
    off. Shopping and packing items are left out (thirty groceries aren't thirty chores), and a
    checklist counts once, with its task. ``household`` people are listed even with nothing done.
    ``user_people`` maps user ids to person entities, for completions from before a user had a person.
    ``automatic`` is what no person did: automations and Mealie. ``even`` is what everybody would have done
    with the work split evenly, and ``points`` what each person earned (``None`` while points are off).
    """
    plans = [plan for plan in await db.list_plans(include_archived=True) if counts_toward_stats(plan)]
    hour = time(planner.rollover_hour)
    since = to_utc_iso(datetime.combine(start, hour, planner.tz))
    until = to_utc_iso(datetime.combine(end + timedelta(days=1), hour, planner.tz))
    rows = await db.finished_tasks([p["id"] for p in plans if p["archetype"] in TASK_ARCHETYPES], since, until)
    margin = timedelta(days=1)
    maintenance = await db.finished_maintenance(
        [p["id"] for p in plans if p["archetype"] == ARCHETYPE_MAINTENANCE], (start - margin).isoformat(), (end + margin).isoformat()
    )
    for row in maintenance:
        # Calendar days here: one logged for an earlier day is stored at midnight, before the rollover hour.
        moment = parse_datetime(row["occurred_at"], planner.tz)
        if moment is not None and start <= moment.astimezone(planner.tz).date() <= end:
            rows.append(row)

    def entry(person: str | None, name: str | None) -> dict[str, Any]:
        return {"person": person, "name": name, "count": 0, "minutes": 0, "timed": 0, "chores": {}}

    people: dict[str, dict[str, Any]] = {person: entry(person, None) for person in household}
    settings = await planner.rewards.settings() if planner.rewards is not None else None
    earned = await db.points_earned(since, until) if settings and settings["enabled"] else None
    automatic = 0
    for row in rows:
        person = row["person_entity_id"] or user_people.get(row["user_id"] or "")
        if person is None and not row["user_id"]:
            automatic += 1
            continue
        who = people.setdefault(person or f"user:{row['user_id']}", entry(person, None))
        if user_people.get(row["user_id"] or "", person) == person:
            who["name"] = row["user_name"] or who["name"]  # not the name of a parent who ticked it off for them
        who["count"] += 1
        if row["minutes"]:
            who["minutes"] += int(row["minutes"])
            who["timed"] += 1
        chore = who["chores"].setdefault(str(row["summary"] or "").casefold(), {"summary": row["summary"], "count": 0})
        chore["summary"] = row["summary"]
        chore["count"] += 1
    for who in people.values():
        chores = sorted(who["chores"].values(), key=lambda c: (-c["count"], str(c["summary"]).casefold()))
        who["chores"] = chores[:TOP_CHORES]
        who["more"] = len(chores) - len(who["chores"])
        who["points"] = earned.get(who["person"] or "", 0) if earned is not None else None
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "people": sorted(people.values(), key=lambda who: (-who["count"], -who["minutes"])),
        "count": sum(who["count"] for who in people.values()),
        "timed": sum(who["timed"] for who in people.values()),
        "even": fair_share([who["count"] for who in people.values()]),
        "automatic": automatic,
    }
