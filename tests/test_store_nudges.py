"""Store-arrival nudges: which lists have a store, who arrived, quiet times and the notification."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import TZ, plan_by_name

from taskdragon import store_nudges as s
from taskdragon.planner import Actor, PlannerError
from taskdragon.reminders import parse_action

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)


def test_stores_are_zones() -> None:
    assert s.clean_zone("") is None and s.clean_zone(None) is None
    assert s.clean_zone(" zone.costco_2 ") == "zone.costco_2"
    for bad in ("costco", "zone.", "zone.Cost-co", "person.alex", "zone.a;b", "zone.a.b"):
        with pytest.raises(ValueError):
            s.clean_zone(bad)


def test_only_live_shopping_lists_have_a_zone() -> None:
    plan = {"archetype": "shopping_errands", "archived": False, "is_template": False, "settings": {"zone_entity_id": "zone.costco"}}
    assert s.plan_zone(plan) == "zone.costco"
    for change in ({"archetype": "quick_list"}, {"archived": True}, {"is_template": True}, {"settings": {}}, {"settings": None}):
        assert s.plan_zone({**plan, **change}) is None


def test_arrivals_are_the_people_who_were_not_there_before() -> None:
    assert s.arrivals([], ["person.sam"]) == ["person.sam"]
    assert s.arrivals(["person.sam"], ["person.sam", "person.alex"]) == ["person.alex"]
    assert s.arrivals(["person.sam"], []) == [], "leaving isn't arriving"
    assert s.arrivals(None, None) == []


def test_quiet_times_are_per_person_and_store() -> None:
    quiet = s.quieted({}, "person.sam", "zone.costco", NOW + s.COOLDOWN, NOW)
    assert s.is_quiet(quiet, "person.sam", "zone.costco", NOW + timedelta(minutes=119))
    assert not s.is_quiet(quiet, "person.sam", "zone.costco", NOW + timedelta(minutes=120))
    assert not s.is_quiet(quiet, "person.alex", "zone.costco", NOW)
    assert not s.is_quiet(quiet, "person.sam", "zone.target", NOW)


def test_a_quiet_time_is_never_shortened_and_old_ones_are_dropped() -> None:
    quiet = s.quieted({}, "person.sam", "zone.costco", NOW + timedelta(hours=9), NOW)
    quiet = s.quieted(quiet, "person.sam", "zone.costco", NOW + timedelta(hours=2), NOW)
    assert s.is_quiet(quiet, "person.sam", "zone.costco", NOW + timedelta(hours=8))
    later = NOW + timedelta(hours=10)
    assert list(s.quieted({**quiet, "junk": "never"}, "person.alex", "zone.target", later + s.COOLDOWN, later)) == ["person.alex|zone.target"]


def test_not_today_lasts_until_midnight() -> None:
    assert s.end_of_day(datetime(2026, 12, 10, 12, 0, tzinfo=TZ)) == datetime(2026, 12, 11, 0, 0, tzinfo=TZ)
    assert s.end_of_day(datetime(2026, 12, 31, 23, 59, tzinfo=TZ)) == datetime(2027, 1, 1, 0, 0, tzinfo=TZ)


def test_the_notification_names_a_few_items_in_aisle_order() -> None:
    milk = {"summary": "Milk", "quantity": "1 gal", "category": "Dairy"}
    bananas = {"summary": "Bananas", "quantity": None, "category": "Produce"}
    screws = {"summary": "Deck screws", "quantity": "", "category": "Hardware"}
    odd = {"summary": "Batteries", "category": None}
    assert s.nudge_text("Costco", [("Groceries", [milk])]) == ("Costco: 1 thing to get", "Groceries: Milk (1 gal)")
    title, message = s.nudge_text("Walmart", [("Groceries", [odd, milk, bananas]), ("Hardware", [screws])])
    assert title == "Walmart: 4 things to get"
    assert message == "Groceries: Bananas, Milk (1 gal), Batteries\nHardware: Deck screws"
    many = [{"summary": f"Item {n}", "category": "Other"} for n in range(9)]
    assert s.nudge_text("Costco", [("Groceries", many)])[1].endswith("Item 5 and 3 more")
    long = s.nudge_text("Costco", [("Groceries", [{"summary": "x" * 400}])])[1]
    assert len(long) < 100 and long.endswith("…")


def test_the_not_today_button_round_trips() -> None:
    data = s.nudge_data("zone.costco", "/taskdragon?plan=abc", mute_button=True)
    assert data["tag"] == "taskdragon-store-costco" and data["url"] == data["clickAction"] == "/taskdragon?plan=abc"
    action = data["actions"][0]["action"]
    assert s.parse_mute(action) == "zone.costco"
    assert parse_action(action) is None, "not mistaken for a reminder's button"
    assert "actions" not in s.nudge_data("zone.costco", "/x", mute_button=False)
    for other in (None, "", "TASKDRAGON_DONE_abc", "TASKDRAGON_STORE_MUTE_", "TASKDRAGON_STORE_MUTE_../x"):
        assert s.parse_mute(other) is None


async def test_a_shopping_list_can_be_given_a_store(planner) -> None:
    groceries = await plan_by_name(planner, "Groceries")
    saved = await planner.update_plan(groceries["id"], {"settings": {"zone_entity_id": "zone.costco"}}, SAM)
    assert saved["settings"]["zone_entity_id"] == "zone.costco", "anyone in the household can set it"
    assert saved["settings"]["role"] == "groceries", "other settings stay"
    copy = await planner.clone_plan(groceries["id"], "Party", actor=ALEX)
    assert "zone_entity_id" not in (copy.get("settings") or {}), "a copy doesn't nudge too"
    cleared = await planner.update_plan(groceries["id"], {"settings": {"zone_entity_id": None}}, SAM)
    assert "zone_entity_id" not in cleared["settings"]


async def test_bad_stores_are_refused(planner) -> None:
    groceries = await plan_by_name(planner, "Groceries")
    with pytest.raises(PlannerError):
        await planner.update_plan(groceries["id"], {"settings": {"zone_entity_id": "person.sam"}}, ALEX)
    chores = await plan_by_name(planner, "Daily Chores")
    with pytest.raises(PlannerError):
        await planner.update_plan(chores["id"], {"settings": {"zone_entity_id": "zone.costco"}}, ALEX)
    with pytest.raises(PlannerError):
        await planner.create_plan({"name": "X", "archetype": "quick_list", "settings": {"zone_entity_id": "zone.costco"}}, ALEX)
    made = await planner.create_plan({"name": "Hardware run", "archetype": "shopping_errands", "settings": {"zone_entity_id": "zone.lowes"}}, ALEX)
    assert made["settings"] == {"zone_entity_id": "zone.lowes"}
