"""Household counts behind the native ``sensor.*`` and ``binary_sensor.*`` entities (pure logic).

Sensor state and attributes are readable by every Home Assistant user, so only
household plans count: private plans, wishlists (secret gifts) and templates are
left out, the same boundary the native to-do entities keep.

* Tasks: open top-level tasks of quick lists, chore plans and projects that are
  due today or overdue, in total and per household member they are assigned to.
* Maintenance: overdue, due-soon and triggered tasks.
* Pantry: items marked low or out, and items to use up soon.
* Water softeners: the learned salt model (level, days until the refill warning
  and until empty).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .const import (
    ARCHETYPE_DAILY,
    ARCHETYPE_HOARD,
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_PANTRY,
    ARCHETYPE_PROJECTS,
    ARCHETYPE_QUICK,
    MAINT_SEVERITY,
    OBJECT_SOFTENER,
    STATUS_BLOCKED,
    STATUS_IN_PROCESS,
    STATUS_NEEDS_ACTION,
    STOCK_LOW,
    STOCK_OUT,
)
from .database import MOBJECTS
from .use_by import use_soon

TASK_ARCHETYPES = (ARCHETYPE_QUICK, ARCHETYPE_DAILY, ARCHETYPE_PROJECTS)
OPEN_TASK_STATUSES = (STATUS_NEEDS_ACTION, STATUS_IN_PROCESS, STATUS_BLOCKED)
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
        "softeners": softeners,
    }
