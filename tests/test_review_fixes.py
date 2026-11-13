"""Regression tests for the 1.5.2 review fixes."""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import date, datetime

import pytest

from conftest import TZ, plan_by_name

from taskdragon.backup_manager import BackupManager
from taskdragon.database import MEVENTS, MPARTS
from taskdragon.hoard import HoardManager, SecretBox
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import Actor, PlannerError
from taskdragon.price_tracker import GuardedFetcher, ProductLookup
from taskdragon.recurrence import MAX_OCCURRENCE_STEPS, next_calendar_occurrence, validate_rrule

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
ELLIE = Actor(user_id="u-ellie", user_name="Ellie", person="person.ellie")
USERS = {"person.alex": "u-alex", "person.sam": "u-sam", "person.ellie": "u-ellie"}
PDF = b"%PDF-1.4\n" + b"x" * 500


# ---------------------------------------------------------------------------
# H-1: recurrence rules can't stall the event loop
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=SECONDLY",
        "FREQ=MINUTELY;INTERVAL=5",
        "FREQ=HOURLY",
        "FREQ=DAILY;BYHOUR=1,2,3",
        "FREQ=MONTHLY;BYSETPOS=1;BYDAY=MO",
        "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=MONTHLY;BYMONTH=4;BYMONTHDAY=-31",
        "FREQ=DAILY;INTERVAL=0",
        "FREQ=DAILY;INTERVAL=100000",
        "FREQ=YEARLY;BYMONTH=13",
    ],
)
def test_rules_that_could_spin_are_refused(rule: str) -> None:
    with pytest.raises(ValueError):
        validate_rrule(rule)


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=DAILY",
        "FREQ=WEEKLY",
        "FREQ=WEEKLY;BYDAY=MO,TH",
        "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU",
        "FREQ=MONTHLY;BYMONTHDAY=31",
        "FREQ=MONTHLY;INTERVAL=3",
        "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29",
    ],
)
def test_the_rules_the_card_writes_still_validate(rule: str) -> None:
    assert validate_rrule(rule) == rule


def test_an_ancient_anchor_gives_up_instead_of_walking_forever() -> None:
    assert MAX_OCCURRENCE_STEPS < 365 * 100
    assert next_calendar_occurrence("FREQ=DAILY", date(1900, 1, 1), date(2026, 10, 27)) is None
    assert next_calendar_occurrence("FREQ=DAILY", date(2026, 1, 1), date(2026, 10, 27)) == date(2026, 10, 28)


async def test_saving_a_per_second_rule_is_a_validation_error(planner) -> None:
    chores = await plan_by_name(planner, "Daily Chores")
    with pytest.raises(PlannerError):
        await planner.save_task(
            {"plan_id": chores["id"], "summary": "Spin", "recurrence_mode": "calendar", "recurrence_rule": "FREQ=SECONDLY", "due_date": "2000-01-01"}, SAM
        )


# ---------------------------------------------------------------------------
# H-2 / L-3: backups
# ---------------------------------------------------------------------------
class Now:
    def __init__(self) -> None:
        self.value = datetime(2026, 10, 26, 3, 15, 0, tzinfo=TZ)

    def __call__(self) -> datetime:
        return self.value


def _backups(db, tmp_path, now: Now) -> BackupManager:
    async def users():
        return []

    return BackupManager(
        db=db,
        docs_dir=str(tmp_path / "docs"),
        backup_dir=str(tmp_path / "backups"),
        app_version="test",
        users=users,
        people=lambda: [],
        options=lambda: {},
        local_now=now,
    )


async def test_restoring_the_oldest_snapshot_keeps_it(planner, tmp_path) -> None:
    maint = MaintenanceManager(planner.db, planner)
    home = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": home["id"], "name": "Furnace"}, ALEX)
    docs = tmp_path / "docs"
    docs.mkdir()
    sha = hashlib.sha256(PDF).hexdigest()
    (docs / sha).write_bytes(PDF)
    await maint.add_document({"object_id": furnace["id"], "kind": "file", "sha256": sha, "filename": "manual.pdf", "content_type": "application/pdf", "size": len(PDF)}, ALEX)
    now = Now()
    backups = _backups(planner.db, tmp_path, now)
    await backups.save_settings({"retention": 3})
    names = []
    for day in (26, 27, 28):
        now.value = datetime(2026, 10, day, 3, 15, 0, tzinfo=TZ)
        names.append((await backups.create_snapshot())["name"])
    now.value = datetime(2026, 10, 29, 9, 0, 0, tzinfo=TZ)
    os.remove(docs / sha)  # the backup holds the only copy

    report = await backups.restore_snapshot(names[0], "replace")

    assert report["documents"]["restored"] == 1
    assert (docs / sha).read_bytes() == PDF
    left = [s["name"] for s in await backups.list_snapshots()]
    assert names[0] in left and report["safety_snapshot"] in left
    assert backups.restoring is False


async def test_retention_still_counts_without_a_protected_snapshot(planner, tmp_path) -> None:
    now = Now()
    backups = _backups(planner.db, tmp_path, now)
    await backups.save_settings({"retention": 2})
    for day in (26, 27, 28):
        now.value = datetime(2026, 10, day, 3, 15, 0, tzinfo=TZ)
        await backups.create_snapshot()
    assert len(await backups.list_snapshots()) == 2


async def test_a_missed_backup_minute_is_caught_up_once(planner, tmp_path) -> None:
    now = Now()
    backups = _backups(planner.db, tmp_path, now)
    now.value = datetime(2026, 10, 26, 3, 14, 0, tzinfo=TZ)
    assert await backups.daily_tick() is None  # not yet time
    now.value = datetime(2026, 10, 26, 9, 40, 0, tzinfo=TZ)  # Home Assistant was restarting at 03:15
    assert (await backups.daily_tick())["kind"] == "snapshot"
    assert await backups.daily_tick() is None
    restarted = _backups(planner.db, tmp_path, now)  # a restart later the same day doesn't repeat it
    assert await restarted.daily_tick() is None
    now.value = datetime(2026, 10, 27, 3, 15, 0, tzinfo=TZ)
    assert (await restarted.daily_tick())["kind"] == "snapshot"
    assert len(await backups.list_snapshots()) == 2


# ---------------------------------------------------------------------------
# M-1: maintenance completion validates first and runs one at a time
# ---------------------------------------------------------------------------
async def _filter_task(planner):
    maint = MaintenanceManager(planner.db, planner)
    home = await plan_by_name(planner, "Home Maintenance")
    furnace = await maint.save_object({"plan_id": home["id"], "name": "Furnace"}, ALEX)
    part = await maint.save_part({"plan_id": home["id"], "object_id": furnace["id"], "part_name": "Filter", "current_stock": 5, "restock_action": "none"}, ALEX)
    task = await maint.save_task(
        {"object_id": furnace["id"], "name": "Replace filter", "interval_value": 3, "interval_unit": "months", "parts": [{"part_id": part["id"], "quantity": 1}]}, ALEX
    )
    return maint, task, part


@pytest.mark.parametrize("bad", [{"cost": -20}, {"performed_by": "not a person"}, {"notes": "x" * 5000}, {"duration_minutes": -1}, {"salt": {"level": "lots"}}])
async def test_a_rejected_completion_changes_nothing(planner, bad) -> None:
    maint, task, part = await _filter_task(planner)
    for _attempt in range(2):
        with pytest.raises(PlannerError):
            await maint.complete(task["id"], ALEX, **bad)
    assert (await planner.db.row(MPARTS, part["id"]))["current_stock"] == 5
    assert await planner.db.rows(MEVENTS, {"task_id": task["id"]}) == []


async def test_concurrent_maintenance_completions_stay_consistent(planner) -> None:
    maint, task, part = await _filter_task(planner)
    await asyncio.gather(maint.complete(task["id"], ALEX), maint.complete(task["id"], SAM))
    events = await planner.db.rows(MEVENTS, {"task_id": task["id"], "kind": "completed"}, order=("number",))
    assert [event["number"] for event in events] == [1, 2]
    assert (await planner.db.row(MPARTS, part["id"]))["current_stock"] == 3


# ---------------------------------------------------------------------------
# M-2: completion and shopping dedupe are decided under the writer lock
# ---------------------------------------------------------------------------
async def test_two_people_completing_one_task_log_it_once(planner) -> None:
    chores = await plan_by_name(planner, "Daily Chores")
    task = await planner.save_task({"plan_id": chores["id"], "summary": "Feed the cat", "recurrence_mode": "calendar", "recurrence_rule": "FREQ=DAILY"}, ALEX)
    results = await asyncio.gather(planner.set_completed(task["uid"], True, ALEX), planner.set_completed(task["uid"], True, SAM))
    assert len(await planner.db.completion_history(task["uid"])) == 1
    assert len([event for event in planner.test_events if event[0] == "taskdragon_task_completed"]) == 1
    assert all(result["task"]["status"] == "completed" for result in results)
    # Undo still restores it.
    reopened = await planner.set_completed(task["uid"], False, ALEX)
    assert reopened["task"]["status"] == "needs_action"
    assert await planner.db.completion_history(task["uid"]) == []


async def test_two_people_adding_the_same_item_merge(planner) -> None:
    groceries = await plan_by_name(planner, "Groceries")
    results = await asyncio.gather(planner.add_shopping_item(groceries["id"], "2 milk", ALEX), planner.add_shopping_item(groceries["id"], "Milk", SAM))
    rows = [task for task in await planner.db.list_tasks(groceries["id"]) if task["summary"].lower() == "milk"]
    assert len(rows) == 1
    assert sorted(result["merged"] for result in results) == [False, True]


# ---------------------------------------------------------------------------
# M-3: deleting an occasion can't expose someone's hidden category
# ---------------------------------------------------------------------------
async def test_a_recipient_cannot_reveal_gifts_by_deleting_the_occasion(planner, tmp_path) -> None:
    box = SecretBox(str(tmp_path / "keys" / "hoard.key"))
    box.load()
    fetcher = GuardedFetcher()
    hoard = HoardManager(planner.db, planner, box=box, fetcher=fetcher, products=ProductLookup(fetcher), person_user=USERS.get)
    plan = await planner.create_plan({"name": "Wishlist", "archetype": "wishlist_hoard"}, ALEX)
    xmas = await hoard.save_section({"plan_id": plan["id"], "name": "Christmas 2026", "kind": "holiday"}, ALEX)
    category = await hoard.save_section({"plan_id": plan["id"], "name": "Ellie", "parent_id": xmas["id"], "gift_for_person_id": "person.ellie"}, SAM)
    await hoard.save_item({"plan_id": plan["id"], "section_id": category["id"], "title": "Surprise bicycle"}, SAM)

    with pytest.raises(PlannerError) as refused:
        await hoard.delete_section(xmas["id"], ELLIE)
    assert refused.value.code == "unauthorized"
    board = await hoard.board(plan["id"], ELLIE)
    assert [item["title"] for item in board["items"]] == []
    assert sum(entry["count"] for entry in board["hidden"]) == 1

    # Someone the category isn't hidden from can still delete the occasion.
    result = await hoard.delete_section(xmas["id"], SAM)
    assert result["categories"] == 1


# ---------------------------------------------------------------------------
# M-4: an interrupted transaction never leaves the connection inside one
# ---------------------------------------------------------------------------
async def test_a_write_cancelled_while_starting_does_not_block_later_writes(db) -> None:
    task = asyncio.ensure_future(db.set_meta("probe", 1))
    await asyncio.sleep(0)  # now waiting on BEGIN IMMEDIATE
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await db.set_meta("after", 2)
    assert await db.get_meta("after") == 2
    assert await db.get_meta("probe") is None


async def test_a_failing_statement_still_rolls_back(db) -> None:
    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.conn.execute("INSERT INTO meta (key, value) VALUES ('half', '1')")
            raise RuntimeError("boom")
    assert await db.get_meta("half") is None
    await db.set_meta("after", 3)
    assert await db.get_meta("after") == 3
