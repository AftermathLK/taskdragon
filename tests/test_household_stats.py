"""Household counts behind the native sensors, on a real SQLite database."""

from __future__ import annotations

import pytest
from conftest import plan_by_name

from taskdragon.household_stats import household_snapshot
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import Actor

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)


@pytest.fixture
async def maint(planner):
    manager = MaintenanceManager(planner.db, planner, state_reader=lambda _entity: None, area_names=dict)
    await manager.async_load()
    return manager


async def test_household_snapshot_counts_only_household_plans(planner, maint) -> None:
    # Today is Tuesday 2026-10-27 (see conftest).
    chores = await plan_by_name(planner, "Daily Chores")
    groceries = await plan_by_name(planner, "Groceries")
    await planner.save_task({"plan_id": chores["id"], "summary": "Dishes", "due_date": "2026-10-27", "assigned_to": ["person.alex"]})
    await planner.save_task({"plan_id": chores["id"], "summary": "Laundry", "due_date": "2026-10-25", "assigned_to": ["person.sam"]})
    await planner.save_task({"plan_id": chores["id"], "summary": "Mow", "due_date": "2026-10-28", "assigned_to": ["person.alex"]})
    done = await planner.save_task({"plan_id": chores["id"], "summary": "Trash", "due_date": "2026-10-27"})
    await planner.set_completed(done["uid"], True)
    await planner.save_task({"plan_id": groceries["id"], "summary": "Milk", "due_date": "2026-10-27"})  # shopping: not a task count
    secret = await planner.create_plan({"name": "Surprise party", "archetype": "daily_chores", "is_private": True}, ALEX)
    await planner.save_task({"plan_id": secret["id"], "summary": "Order cake", "due_date": "2026-10-20", "assigned_to": ["person.alex"]}, ALEX)

    pantry = await plan_by_name(planner, "Pantry & Spices")
    cumin = await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Cumin", "low_action": "none"})
    await planner.set_pantry_state(cumin["id"], "out", action="none")
    await planner.save_pantry_item({"plan_id": pantry["id"], "name": "Salt"})

    home = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": home["id"], "name": "Furnace"}, ALEX)
    await maint.save_task({"object_id": furnace["id"], "name": "Annual Service", "schedule_mode": "planned", "interval_value": 1, "interval_unit": "years", "next_due": "2026-11-01"}, ALEX)
    await maint.save_task({"object_id": furnace["id"], "name": "Replace Filter", "schedule_mode": "planned", "interval_value": 3, "interval_unit": "months", "next_due": "2026-10-01"}, ALEX)
    softener = await maint.save_object({"plan_id": home["id"], "name": "Water Softener", "object_type": "water_softener", "config": {"scale": "levels", "max_level": 8}}, ALEX)

    stats = await household_snapshot(planner.db, planner, maint, ["person.alex", "person.sam", "person.kim"])

    assert stats["today"] == "2026-10-27"
    assert (stats["tasks"]["due_today"], stats["tasks"]["overdue"]) == (1, 1)
    assert [t["summary"] for t in stats["tasks"]["due_today_tasks"]] == ["Dishes"]
    assert stats["tasks"]["overdue_tasks"] == [{"summary": "Laundry", "plan": "Daily Chores", "due": "2026-10-25", "assigned_to": ["person.sam"]}]
    assert {p: v["remaining"] for p, v in stats["people"].items()} == {"person.alex": 1, "person.sam": 1, "person.kim": 0}
    assert "Order cake" not in str(stats)  # private plans never reach entity state

    assert (stats["maintenance"]["overdue"], stats["maintenance"]["due_soon"]) == (1, 1)
    assert [t["name"] for t in stats["maintenance"]["tasks"]] == ["Replace Filter", "Annual Service"]  # worst first

    assert (stats["pantry"]["low"], stats["pantry"]["out"]) == (0, 1)
    assert stats["pantry"]["items"] == [{"name": "Cumin", "state": "out", "plan": "Pantry & Spices"}]

    salt = stats["softeners"][softener["id"]]
    assert salt["name"] == "Water Softener" and salt["known"] is False and "percent" not in salt


async def test_private_maintenance_plans_and_softeners_are_left_out(planner, maint) -> None:
    private = await planner.create_plan({"name": "My Garage", "archetype": "home_maintenance", "is_private": True}, ALEX)
    await maint.save_object({"plan_id": private["id"], "name": "Hidden Softener", "object_type": "water_softener"}, ALEX)
    stats = await household_snapshot(planner.db, planner, maint, [])
    assert stats["softeners"] == {} and stats["people"] == {}
