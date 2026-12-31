"""Brain dump parsing (rules engine and LLM output validation)."""

from __future__ import annotations

from datetime import datetime

import pytest
from conftest import TZ
from taskdragon.brain_dump import (
    BrainDumpContext,
    async_parse,
    build_prompt,
    extract_json,
    extract_when,
    normalize_llm_actions,
    parse_with_rules,
    split_clauses,
    split_items,
)

PLANS = [
    {"id": "chores", "name": "Daily Chores", "archetype": "daily_chores", "settings": {"role": "chores"}},
    {"id": "groc", "name": "Groceries", "archetype": "shopping_errands", "settings": {"role": "groceries"}},
    {"id": "hw", "name": "Hardware", "archetype": "shopping_errands", "settings": {"role": "hardware"}},
    {"id": "proj", "name": "Projects", "archetype": "projects_diy", "settings": {}},
    {"id": "maint", "name": "Home Maintenance", "archetype": "home_maintenance", "settings": {}},
]
PEOPLE = [{"entity_id": "person.alex", "name": "Alex"}, {"entity_id": "person.sam", "name": "Sam Smith"}]


@pytest.fixture
def ctx() -> BrainDumpContext:
    # Tuesday 2026-10-27 at 21:00
    return BrainDumpContext(now=datetime(2026, 10, 27, 21, 0, tzinfo=TZ), plans=PLANS, people=PEOPLE, speaker="person.alex")


def test_spec_example(ctx: BrainDumpContext) -> None:
    actions = parse_with_rules(
        "Remind me to pick up 2x4s at Menards on Saturday morning and add garlic powder to the grocery list", ctx
    )
    assert actions == [
        {
            "type": "task",
            "summary": "Pick up 2x4s at Menards",
            "plan_id": "proj",
            "due_date": "2026-10-31",
            "due_time": None,
            "time_of_day_bucket": "morning",
            "context_tags": ["Errand"],
            "assigned_to": ["person.alex"],
            "priority": "none",
            "estimated_minutes": None,
        },
        {"type": "shopping", "name": "Garlic powder", "quantity": None, "category": "Spices/Pantry", "plan_id": "groc"},
    ]


def test_split_clauses_keeps_items_together() -> None:
    assert split_clauses("buy milk and eggs and call mom") == ["buy milk and eggs", "call mom"]
    assert split_clauses("clean the garage; mow the lawn") == ["clean the garage", "mow the lawn"]
    assert split_clauses("water plants, then feed the cat") == ["water plants", "feed the cat"]


def test_split_items_respects_compounds() -> None:
    assert split_items("milk, eggs and salt and pepper") == ["milk", "eggs", "salt and pepper"]
    assert split_items("some bananas & the bread") == ["bananas", "bread"]


def test_multiple_items_and_quantities(ctx: BrainDumpContext) -> None:
    actions = parse_with_rules("add 2 lbs ground beef, milk and 3 cans of tomatoes to the shopping list", ctx)
    assert [(a["name"], a["quantity"], a["category"]) for a in actions] == [
        ("Ground beef", "2 lbs", "Meat"),
        ("Milk", None, "Dairy"),
        ("Tomatoes", "3 cans", "Spices/Pantry"),
    ]


def test_were_out_of_goes_to_groceries(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("we're out of paper towels", ctx)
    assert action["type"] == "shopping" and action["plan_id"] == "groc"


def test_hardware_items_go_to_hardware_list(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("add deck screws to the hardware list", ctx)
    assert action["plan_id"] == "hw" and action["category"] == "Hardware"


def test_assignment_by_name_and_time(ctx: BrainDumpContext) -> None:
    actions = parse_with_rules("ask Sam to mow the lawn tomorrow afternoon and call the dentist at 3pm", ctx)
    mow, call = actions
    assert mow["summary"] == "Mow the lawn"
    assert mow["assigned_to"] == ["person.sam"]
    assert mow["due_date"] == "2026-10-28" and mow["time_of_day_bucket"] == "afternoon"
    assert mow["context_tags"] == ["Garage/Yard"]
    assert call["due_time"] == "15:00" and call["summary"] == "Call the dentist"


def test_maintenance_routing_priority_and_estimate(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("change the furnace filter next week, urgent, 15 min", ctx)
    assert action["plan_id"] == "maint"
    assert action["priority"] == "urgent"
    assert action["estimated_minutes"] == 15
    assert action["due_date"] == "2026-11-02"


@pytest.mark.parametrize(
    ("phrase", "due", "bucket"),
    [
        ("do it tonight", "2026-10-27", "evening"),
        ("do it this weekend", "2026-10-31", None),
        ("do it in 3 days", "2026-10-30", None),
        ("do it on 11/5", "2026-11-05", None),
        ("do it on Nov 12th", "2026-11-12", None),
        ("do it on Tuesday", "2026-11-03", None),
        ("do it next Friday", "2026-11-06", None),
    ],
)
def test_extract_when(phrase: str, due: str, bucket: str | None) -> None:
    text, info = extract_when(phrase, datetime(2026, 10, 27, tzinfo=TZ).date())
    assert text == "do it"
    assert info.due_date.isoformat() == due
    assert info.bucket == bucket


@pytest.fixture
def home(ctx: BrainDumpContext) -> BrainDumpContext:
    ctx.plans = [
        *PLANS,
        {"id": "wish", "name": "Wishlist & Gifts", "archetype": "wishlist_hoard", "settings": {}},
        {"id": "pantry", "name": "Pantry & Spices", "archetype": "pantry_spices", "settings": {}},
    ]
    return ctx


def _tasks(text: str, ctx: BrainDumpContext) -> list[tuple]:
    return [(a["summary"], a["due_date"], a["due_time"]) for a in parse_with_rules(text, ctx) if a["type"] == "task"]


def _items(text: str, ctx: BrainDumpContext) -> list[str]:
    actions = parse_with_rules(text, ctx)
    assert {a["type"] for a in actions} == {"shopping"}, actions
    return [a["name"] for a in actions]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Add dentist appointment tomorrow at 3", ("Dentist appointment", "2026-10-28", "15:00")),
        ("add oil change on Friday", ("Oil change", "2026-10-30", None)),
        ("Call mom tomorrow 7pm", ("Call mom", "2026-10-28", "19:00")),
        ("Call the dentist at 9 a.m. tomorrow", ("Call the dentist", "2026-10-28", "09:00")),
        ("dinner with Bob Sat at 6", ("Dinner with Bob", "2026-10-31", "18:00")),
        ("remind me in 30 minutes to check the oven", ("Check the oven", "2026-10-27", "21:30")),
        ("remind me in 4 hours to lock up", ("Lock up", "2026-10-28", "01:00")),
        ("clean the vents in 4 months", ("Clean the vents", "2027-02-27", None)),
        ("Remind me tomorrow to call mom", ("Call mom", "2026-10-28", None)),
        ("appointment 11/5/26 at 10:15", ("Appointment", "2026-11-05", "10:15")),
        ("Anniversary May 5, 2028", ("Anniversary", "2028-05-05", None)),
    ],
)
def test_dates_and_times_are_kept(text: str, expected: tuple, ctx: BrainDumpContext) -> None:
    assert _tasks(text, ctx) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "Declutter 2 closets", "Marinate 2 steaks", "Separate 3 bins", "Make 1/2 batch of cookies", "Clean the sun room",
        "Replace the night light", "Look at 2 houses", "March 3 miles", "Read John 3:16", "Submit the form by 2/30",
        "Prep for tomorrow's party", "Pack the weekend bag", 'Cut 3/4" plywood', "Take pills every 4 hours", "Write the weekly report",
    ],
)
def test_words_that_only_look_like_dates_stay(text: str, ctx: BrainDumpContext) -> None:
    assert _tasks(text, ctx) == [(text, None, None)]


def test_february_29_waits_for_a_leap_year() -> None:
    leap = BrainDumpContext(now=datetime(2028, 3, 5, 10, tzinfo=TZ), plans=PLANS)
    assert _tasks("pay taxes on 2/29", leap) == [("Pay taxes", "2032-02-29", None)]
    assert _tasks("pay taxes on Feb 29", leap) == [("Pay taxes", "2032-02-29", None)]


def test_one_list_is_not_split_into_chores(ctx: BrainDumpContext) -> None:
    assert _items("Buy milk and water", ctx) == ["Milk", "Water"]
    assert _items("Buy rollers and paint", ctx) == ["Rollers", "Paint"]
    assert _items("we need bread, milk, and paint brushes", ctx) == ["Bread", "Milk", "Paint brushes"]
    assert _items("buy M&Ms, eggs & half & half", ctx) == ["M&Ms", "Eggs", "Half & half"]
    assert _items("Add 1/2 gallon of milk", ctx) == ["Milk"]
    # Still two things when the second is something to do.
    assert split_clauses("buy milk and water the plants") == ["buy milk", "water the plants"]
    assert split_clauses("pick up the toys and vacuum") == ["pick up the toys", "vacuum"]


def test_full_stops_inside_a_sentence(ctx: BrainDumpContext) -> None:
    assert _tasks("Call Dr. Smith tomorrow", ctx) == [("Call Dr. Smith", "2026-10-28", None)]
    assert split_clauses("Buy 2 lbs. of beef. Call mom") == ["Buy 2 lbs of beef", "Call mom"]
    assert split_clauses("Call at 9 a.m. Buy milk") == ["Call at 9 am", "Buy milk"]


@pytest.mark.parametrize("text", ["Remind Sam to take out the trash", "ask sam to take out the trash", "Please tell Sam Smith to take out the trash", "Have Sam take out the trash"])
def test_assigning_works_in_any_case(text: str, ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules(text, ctx)
    assert (action["summary"], action["assigned_to"]) == ("Take out the trash", ["person.sam"])


def test_get_someone_something_is_not_an_assignment(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("Get Sam a birthday gift", ctx)
    assert (action["summary"], action["assigned_to"]) == ("Get Sam a birthday gift", [])


def test_curly_apostrophes(ctx: BrainDumpContext) -> None:
    assert _items("we\u2019re out of milk", ctx) == ["Milk"]
    assert _tasks("don\u2019t forget to call mom", ctx) == [("Call mom", None, None)]


@pytest.mark.parametrize(
    ("text", "summary", "minutes"),
    [
        ("clean the garage takes 1.5 hours", "Clean the garage", 90),
        ("clean the garage 1 hour 30 minutes", "Clean the garage", 90),
        ("clean the garage 1h30m", "Clean the garage", 90),
        ("clean the garage 1 1/2 hours", "Clean the garage", 90),
        ("clean the garage for an hour and a half", "Clean the garage", 90),
        ("practice piano for 45 minutes", "Practice piano", 45),
        ("it takes 2 hours to clean the oven", "Clean the oven", 120),
    ],
)
def test_time_estimates(text: str, summary: str, minutes: int, ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules(text, ctx)
    assert (action["summary"], action["estimated_minutes"]) == (summary, minutes)


@pytest.mark.parametrize(
    ("text", "summary", "rule", "due"),
    [
        ("take out the trash every Tuesday", "Take out the trash", "FREQ=WEEKLY;BYDAY=TU", "2026-10-27"),
        ("water plants every Mon, Wed and Fri", "Water plants", "FREQ=WEEKLY;BYDAY=MO,WE,FR", "2026-10-28"),
        ("yoga on Tuesdays and Thursdays at 6pm", "Yoga", "FREQ=WEEKLY;BYDAY=TU,TH", "2026-10-29"),  # 6 PM has gone by
        ("Date night every other Friday", "Date night", "FREQ=WEEKLY;INTERVAL=2;BYDAY=FR", "2026-10-30"),
        ("feed the cat every day at 8am", "Feed the cat", "FREQ=DAILY", "2026-10-28"),
        ("take vitamins daily", "Take vitamins", "FREQ=DAILY", "2026-10-27"),
        ("pay rent on the 1st of every month", "Pay rent", "FREQ=MONTHLY;BYMONTHDAY=1", "2026-11-01"),
        ("buy milk every Friday", "Buy milk", "FREQ=WEEKLY;BYDAY=FR", "2026-10-30"),
        ("change the furnace filter every 3 months", "Change the furnace filter", "FREQ=MONTHLY;INTERVAL=3", None),
    ],
)
def test_repeats(text: str, summary: str, rule: str, due: str | None, ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules(text, ctx)
    assert (action["summary"], action["recurrence_rule"], action["due_date"]) == (summary, rule, due)


@pytest.mark.parametrize(
    ("text", "names", "plan"),
    [
        ("add milk to groceries", ["Milk"], "groc"),
        ("Add milk, eggs and bread to Groceries", ["Milk", "Eggs", "Bread"], "groc"),
        ("add milk and bread to the groceries tomorrow", ["Milk", "Bread"], "groc"),
        ("put milk on the shopping list", ["Milk"], "groc"),
        ("add nails and glue to hardware", ["Nails", "Glue"], "hw"),
    ],
)
def test_list_named_without_the_word_list(ctx: BrainDumpContext, text: str, names: list[str], plan: str) -> None:
    actions = parse_with_rules(text, ctx)
    assert [(a["type"], a["name"], a["plan_id"]) for a in actions] == [("shopping", name, plan) for name in names]


def test_readme_example(ctx: BrainDumpContext) -> None:
    call, milk = parse_with_rules("call the dentist tomorrow and add milk to groceries", ctx)
    assert (call["type"], call["summary"], call["due_date"]) == ("task", "Call the dentist", "2026-10-28")
    assert (milk["type"], milk["name"], milk["plan_id"]) == ("shopping", "Milk", "groc")


def test_shopping_with_a_day(ctx: BrainDumpContext) -> None:
    [flowers] = parse_with_rules("buy flowers tomorrow", ctx)
    assert (flowers["name"], flowers["due_date"]) == ("Flowers", "2026-10-28")
    [milk] = parse_with_rules("add milk to the grocery list tomorrow", ctx)
    assert (milk["name"], milk["due_date"]) == ("Milk", "2026-10-28")
    [plywood] = parse_with_rules("buy plywood 3/4", ctx)
    assert "due_date" not in plywood


def test_wishlist_and_pantry_by_name(home: BrainDumpContext) -> None:
    wish = {"type": "wishlist", "name": "4k monitor", "plan_id": "wish"}
    assert parse_with_rules("add 4k monitor to my wish list", home) == [wish]
    assert parse_with_rules("add 4k monitor to my wishlist", home) == [wish]
    assert parse_with_rules("add rice to the pantry list", home) == [{"type": "pantry", "name": "Rice", "plan_id": "pantry"}]
    assert _tasks("put the cans in the pantry", home) == [("Put the cans in the pantry", None, None)]
    reply = {"actions": [{"type": "task", "summary": "4k monitor", "plan_id": "wish"}, {"type": "task", "summary": "Trash", "plan_id": "chores", "recurrence_rule": "FREQ=WEEKLY;BYDAY=TU"}, {"type": "task", "summary": "Bad", "plan_id": "chores", "recurrence_rule": "FREQ=SECONDLY"}]}
    first, second, third = normalize_llm_actions(reply, home)
    assert first == wish and second["recurrence_rule"] == "FREQ=WEEKLY;BYDAY=TU" and "recurrence_rule" not in third


def test_bare_add_is_shopping(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("add bananas", ctx)
    assert action == {"type": "shopping", "name": "Bananas", "quantity": None, "category": "Produce", "plan_id": "groc"}


def test_add_to_named_task_plan_creates_task(ctx: BrainDumpContext) -> None:
    [action] = parse_with_rules("add vacuum the stairs to the daily chores list", ctx)
    assert action["type"] == "task" and action["plan_id"] == "chores" and action["summary"] == "Vacuum the stairs"


def test_llm_output_is_validated_and_repaired(ctx: BrainDumpContext) -> None:
    reply = """Sure! ```json
    {"actions": [
      {"type": "task", "summary": "pick up 2x4s", "plan_id": "made-up", "due_date": "2026-10-31",
       "time_of_day_bucket": "morning", "context_tags": ["Errand", "Bogus"], "assigned_to": ["person.alex", "person.ghost"],
       "priority": "critical", "estimated_minutes": "30"},
      {"type": "shopping", "name": "garlic powder", "plan_id": "chores"},
      {"type": "unknown"}
    ]}
    ```"""
    actions = normalize_llm_actions(extract_json(reply), ctx)
    task, item = actions
    assert task["plan_id"] == "proj"  # invented id rerouted
    assert task["context_tags"] == ["Errand"]
    assert task["assigned_to"] == ["person.alex"]
    assert task["priority"] == "none"
    assert task["estimated_minutes"] == 30
    assert item["plan_id"] == "groc" and item["category"] == "Spices/Pantry"


def test_prompt_mentions_plans_people_and_date(ctx: BrainDumpContext) -> None:
    prompt = build_prompt("hello", ctx)
    assert "id=groc" in prompt and "person.sam" in prompt and "2026-10-27 (Tuesday)" in prompt


class FakeServices:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls: list[tuple] = []

    async def async_call(self, domain, service, data, blocking=False, return_response=False):
        self.calls.append((domain, service, data))
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"response": {"speech": {"plain": {"speech": self.reply}}}}


class FakeHass:
    def __init__(self, reply: str | Exception) -> None:
        self.services = FakeServices(reply)


async def test_async_parse_uses_llm_when_configured(ctx: BrainDumpContext) -> None:
    hass = FakeHass('{"actions": [{"type": "shopping", "name": "Milk"}]}')
    actions, engine = await async_parse(hass, "milk please", ctx, "conversation.ollama")
    assert engine == "llm"
    assert actions[0]["name"] == "Milk"
    assert hass.services.calls[0][:2] == ("conversation", "process")
    assert hass.services.calls[0][2]["agent_id"] == "conversation.ollama"


async def test_async_parse_falls_back_on_bad_llm_reply(ctx: BrainDumpContext) -> None:
    for reply in ("I'm sorry, I can't help with that.", RuntimeError("agent offline")):
        actions, engine = await async_parse(FakeHass(reply), "add bananas", ctx, "conversation.ollama")
        assert engine == "rules"
        assert actions[0]["name"] == "Bananas"


async def test_async_parse_without_agent_uses_rules(ctx: BrainDumpContext) -> None:
    hass = FakeHass("unused")
    actions, engine = await async_parse(hass, "add bananas", ctx, None)
    assert engine == "rules" and hass.services.calls == []
    assert actions[0]["name"] == "Bananas"
