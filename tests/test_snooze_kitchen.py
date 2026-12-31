"""Context-snooze rule evaluation and Mealie prep-timeline rules."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import TZ

from taskdragon.kitchen import (
    build_prep_steps,
    discover_rules,
    find_meat,
    ingredient_lines,
    leftover_summary,
    parse_configured_rules,
    recipe_minutes,
)
from taskdragon.mealie_client import item_hash, item_text
from taskdragon.snooze import (
    StateView,
    caught_up_on_startup,
    entity_condition_met,
    entity_condition_reached,
    everyone_home,
    person_arrived,
    validate_rule,
    weekend_dry_should_wake,
)

ARMED = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Snooze rules
# ---------------------------------------------------------------------------
def test_person_arrived_requires_a_transition() -> None:
    assert person_arrived("not_home", "home")
    assert person_arrived("work", "home")
    assert not person_arrived("home", "home")
    assert not person_arrived("home", "not_home")


def test_everyone_home() -> None:
    assert everyone_home({"person.a": "home", "person.b": "home"}, ["person.a", "person.b"])
    assert not everyone_home({"person.a": "home", "person.b": "work"}, ["person.a", "person.b"])
    assert not everyone_home({}, [])


@pytest.mark.parametrize(
    ("state", "config", "met"),
    [
        ("on", {"state": "on"}, True),
        ("ON", {"state": "on"}, True),
        ("off", {"state": "on"}, False),
        ("61.5", {"above": 60}, True),
        ("59", {"above": 60}, False),
        ("50", {"above": 40, "below": 60}, True),
        ("abc", {"below": 60}, False),
        ("unavailable", {"state": "unavailable"}, False),
    ],
)
def test_entity_condition_met(state: str, config: dict, met: bool) -> None:
    assert entity_condition_met(state, config) is met


def test_entity_condition_reached_is_edge_triggered() -> None:
    assert entity_condition_reached("55", "65", {"above": 60})
    assert not entity_condition_reached("62", "65", {"above": 60})


def test_weekend_dry() -> None:
    saturday, monday = date(2026, 10, 31), date(2026, 11, 2)
    assert weekend_dry_should_wake(saturday, "sunny")
    assert weekend_dry_should_wake(saturday, "partlycloudy")
    assert not weekend_dry_should_wake(saturday, "rainy")
    assert not weekend_dry_should_wake(saturday, "lightning-rainy")
    assert not weekend_dry_should_wake(saturday, "snowy")
    assert not weekend_dry_should_wake(monday, "sunny")
    assert weekend_dry_should_wake(saturday, None)  # unknown forecast never strands the task


def test_validate_rule() -> None:
    assert validate_rule("entity_state", {"entity_id": "sensor.x", "below": "5"}) == {"entity_id": "sensor.x", "below": 5.0}
    with pytest.raises(ValueError):
        validate_rule("entity_state", {"entity_id": "nope", "state": "on"})
    with pytest.raises(ValueError):
        validate_rule("time", {})
    with pytest.raises(ValueError):
        validate_rule("bogus", {})


def test_startup_catch_up() -> None:
    later = ARMED + timedelta(hours=2)
    earlier = ARMED - timedelta(hours=2)
    views = {
        "person.a": StateView("home", later),
        "person.b": StateView("home", earlier),
        "binary_sensor.door": StateView("on", later),
    }
    assert caught_up_on_startup("person_home", ARMED, views, {"person": "person.a"}, [])
    assert not caught_up_on_startup("person_home", ARMED, views, {"person": "person.b"}, [])
    assert caught_up_on_startup("all_home", ARMED, views, {}, ["person.a", "person.b"])
    assert caught_up_on_startup("entity_state", ARMED, views, {"entity_id": "binary_sensor.door", "state": "on"}, [])


# ---------------------------------------------------------------------------
# Mealie prep timelines
# ---------------------------------------------------------------------------
BRISKET = {
    "name": "Smoked Brisket",
    "slug": "smoked-brisket",
    "tags": [{"name": "thaw-36h", "slug": "thaw-36h"}, {"name": "smoker-4h", "slug": "smoker-4h"}, {"name": "BBQ", "slug": "bbq"}],
    "recipeIngredient": [
        {"quantity": 12, "unit": {"name": "pound", "abbreviation": "lb"}, "food": {"name": "beef brisket"}, "note": "packer cut"},
        {"quantity": 0.25, "unit": {"name": "cup"}, "food": {"name": "kosher salt"}, "note": ""},
        {"note": "1/4 cup coarse black pepper", "display": "1/4 cup coarse black pepper"},
    ],
    "notes": [{"title": "Prep", "text": "Lead time: brine 24h"}],
    "extras": {},
}
CONFIGURED = parse_configured_rules(
    "thaw-36h => 36 | Move {meat} from freezer to fridge to thaw for {recipe}\n"
    "smoker-4h => 4 | Prep rub and fire up smoker for {recipe}\n"
    "# comment\n"
    "bad line\n"
    "pizza => 2 | Make the dough for {recipe}"
)


def test_parse_configured_rules() -> None:
    assert [(r.key, r.hours) for r in CONFIGURED] == [("thaw", 36.0), ("smoker", 4.0), ("pizza", 2.0)]


def test_discover_rules_from_tags_notes_and_keywords() -> None:
    rules = {r.key: r.hours for r in discover_rules(BRISKET, CONFIGURED)}
    assert rules == {"thaw": 36.0, "brine": 24.0, "smoker": 4.0}
    pizza = discover_rules({"name": "Friday pizza", "tags": []}, CONFIGURED)
    assert [(r.key, r.hours) for r in pizza] == [("pizza", 2.0)]


def test_extras_override_hours() -> None:
    recipe = {**BRISKET, "notes": [], "extras": {"taskdragon": "thaw 48h, rest 30m"}}
    rules = {r.key: r.hours for r in discover_rules(recipe, CONFIGURED)}
    assert rules["thaw"] == 48.0 and rules["rest"] == 0.5


def test_build_prep_steps_spec_examples() -> None:
    dinner = datetime(2026, 10, 31, 18, 0, tzinfo=TZ)
    steps = {step.key: step for step in build_prep_steps(BRISKET, dinner, CONFIGURED)}
    assert steps["thaw"].summary == "Move brisket from freezer to fridge to thaw for Smoked Brisket"
    assert steps["thaw"].due == dinner - timedelta(hours=36)
    assert steps["smoker"].summary == "Prep rub and fire up smoker for Smoked Brisket"
    assert steps["smoker"].due == datetime(2026, 10, 31, 14, 0, tzinfo=TZ)
    assert steps["brine"].summary == "Start the brine for Smoked Brisket"


def test_find_meat_and_ingredients() -> None:
    assert find_meat(BRISKET) == "brisket"
    assert find_meat({"name": "Veggie Curry", "recipeIngredient": []}) is None
    lines = ingredient_lines(BRISKET)
    assert lines[0]["text"] == "12 lb beef brisket"
    assert lines[2]["name"] == "1/4 cup coarse black pepper"


def _rules(*tags: str, **recipe) -> dict[str, float]:
    return {r.key: r.hours for r in discover_rules({"name": "Tacos", "tags": [{"name": tag, "slug": re.sub(r"[^a-z0-9]+", "-", tag.lower())} for tag in tags], **recipe}, CONFIGURED)}


def test_tags_that_describe_the_recipe_are_not_steps() -> None:
    assert _rules("Under 30 min", "Under 1 Hour", "Keeps 3 days", "30 minutes", "Weeknight 30 min", "Total 45m", "Serves 4", "Under-1h") == {}
    assert _rules("Thaw 36 hours", "marinate_12h", "Slow Cooker 8 hours", "Dry rub 12h", "Rest 30 minutes") == {
        "thaw": 36.0, "marinate": 12.0, "slow-cooker": 8.0, "dry-rub": 12.0, "rest": 0.5,
    }
    assert _rules("score-2h") == {"score": 2.0}  # a step of your own still works in the documented shape


def test_prep_note_only_counts_known_steps() -> None:
    note = {"title": "Prep", "text": "Chop the onions for 5 min, then marinate for 30 minutes and rest 10 min."}
    assert _rules(notes=[note]) == {"marinate": 0.5, "rest": 10 / 60}
    assert _rules(notes=[{"title": "Lead time", "text": "score 2h"}]) == {"score": 2.0}


@pytest.mark.parametrize(
    ("name", "foods", "meat"),
    [
        ("Pork stew", ["pork shoulder", "chicken broth", "carrots"], "pork shoulder"),
        ("Beef stew", ["low-sodium chicken broth", "chuck roast"], "chuck roast"),
        ("Weeknight stew", ["chicken stock", "pork chops"], "pork chops"),
        ("Tomato soup", ["chicken broth", "tomatoes"], None),
        ("Pad Thai", ["fish sauce", "shrimp"], "shrimp"),
        ("Chicken and sausage gumbo", ["sausage", "chicken thighs"], "chicken thighs"),
    ],
)
def test_thaw_names_the_meat(name: str, foods: list[str], meat: str | None) -> None:
    assert find_meat({"name": name, "recipeIngredient": [{"food": {"name": food}} for food in foods]}) == meat


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("1 hour 30 minutes", 90), ("1h30m", 90), ("1h 30m", 90), ("1 1/2 hours", 90), ("1½ hours", 90), ("1.5 hours", 90), ("½ hour", 30),
        ("PT1H30M", 90), ("PT90M", 90), ("PT45M0S", 45), ("P0DT1H30M", 90), ("1:30", 90), ("45", 45), ("45 min", 45), ("an hour", 60),
        ("half an hour", 30), ("1 hour and a half", 90), ("1-2 hours", 120), ("45-minute", 45), ("", None), (None, None), ("overnight", None), ("0", None),
    ],
)
def test_recipe_minutes(text: str | None, minutes: int | None) -> None:
    assert recipe_minutes(text) == minutes


def test_leftover_summary() -> None:
    assert leftover_summary("Chili", date(2026, 10, 27)) == "Eat or freeze leftover Chili (Cooked Tuesday)"


def test_mealie_item_text_and_hash() -> None:
    structured = {"quantity": 2, "unit": {"abbreviation": "lb"}, "food": {"name": "ground beef"}, "note": "", "display": ""}
    assert item_text(structured) == "2 lb ground beef"
    assert item_text({"display": "Milk (1 cup)"}) == "Milk (1 cup)"
    assert item_hash("Milk", False) == item_hash(" milk ", False) != item_hash("Milk", True)
