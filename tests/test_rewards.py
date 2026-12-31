"""Chore points and rewards: what earns points, who gets them, undo, the ledger, requests, and who may do what."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from conftest import plan_by_name
from taskdragon import points as pt
from taskdragon.database import POINTS, REWARDS, TaskDragonDB
from taskdragon.household_stats import household_snapshot, who_did_what
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import SYSTEM, Actor, PlannerError
from taskdragon.rewards_manager import RewardsManager

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
KIT = Actor(user_id="u-kit", user_name="Kit", person="person.kit")
TABLET = Actor(user_id="u-wall", user_name="Wall tablet")
HOUSE = ["person.alex", "person.sam", "person.kit"]
ON = {**pt.DEFAULTS, "enabled": True}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("archetype", "own", "extra", "expected"),
    [
        ("daily_chores", None, {}, 5),
        ("daily_chores", 12, {}, 12),
        ("daily_chores", 0, {}, 0),
        ("quick_list", None, {}, 0),
        ("quick_list", 3, {}, 3),
        ("projects_diy", 8, {}, 8),
        ("home_maintenance", 20, {}, 20),
        ("shopping_errands", 3, {}, 0),
        ("packing_trips", 3, {}, 0),
        ("wishlist_hoard", 3, {}, 0),
        ("daily_chores", 5, {"is_private": True}, 0),
        ("daily_chores", 5, {"is_template": True}, 0),
    ],
)
def test_what_a_task_is_worth(archetype: str, own: int | None, extra: dict, expected: int) -> None:
    assert pt.task_points({"points": own}, {"archetype": archetype, **extra}, ON) == expected


def test_checklist_items_earn_nothing() -> None:
    assert pt.task_points({"points": 5, "parent_uid": "x"}, {"archetype": "daily_chores"}, ON) == 0


def test_bonuses() -> None:
    chores = {"archetype": "daily_chores"}
    settings = {**ON, "claim_bonus": 2, "streak_bonus": 10, "streak_every": 3}

    def total(task: dict, person: str = "person.sam", streak: int = 0) -> int:
        won = pt.award(task, chores, person, settings, streak=streak)
        return won.total if won else 0

    assert total({"assigned_to": ["person.sam"]}) == 5
    assert total({"assigned_to": []}) == 7, "nobody was assigned"
    assert total({"assigned_to": ["person.sam"], "extra": {"claimed": "person.sam"}}) == 7
    assert total({"assigned_to": ["person.sam"], "extra": {"claimed": "person.kit"}}) == 5, "claimed by somebody else, then handed over"
    assert [total({"assigned_to": ["person.sam"]}, streak=n) for n in (0, 1, 2, 3, 4, 6)] == [5, 5, 5, 15, 5, 15]
    assert total({"assigned_to": [], "points": 0}, streak=3) == 0, "no bonus on something that's worth nothing"
    assert pt.award({"assigned_to": []}, chores, "person.sam", settings, streak=3).detail() == {"base": 5, "claim": 2, "streak": 10, "in_a_row": 3}
    assert pt.award({"assigned_to": ["person.sam"]}, chores, "person.sam", settings).detail() == {}
    assert pt.award({}, chores, "person.sam", pt.DEFAULTS) is None and pt.award({}, chores, None, ON) is None


def test_settings_are_checked() -> None:
    assert pt.clean_settings({"enabled": 1, "chore_points": "10", "junk": 1}, {"claim_bonus": 3, "old": 1}) == {**ON, "chore_points": 10, "claim_bonus": 3}
    for bad in ({"chore_points": -1}, {"chore_points": 1.5}, {"chore_points": True}, {"streak_every": 1}, {"claim_bonus": "x"}, {"people": ["light.kitchen"]}, {"chore_points": 5000}):
        with pytest.raises(ValueError):
            pt.clean_settings(bad, None)
    assert pt.clean_points("") is None and pt.clean_points(None) is None and pt.clean_points("0") == 0
    for bad in (-1, 10_001, "many", float("inf"), float("nan")):
        with pytest.raises(ValueError):
            pt.clean_points(bad)


def test_words_and_buttons() -> None:
    assert pt.request_message("Sam", "Movie night", 50, 1) == ("Sam would like: Movie night", "It costs 50 points, which leaves Sam 1 point.")
    assert pt.answer_message("Movie night", 50, True, 1200) == ("Yes to Movie night", "50 points used. You have 1,200 points left.")
    assert pt.answer_message("Movie night", 50, False, 70) == ("Not this time: Movie night", "You keep your 50 points and have 70 points.")
    data = pt.notification_data("ab12", "/taskdragon?rewards=1", ask=True)
    assert [a["action"] for a in data["actions"]] == ["TASKDRAGON_REWARD_OK_ab12", "TASKDRAGON_REWARD_NO_ab12"]
    assert "actions" not in pt.notification_data("ab12", "/x", ask=False)
    assert pt.parse_action("TASKDRAGON_REWARD_OK_ab12") == ("ab12", True) and pt.parse_action("TASKDRAGON_REWARD_NO_ab12") == ("ab12", False)
    assert [pt.parse_action(x) for x in (None, "", "TASKDRAGON_DONE_ab12", "TASKDRAGON_REWARD_OK_a b")] == [None] * 4


# ---------------------------------------------------------------------------
# Finished tasks
# ---------------------------------------------------------------------------
@pytest.fixture
async def rewards(planner):
    manager = RewardsManager(planner.db, planner)
    planner.rewards = manager
    planner._household = lambda: list(HOUSE)
    planner.undo_handlers.update(reward=manager.undo_delete, points_entry=manager.undo_change)
    manager.fired = []  # type: ignore[attr-defined]
    planner._fire_event_cb = lambda event, data: manager.fired.append((event, data))  # type: ignore[attr-defined]
    await manager.save_settings({"enabled": True}, ALEX)
    return manager


async def chore(planner, summary: str = "Dishes", actor: Actor = ALEX, plan: str = "Daily Chores", **fields) -> dict:
    return await planner.save_task({"plan_id": (await plan_by_name(planner, plan))["id"], "summary": summary, **fields}, actor)


async def balances(rewards: RewardsManager) -> list[int]:
    return [(await rewards.db.point_balance(person)) for person in HOUSE]


async def test_off_until_an_administrator_turns_it_on(planner) -> None:
    manager = RewardsManager(planner.db, planner)
    planner.rewards = manager
    planner._household = lambda: list(HOUSE)
    task = await chore(planner)
    assert (await planner.set_completed(task["uid"], True, SAM))["points"] is None
    assert await planner.db.rows(POINTS) == [] and await manager.sensor_data() == {}
    assert (await planner.get_board(None, SAM))["rewards"] == {"enabled": False}
    assert await manager.board(SAM) == {"enabled": False, "admin": False, "settings": None}
    with pytest.raises(PlannerError) as err:
        await manager.save_settings({"enabled": True}, SAM)
    assert err.value.code == "unauthorized"
    for call in (manager.save_reward({"title": "x", "cost": 1}, ALEX), manager.adjust("person.sam", 5, None, ALEX), manager.redeem("x", None, SAM)):
        with pytest.raises(PlannerError) as err:
            await call
        assert err.value.code == "points_off"


async def test_finishing_and_reopening(rewards, planner) -> None:
    task = await chore(planner, points=8)
    done = await planner.set_completed(task["uid"], True, SAM)
    assert (done["points"]["person"], done["points"]["points"]) == ("person.sam", 8)
    assert await balances(rewards) == [0, 8, 0]
    assert (await planner.set_completed(task["uid"], True, KIT))["points"] is None, "already done"
    assert rewards.fired[-1][1]["points"] == 8 and rewards.fired[-1][1]["person"] == "person.sam"
    await planner.set_completed(task["uid"], False, SAM)
    assert await balances(rewards) == [0, 0, 0] and await rewards.db.rows(POINTS) == []
    await planner.set_completed(task["uid"], True, KIT)
    assert await balances(rewards) == [0, 0, 8]


async def test_two_phones_at_once_earn_once(rewards, planner) -> None:
    task = await chore(planner)
    await asyncio.gather(*(planner.set_completed(task["uid"], True, who) for who in (SAM, KIT, ALEX)))
    assert sum(await balances(rewards)) == 5


async def test_deleting_a_finished_chore_keeps_the_points(rewards, planner) -> None:
    task = await chore(planner)
    await planner.set_completed(task["uid"], True, SAM)
    await planner.delete_tasks([task["uid"]])
    assert await balances(rewards) == [0, 5, 0]


async def test_who_gets_the_credit(rewards, planner) -> None:
    for_sam = await chore(planner, "Sam's room", assigned_to=["person.sam"])
    both = await chore(planner, "Garage", assigned_to=["person.sam", "person.kit"])
    anyone = await chore(planner, "Trash")
    assert (await planner.set_completed(for_sam["uid"], True, TABLET))["points"]["person"] == "person.sam", "a shared screen: the one it's assigned to"
    assert (await planner.set_completed(both["uid"], True, TABLET))["points"] is None
    assert (await planner.set_completed(anyone["uid"], True, TABLET, person="person.kit"))["points"]["person"] == "person.kit"
    history = await planner.task_history(anyone["uid"])
    assert history[0]["person_entity_id"] == "person.kit" and history[0]["user_id"] == "u-wall"
    # A parent ticks it off for a child, or does the child's chore.
    again = await chore(planner, "Bed", assigned_to=["person.kit"])
    assert (await planner.set_completed(again["uid"], True, ALEX, person="person.kit"))["points"]["person"] == "person.kit"
    helped = await chore(planner, "Laundry", assigned_to=["person.kit"])
    assert (await planner.set_completed(helped["uid"], True, ALEX))["points"]["person"] == "person.alex"
    robot = await chore(planner, "Vacuum", assigned_to=["person.kit"])
    assert (await planner.set_completed(robot["uid"], True, SYSTEM))["points"] is None, "an automation did it"
    other = await chore(planner, "Windows")
    for stranger in ("person.neighbor", "light.kitchen", "person.x; DROP"):
        with pytest.raises(PlannerError):
            await planner.set_completed(other["uid"], True, ALEX, person=stranger)
    assert (await planner.db.get_task(other["uid"]))["status"] == "needs_action"


async def test_claiming_counts_once(rewards, planner) -> None:
    await rewards.save_settings({"claim_bonus": 2}, ALEX)
    task = await chore(planner, recurrence_mode="calendar", recurrence_rule="FREQ=DAILY", due_date="2026-10-27")
    await planner.claim_task(task["uid"], "person.sam", SAM)
    won = (await planner.set_completed(task["uid"], True, SAM))["points"]
    assert won["points"] == 7 and won["claim"] == 2
    await planner.set_completed(task["uid"], False, SAM)
    assert (await planner.set_completed(task["uid"], True, SAM))["points"]["points"] == 7, "undone and done again: still claimed"
    await planner.db.update_task(task["uid"], {"status": "needs_action"})  # the next day
    assert (await planner.set_completed(task["uid"], True, SAM))["points"]["points"] == 5, "now it's simply theirs"
    given = await chore(planner, "Given", assigned_to=["person.kit"])
    await planner.claim_task(given["uid"], "person.sam", SAM)
    assert (await planner.set_completed(given["uid"], True, SAM))["points"]["points"] == 5, "it wasn't up for grabs"


async def test_streak_bonus(rewards, planner, clock) -> None:
    await rewards.save_settings({"streak_bonus": 10, "streak_every": 3}, ALEX)
    task = await chore(planner, assigned_to=["person.sam"], recurrence_mode="calendar", recurrence_rule="FREQ=DAILY", due_date="2026-10-27")
    earned = []
    for day in range(27, 31):
        clock.set_local(2026, 10, day, 12)
        await planner.process_rollover()
        earned.append((await planner.set_completed(task["uid"], True, SAM))["points"]["points"])
    assert earned == [5, 5, 15, 5]


async def test_private_lists_never_earn(rewards, planner) -> None:
    mine = await planner.create_plan({"name": "Mine", "archetype": "daily_chores", "is_private": True}, ALEX)
    task = await planner.save_task({"plan_id": mine["id"], "summary": "Secret", "points": 50}, ALEX)
    assert (await planner.set_completed(task["uid"], True, ALEX))["points"] is None
    # A list made private later: what was earned stays, but others no longer read what it was for.
    shared = await planner.create_plan({"name": "Shared", "archetype": "daily_chores"}, ALEX)
    done = await planner.save_task({"plan_id": shared["id"], "summary": "Plan the party"}, ALEX)
    await planner.set_completed(done["uid"], True, ALEX)
    await planner.update_plan(shared["id"], {"is_private": True}, ALEX)
    assert [e["title"] for e in (await rewards.board(SAM))["history"]] == [None]
    assert [e["title"] for e in (await rewards.board(ALEX))["history"]] == ["Plan the party"]


async def test_only_administrators_set_what_a_task_is_worth(rewards, planner) -> None:
    for bad in ({"points": 100}, {"points": 0}):
        with pytest.raises(PlannerError) as err:
            await chore(planner, actor=SAM, **bad)
        assert err.value.code == "unauthorized"
    shopping = await plan_by_name(planner, "Groceries")
    with pytest.raises(PlannerError):
        await planner.save_task({"plan_id": shopping["id"], "summary": "Milk", "points": 100}, SAM)
    mine = await chore(planner, "Sam's idea", actor=SAM, points=None)
    with pytest.raises(PlannerError):
        await planner.save_task({"uid": mine["uid"], "points": 100}, SAM)
    task = await chore(planner, points=8)
    saved = await planner.save_task({"uid": task["uid"], "summary": "Dishes and pans", "points": 8}, SAM)
    assert saved["summary"] == "Dishes and pans" and saved["points"] == 8, "the rest of the form can be saved"
    with pytest.raises(PlannerError):
        await planner.save_task({"uid": task["uid"], "points": None}, SAM)
    with pytest.raises(PlannerError):
        await planner.save_task({"uid": task["uid"], "points": -5}, ALEX)
    copy = await planner.clone_plan(task["plan_id"], "Copy", None, ALEX)
    assert [t["points"] for t in await planner.db.list_tasks(copy["id"]) if t["summary"] == "Dishes and pans"] == [8]


async def test_only_those_who_take_part(rewards, planner) -> None:
    await rewards.save_settings({"people": ["person.sam", "person.kit"]}, ALEX)
    task = await chore(planner)
    assert (await planner.set_completed(task["uid"], True, ALEX))["points"] is None
    assert [who["person"] for who in (await rewards.board(ALEX))["people"]] == ["person.sam", "person.kit"]
    with pytest.raises(PlannerError):
        await rewards.adjust("person.alex", 5, None, ALEX)


async def test_maintenance_earns_what_it_was_given(rewards, planner) -> None:
    maintenance = MaintenanceManager(planner.db, planner)
    await maintenance.async_load()
    home = await plan_by_name(planner, "Home Maintenance")
    furnace = await maintenance.save_object({"plan_id": home["id"], "name": "Furnace"}, ALEX)
    filter_task = await maintenance.save_task({"object_id": furnace["id"], "name": "Replace filter", "interval_value": 1, "interval_unit": "months", "points": 20}, ALEX)
    plain = await maintenance.save_task({"object_id": furnace["id"], "name": "Look at it", "interval_value": 1, "interval_unit": "months"}, ALEX)
    with pytest.raises(PlannerError) as err:
        await maintenance.save_task({"id": filter_task["id"], "points": 500}, SAM)
    assert err.value.code == "unauthorized"
    await maintenance.save_task({"id": filter_task["id"], "points": 20, "notes": "16x25"}, SAM)
    shown = {t["name"]: t["points"] for t in (await maintenance.board(home["id"], ALEX))["tasks"]}
    assert shown == {"Replace filter": 20, "Look at it": None}, "the editor sends back what it was given: without this a save wipes the number"
    done = await maintenance.complete(filter_task["id"], ALEX, performed_by="person.sam")
    assert done["points"]["points"] == 20 and await balances(rewards) == [0, 20, 0]
    assert (await rewards.board(SAM))["history"][0]["title"] == "Furnace: Replace filter"
    assert (await maintenance.complete(plain["id"], SAM))["points"] is None
    await maintenance._undo_completion(done["undo"], ALEX)
    assert await balances(rewards) == [0, 0, 0]
    # On a shared screen it counts for the one it's assigned to; nobody assigned, nobody credited.
    assert (await maintenance.complete(filter_task["id"], TABLET))["points"] is None
    await maintenance.save_task({"id": filter_task["id"], "assigned_to": "person.kit"}, ALEX)
    shared = await maintenance.complete(filter_task["id"], TABLET)
    assert shared["points"]["person"] == "person.kit" and shared["event"]["person_entity_id"] == "person.kit"
    assert (await maintenance.complete(filter_task["id"], SYSTEM))["points"] is None, "an automation did it"


# ---------------------------------------------------------------------------
# Rewards and the ledger
# ---------------------------------------------------------------------------
async def give(rewards: RewardsManager, person: str, points: int) -> None:
    await rewards.adjust(person, points, "Start", ALEX)


async def reward(rewards: RewardsManager, title: str = "Movie night", cost: int = 50, **fields) -> dict:
    return await rewards.save_reward({"title": title, "cost": cost, **fields}, ALEX)


async def test_asking_holds_the_points_until_the_answer(rewards) -> None:
    asked: list = []
    answered: list = []
    rewards.on_request = lambda entry, left: asked.append((entry["title"], left))
    rewards.on_answer = lambda entry, left: answered.append((entry["status"], left))
    movie = await reward(rewards)
    await give(rewards, "person.sam", 70)
    result = await rewards.redeem(movie["id"], None, SAM)
    assert result["granted"] is False and result["points"] == 20 and asked == [("Movie night", 20)]
    assert rewards.fired[-1][0] == "taskdragon_reward_requested"
    with pytest.raises(PlannerError) as err:
        await rewards.redeem(movie["id"], None, SAM)
    assert err.value.code == "not_enough" and "30 points short" in str(err.value)
    board = await rewards.board(ALEX)
    assert [r["title"] for r in board["requests"]] == ["Movie night"] and (await rewards.summary(ALEX))["waiting"] == 1
    assert (await rewards.summary(SAM))["waiting"] == 0
    with pytest.raises(PlannerError) as err:
        await rewards.decide(result["entry"]["id"], True, SAM)
    assert err.value.code == "unauthorized"
    await rewards.decide(result["entry"]["id"], True, ALEX)
    event, data = rewards.fired[-1]
    assert event == "taskdragon_reward_redeemed"
    assert data == {"entry_id": result["entry"]["id"], "reward_id": movie["id"], "title": "Movie night", "cost": 50, "person": "person.sam", "points_left": 20, "approved_by": "person.alex"}
    assert answered == [("approved", 20)]
    with pytest.raises(PlannerError) as err:
        await rewards.decide(result["entry"]["id"], False, ALEX)
    assert err.value.code == "conflict"


async def test_a_no_gives_the_points_back(rewards, planner) -> None:
    movie = await reward(rewards)
    await give(rewards, "person.sam", 50)
    entry = (await rewards.redeem(movie["id"], None, SAM))["entry"]
    payload = await rewards.decide(entry["id"], False, ALEX)
    assert await balances(rewards) == [0, 50, 0]
    token = planner.stash_undo("points_entry", payload, ALEX)
    await planner.undo(token, ALEX)
    assert (await rewards.board(ALEX))["requests"][0]["id"] == entry["id"] and await balances(rewards) == [0, 0, 0]


async def test_points_cannot_be_spent_twice(rewards) -> None:
    movie = await reward(rewards)
    await give(rewards, "person.sam", 50)
    results = await asyncio.gather(*(rewards.redeem(movie["id"], None, SAM) for _ in range(3)), return_exceptions=True)
    assert sum(isinstance(x, PlannerError) and x.code == "not_enough" for x in results) == 2 and await balances(rewards) == [0, 0, 0]
    # Cancel, ask for something else, then undo the cancelling.
    (first,) = (await rewards.board(SAM))["requests"]
    payload = await rewards.cancel(first["id"], SAM)
    await rewards.redeem(movie["id"], None, SAM)
    with pytest.raises(PlannerError) as err:
        await rewards.undo_change(payload, SAM)
    assert err.value.code == "not_enough" and await balances(rewards) == [0, 0, 0]


async def test_who_may_ask_for_whom(rewards) -> None:
    movie, sticker = await reward(rewards), await reward(rewards, "Sticker", 5, needs_approval=False)
    for person in HOUSE:
        await give(rewards, person, 200)
    with pytest.raises(PlannerError) as err:
        await rewards.redeem(movie["id"], "person.kit", SAM)
    assert err.value.code == "unauthorized"
    assert (await rewards.redeem(sticker["id"], None, SAM))["granted"] is True
    assert (await rewards.redeem(movie["id"], None, ALEX))["granted"] is True, "an administrator's own"
    assert (await rewards.redeem(movie["id"], "person.kit", ALEX))["granted"] is False
    assert (await rewards.redeem(sticker["id"], "person.kit", TABLET))["granted"] is False, "on a shared screen somebody has to look"
    assert (await rewards.redeem(sticker["id"], "person.kit", SYSTEM))["granted"] is True
    assert (await rewards.redeem(movie["id"], "person.kit", SYSTEM))["granted"] is False
    with pytest.raises(PlannerError) as err:
        await rewards.redeem(movie["id"], None, TABLET)
    assert err.value.code == "no_person"
    assert (await rewards.board(TABLET))["ask_for"] == "anyone" and (await rewards.board(SAM))["ask_for"] == "person.sam"
    for_kit = await reward(rewards, "Sleepover", 10, people=["person.kit"])
    with pytest.raises(PlannerError):
        await rewards.redeem(for_kit["id"], None, SAM)
    with pytest.raises(PlannerError):
        await rewards.redeem("gone", None, SAM)


async def test_cancelling_a_request(rewards) -> None:
    movie = await reward(rewards)
    await give(rewards, "person.sam", 60)
    entry = (await rewards.redeem(movie["id"], None, SAM))["entry"]
    with pytest.raises(PlannerError) as err:
        await rewards.cancel(entry["id"], KIT)
    assert err.value.code == "unauthorized"
    payload = await rewards.cancel(entry["id"], SAM)
    assert await balances(rewards) == [0, 60, 0]
    with pytest.raises(PlannerError):
        await rewards.cancel(entry["id"], SAM)
    await rewards.undo_change(payload, SAM)
    assert await balances(rewards) == [0, 10, 0]


async def test_giving_taking_and_striking_out(rewards, planner) -> None:
    payload = await rewards.adjust("person.sam", 10, " Helped   Grandma ", ALEX)
    assert payload["points"] == 10
    await rewards.adjust("person.sam", -4, None, ALEX)
    assert await balances(rewards) == [0, 6, 0]
    assert sorted(str(e["title"]) for e in (await rewards.board(SAM))["history"]) == ["Helped Grandma", "None"]
    for bad in (0, "lots", 1.5, 10**9):
        with pytest.raises(PlannerError):
            await rewards.adjust("person.sam", bad, None, ALEX)
    for call in (rewards.adjust("person.sam", 5, None, SAM), rewards.void(payload["id"], True, SAM), rewards.undo_change(payload, SAM)):
        with pytest.raises(PlannerError) as err:
            await call
        assert err.value.code == "unauthorized"
    struck = await rewards.void(payload["id"], True, ALEX)
    assert await balances(rewards) == [0, -4, 0]
    with pytest.raises(PlannerError):
        await rewards.void(payload["id"], True, ALEX)
    await rewards.undo_change(struck, ALEX)
    await rewards.void(payload["id"], True, ALEX)
    await rewards.void(payload["id"], False, ALEX)
    assert await balances(rewards) == [0, 6, 0]
    await rewards.undo_change(payload, ALEX)
    assert await balances(rewards) == [0, -4, 0]


async def test_struck_out_chores_and_undo(rewards, planner) -> None:
    task = await chore(planner)
    await planner.set_completed(task["uid"], True, SAM)
    (entry,) = (await rewards.board(ALEX))["history"]
    await rewards.void(entry["id"], True, ALEX)
    assert await balances(rewards) == [0, 0, 0]
    await planner.set_completed(task["uid"], False, SAM)
    assert await rewards.db.rows(POINTS) == []


async def test_managing_rewards(rewards, planner) -> None:
    movie = await reward(rewards, icon="mdi:movie-open", notes="You pick", people=["person.kit"])
    assert movie["needs_approval"] is True and movie["people"] == ["person.kit"]
    changed = await rewards.save_reward({"id": movie["id"], "cost": 60}, ALEX)
    assert changed["cost"] == 60 and changed["title"] == "Movie night" and changed["people"] == ["person.kit"]
    for bad in ({"title": " ", "cost": 5}, {"title": "x"}, {"title": "x", "cost": 0}, {"title": "x", "cost": "free"}, {"title": "x", "cost": 5, "people": ["light.a"]}, {"id": "gone", "cost": 5}):
        with pytest.raises(PlannerError):
            await rewards.save_reward(bad, ALEX)
    for call in (rewards.save_reward({"title": "x", "cost": 1}, SAM), rewards.delete_reward(movie["id"], SAM)):
        with pytest.raises(PlannerError) as err:
            await call
        assert err.value.code == "unauthorized"
    await give(rewards, "person.kit", 60)
    entry = (await rewards.redeem(movie["id"], None, KIT))["entry"]
    token = planner.stash_undo("reward", await rewards.delete_reward(movie["id"], ALEX), ALEX)
    await rewards.decide(entry["id"], True, ALEX)  # still answerable
    assert {e["title"]: e["status"] for e in (await rewards.board(ALEX))["history"]} == {"Movie night": "approved", "Start": "done"}
    await planner.undo(token, ALEX)
    assert [r["id"] for r in (await rewards.board(ALEX))["rewards"]] == [movie["id"]]


async def test_history_pages_and_people(rewards) -> None:
    for number in range(1, 6):
        await rewards.adjust("person.sam" if number % 2 else "person.kit", number, None, ALEX)
    page = await rewards.board(SAM, limit=2)
    assert len(page["history"]) == 2 and page["more"]
    sams = await rewards.board(SAM, person="person.sam")
    assert sorted(e["points"] for e in sams["history"]) == [1, 3, 5] and not sams["more"]


async def test_numbers_for_sensors_and_who_did_what(rewards, planner, db) -> None:
    movie = await reward(rewards, cost=3)
    task = await chore(planner, "Dishes", estimated_minutes=10)
    await planner.set_completed(task["uid"], True, ALEX, person="person.sam")
    await give(rewards, "person.sam", 10)
    await rewards.redeem(movie["id"], None, SAM)
    snapshot = await household_snapshot(db, planner, MaintenanceManager(db, planner), HOUSE)
    assert snapshot["points"] == {"person.alex": {"points": 0, "recent": 0, "waiting": 0}, "person.sam": {"points": 12, "recent": 5, "waiting": 1}, "person.kit": {"points": 0, "recent": 0, "waiting": 0}}
    today = planner.today()
    summary = await who_did_what(db, planner, today, today, household=HOUSE, user_people={"u-alex": "person.alex", "u-sam": "person.sam"})
    by_person = {who["person"]: who for who in summary["people"]}
    assert by_person["person.sam"]["points"] == 5 and by_person["person.sam"]["name"] is None, "not Alex's name, who ticked it off"
    assert summary["even"] == 0.3
    await rewards.save_settings({"enabled": False}, ALEX)
    summary = await who_did_what(db, planner, today, today, household=HOUSE, user_people={})
    assert {who["points"] for who in summary["people"]} == {None}
    assert (await household_snapshot(db, planner, MaintenanceManager(db, planner), HOUSE))["points"] == {}


async def test_open_cards_are_told(rewards, planner) -> None:
    told: list = []
    planner._notify_cb = told.append
    movie = await reward(rewards)
    await give(rewards, "person.sam", 50)
    entry = (await rewards.redeem(movie["id"], None, SAM))["entry"]
    await rewards.decide(entry["id"], True, ALEX)
    chores = await plan_by_name(planner, "Daily Chores")
    assert told == [{chores["id"]}] * 4


async def test_an_older_database_gets_points(tmp_path) -> None:
    path = str(tmp_path / "old.db")
    fresh = TaskDragonDB(path)
    await fresh.async_open()
    plan = await fresh.create_plan({"name": "Chores", "archetype": "daily_chores"})
    await fresh.create_task({"plan_id": plan["id"], "summary": "Dishes"})
    await fresh.async_close()
    conn = sqlite3.connect(path)
    for table in ("rewards", "point_entries"):
        conn.execute(f"DROP TABLE {table}")
    for table in ("tasks", "maint_tasks"):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN points")
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()
    db = TaskDragonDB(path)
    await db.async_open()
    try:
        assert await db.schema_version() == 12 and [t["points"] for t in await db.list_tasks()] == [None]
        assert await db.rows(REWARDS) == [] and (await db.counts())["point_entries"] == 0
    finally:
        await db.async_close()


