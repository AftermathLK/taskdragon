"""The renewal tracker: dates, costs, last days to cancel, reminders, autopay, privacy, undo, files and calendar."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta

import pytest
from conftest import TZ, plan_by_name
from taskdragon import renewals as r
from taskdragon.brain_dump import BrainDumpContext, build_prompt, parse_with_rules
from taskdragon.calendar_feed import has_calendar, renewal_events
from taskdragon.database import MOBJECTS, RDOCS, RENEWALS, REVENTS, TaskDragonDB
from taskdragon.household_stats import household_snapshot
from taskdragon.maintenance_manager import MaintenanceManager
from taskdragon.planner import SYSTEM, Actor, PlannerError
from taskdragon.renewal_manager import RenewalManager

ALEX = Actor(user_id="u-alex", user_name="Alex", person="person.alex", is_admin=True)
SAM = Actor(user_id="u-sam", user_name="Sam", person="person.sam")
NINE = time(9)


def row(due: str, every: int | None = 1, unit: str | None = "years", **extra) -> dict:
    return {"id": "r1", "title": "Gym", "due_date": due, "anchor_date": due, "repeat_every": every, "repeat_unit": unit, "autopay": False, "remind_days": 7, "status": "active", **extra}


def at(day: str, clock: str = "09:00") -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ)


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
def test_dates_count_from_the_anchor() -> None:
    monthly = row("2027-01-31", 1, "months")
    assert r.next_due(monthly, date(2027, 1, 20)) == date(2027, 2, 28)
    february = {**monthly, "due_date": "2027-02-28"}
    assert r.next_due(february, date(2027, 2, 20)) == date(2027, 3, 31), "back to the end of the month"
    assert r.next_due(row("2024-02-29"), date(2024, 1, 1)) == date(2025, 2, 28)
    assert r.next_due({**row("2024-02-29"), "due_date": "2027-02-28"}, date(2027, 1, 1)) == date(2028, 2, 29)
    assert r.next_due(row("2027-03-01", 2, "weeks"), date(2027, 3, 1)) == date(2027, 3, 15)
    assert r.next_due(row("2027-03-01", None, None), date(2027, 1, 1)) is None


def test_a_late_renewal_skips_dates_that_are_already_past() -> None:
    yearly = row("2024-05-10")
    assert r.next_due(yearly, date(2026, 8, 1)) == date(2027, 5, 10)
    assert r.next_due(yearly, date(2026, 5, 10)) == date(2026, 5, 10), "one that comes up today still counts"
    old = row("1990-01-31", 1, "months", due_date="2026-01-31")
    assert r.next_due({**old, "anchor_date": "1990-01-31"}, date(2026, 2, 1)) == date(2026, 2, 28)


def test_every_date_between_two_days() -> None:
    dates = r.due_dates(row("2026-11-30", 3, "months"), date(2026, 11, 30), date(2027, 9, 1))
    assert dates == [date(2026, 11, 30), date(2027, 2, 28), date(2027, 5, 30), date(2027, 8, 30)]
    assert r.due_dates(row("2027-01-05", None, None), date(2027, 1, 1), date(2027, 1, 31)) == [date(2027, 1, 5)]
    assert r.due_dates(row("2027-01-05", None, None), date(2027, 2, 1), date(2027, 2, 28)) == []


def test_costs_per_month_and_year() -> None:
    rows = [
        row("2027-01-01", 1, "months", amount=15.99, autopay=True),
        row("2027-01-01", 1, "years", amount=120.0),
        row("2027-01-01", 2, "years", amount=80.0),
        row("2027-01-01", 1, "months", amount=None),
        row("2027-01-01", None, None, amount=130.0),  # a passport isn't a running cost
        row("2027-01-01", 1, "months", amount=99.0, status="cancelled"),
    ]
    assert r.totals(rows) == {"monthly": 29.32, "yearly": 351.88, "autopay_yearly": 191.88, "priced": 3, "unpriced": 1}
    assert r.yearly_cost(row("2027-01-01", 1, "weeks", amount=10)) == pytest.approx(521.775)
    assert r.yearly_cost(row("2027-01-01", 1, "months", amount=0.0)) == 0


@pytest.mark.parametrize(
    ("today", "extra", "expected"),
    [
        ("2027-02-01", {}, r.OK),
        ("2027-03-08", {}, r.DUE_SOON),
        ("2027-03-16", {}, r.OVERDUE),
        ("2027-03-16", {"autopay": True}, r.DUE_SOON),  # moves on by itself within a minute
        ("2027-02-06", {"cancel_notice_days": 30}, r.DECIDE),
        ("2027-02-13", {"cancel_notice_days": 30}, r.DECIDE),
        ("2027-02-14", {"cancel_notice_days": 30}, r.OK),  # too late to cancel
        ("2027-02-06", {"cancel_notice_days": 30, "kept_for": "2027-03-15"}, r.OK),
        ("2027-02-06", {"cancel_notice_days": 30, "kept_for": "2026-03-15"}, r.DECIDE),  # that was last year's answer
        ("2027-03-16", {"repeat_every": None, "repeat_unit": None, "category": "document"}, r.OVERDUE),
        ("2027-03-16", {"repeat_every": None, "repeat_unit": None, "category": "warranty"}, r.DUE_SOON),
        ("2027-03-16", {"status": "cancelled"}, "cancelled"),
    ],
)
def test_status(today: str, extra: dict, expected: str) -> None:
    assert r.status_of(row("2027-03-15", **extra), date.fromisoformat(today)).status == expected


def test_what_needs_somebody_to_act() -> None:
    def acts(today: str, **extra) -> bool:
        renewal = row("2027-03-15", **extra)
        return r.needs_action(renewal, r.status_of(renewal, date.fromisoformat(today)))

    assert acts("2027-03-10") and acts("2027-03-20") and not acts("2027-03-01")
    assert not acts("2027-03-10", autopay=True), "nobody has to pay it"
    assert acts("2027-02-10", autopay=True, cancel_notice_days=30), "but somebody has to decide"
    assert not acts("2027-03-10", category="warranty", repeat_every=None, repeat_unit=None)


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------
def sent_days(renewal: dict, first: str, last: str, clock: str = "09:00") -> list[tuple[str, str]]:
    """Which stage goes out on which day when the tick runs at ``clock`` every day."""
    out, day = [], date.fromisoformat(first)
    renewal = dict(renewal)
    while day <= date.fromisoformat(last):
        stage, marker = r.due_stage(renewal, at(day.isoformat(), clock), NINE)
        if marker:
            renewal["alerted"] = marker
        if stage:
            out.append((day.isoformat()[5:], stage.name))
        day += timedelta(days=1)
    return out


def test_reminder_stages() -> None:
    by_hand = row("2027-03-15")
    assert sent_days(by_hand, "2027-01-01", "2027-03-31") == [("03-08", "ahead"), ("03-15", "day")]
    assert sent_days({**by_hand, "autopay": True}, "2027-01-01", "2027-03-31") == [("03-08", "ahead")]
    assert sent_days({**by_hand, "autopay": True, "remind_days": 0}, "2027-01-01", "2027-03-31") == [("03-15", "day")]
    notice = {**by_hand, "autopay": True, "cancel_notice_days": 30}
    assert sent_days(notice, "2027-01-01", "2027-03-31") == [("02-06", "decide"), ("02-13", "last_day"), ("03-08", "ahead")]
    assert sent_days({**notice, "kept_for": "2027-03-15"}, "2027-01-01", "2027-03-31") == [("03-08", "ahead")]
    assert sent_days({**notice, "remind_days": 0}, "2027-01-01", "2027-03-31") == [("02-13", "last_day"), ("03-15", "day")]
    # Two on the same day: only the more pressing one.
    assert sent_days({**notice, "cancel_notice_days": 7}, "2027-01-01", "2027-03-31") == [("03-01", "decide"), ("03-08", "last_day")]


def test_reminders_after_home_assistant_was_off() -> None:
    notice = row("2027-03-15", autopay=True, cancel_notice_days=30)
    assert sent_days(notice, "2027-02-10", "2027-02-12") == [("02-10", "decide")], "still in time to cancel"
    assert sent_days(notice, "2027-02-20", "2027-03-31") == [("03-08", "ahead")], "nothing about cancelling once it's too late"
    assert sent_days(row("2027-03-15"), "2027-03-18", "2027-03-31") == [("03-18", "day")], "an overdue one is still worth knowing"


def test_reminders_wait_for_their_time_of_day() -> None:
    renewal = row("2027-03-15")
    assert r.due_stage(renewal, at("2027-03-08", "08:59"), NINE) == (None, None)
    assert r.due_stage(renewal, at("2027-03-08", "20:59"), NINE)[0].name == "ahead", "Home Assistant was off this morning"
    assert r.due_stage(renewal, at("2027-03-08", "22:00"), NINE) == (None, None), "not at night"
    assert r.due_stage(renewal, at("2027-03-09"), NINE)[0].name == "ahead"


@pytest.mark.parametrize(
    ("today", "extra", "message", "buttons"),
    [
        ("2027-03-08", {"amount": 300.0}, "Due in 7 days (Mar 15), $300.", ["Renewed"]),
        ("2027-03-15", {"amount": 12.5}, "Due today, $12.50.", ["Renewed"]),
        ("2027-03-18", {}, "Was due Mar 15.", ["Renewed"]),
        ("2027-03-14", {"autopay": True, "amount": 1234.0}, "Renews tomorrow (Mar 15), $1,234 on autopay.", []),
        ("2027-02-06", {"autopay": True, "amount": 300.0, "cancel_notice_days": 30}, "Last day to cancel is in 7 days (Feb 13). Renews in 37 days (Mar 15), $300 on autopay.", ["Keep it", "I cancelled it"]),
        ("2027-02-13", {"autopay": True, "cancel_notice_days": 30}, "Today is the last day to cancel. Renews in 30 days (Mar 15).", ["Keep it", "I cancelled it"]),
        ("2026-12-15", {"repeat_every": None, "repeat_unit": None}, "Expires in 90 days (Mar 15, 2027).", []),
        ("2027-03-16", {"repeat_every": None, "repeat_unit": None}, "Expired Mar 15.", []),
    ],
)
def test_wording(today: str, extra: dict, message: str, buttons: list[str]) -> None:
    renewal = row("2027-03-15", **extra)
    assert r.alert_message(renewal, date.fromisoformat(today)) == message
    assert [button["title"] for button in r.alert_actions(renewal, date.fromisoformat(today))] == buttons


def test_buttons_name_the_due_date() -> None:
    data = r.notification_data(row("2027-03-15", id="ab12"), date(2027, 3, 8), "/taskdragon?renewal=ab12")
    assert data["actions"] == [{"action": "TASKDRAGON_RENEW_DONE_20270315_ab12", "title": "Renewed"}] and data["tag"] == "taskdragon-renewal-ab12"
    assert r.parse_action("TASKDRAGON_RENEW_DONE_20270315_ab12") == ("renew", "2027-03-15", "ab12")
    assert r.parse_action("TASKDRAGON_RENEW_STOP_20270315_ab12") == ("cancel", "2027-03-15", "ab12")
    for other in (None, "", "TASKDRAGON_DONE_ab12", "TASKDRAGON_RENEW_DONE_ab12", "TASKDRAGON_RENEW_DONE_20270315_a b"):
        assert r.parse_action(other) is None


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
@pytest.fixture
async def renewals(planner):
    manager = RenewalManager(planner.db, planner)
    planner.renewals = manager
    planner.undo_handlers.update(renewal=manager.undo_delete, renewal_change=manager.undo_change, renewal_document=manager.undo_document)
    plan = await planner.create_plan({"name": "Renewals", "archetype": "renewals"})
    manager.plan_id = plan["id"]  # type: ignore[attr-defined]
    return manager


async def add(renewals: RenewalManager, title: str = "Gym", due: str = "2026-12-01", actor: Actor = ALEX, **extra) -> dict:
    data = {"plan_id": renewals.plan_id, "title": title, "due_date": due, "repeat_every": 1, "repeat_unit": "years", **extra}  # type: ignore[attr-defined]
    return await renewals.save(data, actor)


async def stored(renewals: RenewalManager, renewal_id: str) -> dict:
    return await renewals.db.row(RENEWALS, renewal_id)


async def test_adding_and_the_board(renewals) -> None:
    gym = await add(renewals, "  Gym   membership ", provider="YMCA", amount="300", autopay=True, cancel_notice_days=30, category="membership", link_url="https://gym.example/account")
    assert gym["title"] == "Gym membership" and gym["amount"] == 300 and gym["yearly"] == 300 and gym["repeat_label"] == "every year"
    assert gym["cancel_by"] == "2026-11-01" and gym["cancel_days_left"] == 5 and gym["status"] == "decide" and gym["needs_action"]
    await add(renewals, "Passport", "2027-08-01", repeat_every=None, repeat_unit=None, category="document")
    board = await renewals.board(renewals.plan_id, SAM)
    assert [item["title"] for item in board["items"]] == ["Gym membership", "Passport"] and board["ended"] == []
    assert board["totals"]["monthly"] == 25 and board["currency"] == "$" and board["remind_target"] == "assigned" and board["remind_time"] == "09:00"
    assert board["items"][1]["repeat_label"] is None and board["items"][1]["verb"] == "expires"
    assert await renewals.attention([renewals.plan_id]) == {renewals.plan_id: 1}


@pytest.mark.parametrize(
    "bad",
    [
        {"title": "  "},
        {"due_date": None},
        {"due_date": "soon"},
        {"due_date": "9999-01-01"},
        {"category": "pets"},
        {"amount": "lots"},
        {"amount": -1},
        {"amount": float("nan")},
        {"repeat_unit": "days"},
        {"repeat_every": 0},
        {"repeat_every": None, "repeat_unit": None, "autopay": True},
        {"repeat_unit": "months", "cancel_notice_days": 45},
        {"cancel_notice_days": 400},
        {"remind_days": 999},
        {"remind_target": "light.kitchen"},
        {"assigned_to": "light.kitchen"},
        {"link_url": "javascript:alert(1)"},
        {"link_url": "https://"},
    ],
)
async def test_bad_values_are_refused(renewals, bad: dict) -> None:
    with pytest.raises(PlannerError):
        await add(renewals, **{"title": "Gym", "due": "2026-12-01", **{("due" if k == "due_date" else k): v for k, v in bad.items()}})
    assert await renewals.db.rows(RENEWALS) == []


async def test_only_offered_phones_can_be_reminded(renewals, planner) -> None:
    planner.reminder_allowed = lambda target, actor: target in ("assigned", "notify.mobile_app_pixel") or actor.is_admin
    with pytest.raises(PlannerError):
        await add(renewals, actor=SAM, remind_target="notify.family_telegram")
    gym = await add(renewals, remind_target="notify.family_telegram")
    # Somebody else can save the rest of the form without being allowed to pick that target.
    assert (await renewals.save({"id": gym["id"], "amount": 20, "remind_target": "notify.family_telegram"}, SAM))["amount"] == 20
    with pytest.raises(PlannerError):
        await planner.update_plan(renewals.plan_id, {"settings": {"renew_target": "notify.family_telegram"}}, SAM)
    chores = await plan_by_name(planner, "Daily Chores")
    with pytest.raises(PlannerError):
        await planner.update_plan(chores["id"], {"settings": {"renew_target": "assigned"}}, ALEX)
    with pytest.raises(PlannerError):  # new chores would be sent to a list that can't hold them
        await planner.update_plan(renewals.plan_id, {"settings": {"role": "chores"}}, ALEX)


async def test_renewing_moves_on_and_can_be_undone(renewals, planner) -> None:
    gym = await add(renewals, amount=300)
    payload = await renewals.renew(gym["id"], SAM, due="2026-12-01", amount=320)
    row_now = await stored(renewals, gym["id"])
    assert row_now["due_date"] == "2027-12-01" and row_now["amount"] == 320
    history = await renewals.history(gym["id"], ALEX)
    assert [(h["kind"], h["due_date"], h["next_date"], h["amount"], h["person_entity_id"]) for h in history] == [("renewed", "2026-12-01", "2027-12-01", 320, "person.sam")]
    token = planner.stash_undo("renewal_change", payload, SAM)
    await planner.undo(token, SAM)
    row_now = await stored(renewals, gym["id"])
    assert row_now["due_date"] == "2026-12-01" and row_now["amount"] == 300 and await renewals.history(gym["id"], ALEX) == []


async def test_two_taps_renew_once(renewals) -> None:
    import asyncio

    gym = await add(renewals)
    results = await asyncio.gather(*(renewals.renew(gym["id"], who, due="2026-12-01") for who in (ALEX, SAM)), return_exceptions=True)
    assert sum(isinstance(x, PlannerError) and x.code == "conflict" for x in results) == 1
    assert (await stored(renewals, gym["id"]))["due_date"] == "2027-12-01"
    assert len(await renewals.db.rows(REVENTS)) == 1


async def test_undo_leaves_later_changes_alone(renewals) -> None:
    gym = await add(renewals)
    payload = await renewals.renew(gym["id"], ALEX)
    await renewals.renew(gym["id"], SAM)
    with pytest.raises(PlannerError):
        await renewals.undo_change(payload, ALEX)
    assert (await stored(renewals, gym["id"]))["due_date"] == "2028-12-01"


async def test_a_one_off_needs_its_new_date(renewals) -> None:
    passport = await add(renewals, "Passport", "2026-10-20", repeat_every=None, repeat_unit=None, category="document")
    assert passport["status"] == "overdue" and passport["days_left"] == -7
    for next_date in (None, "2026-10-20", "2020-01-01"):
        with pytest.raises(PlannerError):
            await renewals.renew(passport["id"], ALEX, next_date=next_date)
    await renewals.renew(passport["id"], ALEX, next_date="2036-10-20")
    assert (await stored(renewals, passport["id"]))["due_date"] == "2036-10-20"


async def test_saving_the_form_keeps_the_day_of_the_month(renewals, clock) -> None:
    rent = await add(renewals, "Storage unit", "2027-01-31", repeat_unit="months")
    clock.set_local(2027, 1, 30, 9)
    await renewals.renew(rent["id"], ALEX)
    assert (await stored(renewals, rent["id"]))["due_date"] == "2027-02-28"
    # The form sends every field back, with the date it shows.
    await renewals.save({"id": rent["id"], "title": "Storage", "due_date": "2027-02-28", "repeat_every": 1, "repeat_unit": "months", "amount": 80}, ALEX)
    await renewals.renew(rent["id"], ALEX)
    assert (await stored(renewals, rent["id"]))["due_date"] == "2027-03-31"
    await renewals.save({"id": rent["id"], "due_date": "2027-03-15"}, ALEX)
    await renewals.renew(rent["id"], ALEX)
    assert (await stored(renewals, rent["id"]))["due_date"] == "2027-04-15", "a new date starts over from there"


async def test_autopay_moves_on_by_itself(renewals, clock) -> None:
    tv = await add(renewals, "Netflix", "2026-10-27", repeat_unit="months", autopay=True, amount=15.99)
    by_hand = await add(renewals, "Registration", "2026-10-27")
    assert await renewals.roll_over() == 0, "not before the day is over"
    clock.set_local(2026, 10, 28, 2, 59)
    assert await renewals.roll_over() == 0, "the household's day ends at 03:00"
    clock.set_local(2026, 10, 28, 3, 1)
    assert await renewals.roll_over() == 1
    assert (await stored(renewals, tv["id"]))["due_date"] == "2026-11-27"
    assert (await stored(renewals, by_hand["id"]))["due_date"] == "2026-10-27"
    # Home Assistant was off for months: each charge gets its line.
    clock.set_local(2027, 2, 27, 9)
    await renewals.roll_over()
    assert (await stored(renewals, tv["id"]))["due_date"] == "2027-02-27"
    history = await renewals.history(tv["id"], ALEX)
    assert [h["due_date"] for h in history] == ["2027-01-27", "2026-12-27", "2026-11-27", "2026-10-27"]
    assert {(h["kind"], h["amount"]) for h in history} == {("auto", 15.99)}


async def test_a_warranty_just_runs_out(renewals, clock) -> None:
    fridge = await add(renewals, "Fridge warranty", "2026-10-28", repeat_every=None, repeat_unit=None, category="warranty")
    clock.set_local(2026, 10, 29, 9)
    await renewals.tick()
    board = await renewals.board(renewals.plan_id, ALEX)
    assert board["items"] == [] and [(e["id"], e["status"], e["ended_on"]) for e in board["ended"]] == [(fridge["id"], "expired", "2026-10-28")]
    with pytest.raises(PlannerError):
        await renewals.resume(fridge["id"], ALEX)
    await renewals.resume(fridge["id"], ALEX, next_date="2028-10-28")
    assert (await renewals.view(fridge["id"], ALEX))["active"]


async def test_keep_cancel_and_track_again(renewals, clock) -> None:
    gym = await add(renewals, cancel_notice_days=30, autopay=True)
    payload = await renewals.keep(gym["id"], ALEX, due="2026-12-01")
    view = await renewals.view(gym["id"], ALEX)
    assert view["kept"] and not view["can_cancel"] and view["status"] == "ok"
    await renewals.undo_change(payload, ALEX)
    assert (await renewals.view(gym["id"], ALEX))["status"] == "decide"
    payload = await renewals.cancel(gym["id"], SAM)
    view = await renewals.view(gym["id"], ALEX)
    assert not view["active"] and view["status"] == "cancelled" and view["ended_on"] == "2026-10-27"
    for change in (renewals.renew, renewals.keep, renewals.cancel):
        with pytest.raises(PlannerError) as err:
            await change(gym["id"], ALEX)
        assert err.value.code == "conflict"
    clock.set_local(2028, 1, 10, 9)
    assert await renewals.tick() == [], "nothing about one that was cancelled"
    await renewals.resume(gym["id"], ALEX)
    row_now = await stored(renewals, gym["id"])
    assert row_now["status"] == "active" and row_now["due_date"] == "2028-12-01"
    assert [h["kind"] for h in await renewals.history(gym["id"], ALEX)] == ["resumed", "cancelled"]


async def test_the_minute_tick_sends_each_reminder_once(renewals, planner, clock) -> None:
    await planner.update_plan(renewals.plan_id, {"settings": {"renew_time": "08:30", "currency": "€"}}, ALEX)
    gym = await add(renewals, amount=300, autopay=True, cancel_notice_days=30, remind_days=3, assigned_to="person.sam")
    clock.set_local(2026, 10, 29, 8, 29)
    assert await renewals.tick() == []
    clock.set_local(2026, 10, 29, 8, 30)
    (alert,) = await renewals.tick()
    assert alert["target"] == "assigned" and alert["renewal"]["id"] == gym["id"]
    assert alert["message"] == "Last day to cancel is in 3 days (Nov 1). Renews in 33 days (Dec 1), €300 on autopay."
    assert alert["event"] == {
        "renewal_id": gym["id"], "plan_id": renewals.plan_id, "title": "Gym", "category": "other", "stage": "decide",
        "due_date": "2026-12-01", "days_left": 33, "cancel_by": "2026-11-01", "autopay": True,
    }  # fmt: skip
    assert await renewals.tick() == []
    clock.set_local(2026, 11, 1, 9)
    assert [a["event"]["stage"] for a in await renewals.tick()] == ["last_day"]


async def test_something_just_typed_in_is_not_announced(renewals, planner, clock) -> None:
    await add(renewals, "Due in five days", "2026-11-01")  # seven days ahead was two days ago
    await add(renewals, "Due in a week", "2026-11-03")  # today at nine, which it is
    clock.set_local(2026, 10, 27, 9, 5)
    assert await renewals.tick() == []
    clock.set_local(2026, 10, 27, 7)
    await add(renewals, "Before nine", "2026-11-03")
    clock.set_local(2026, 10, 27, 9)
    assert [a["renewal"]["title"] for a in await renewals.tick()] == ["Before nine"]
    # A monthly one with thirty days' warning: renewing it today doesn't bring up the next one at once.
    clock.set_local(2026, 11, 3, 8)
    monthly = await add(renewals, "Rent", "2026-11-03", repeat_unit="months", remind_days=30)
    await renewals.renew(monthly["id"], ALEX)
    clock.set_local(2026, 11, 3, 9)
    assert "Rent" not in [a["renewal"]["title"] for a in await renewals.tick()]


async def test_reminder_targets(renewals, planner, clock) -> None:
    async def targets() -> dict:
        clock.set_local(2026, 11, 24, 9)
        out = {a["renewal"]["title"]: a["target"] for a in await renewals.tick()}
        for item in await renewals.db.rows(RENEWALS):
            await renewals.db.update_row(RENEWALS, item["id"], {"alerted": None})
        return out

    await add(renewals, "List")
    await add(renewals, "Phone", remind_target="notify.mobile_app_pixel")
    await add(renewals, "Nobody", remind_target="off")
    assert await targets() == {"List": "assigned", "Phone": "notify.mobile_app_pixel", "Nobody": None}
    await planner.update_plan(renewals.plan_id, {"settings": {"renew_target": "off"}}, ALEX)
    assert await targets() == {"List": None, "Phone": "notify.mobile_app_pixel", "Nobody": None}


async def test_private_lists_stay_private(renewals, planner, db) -> None:
    mine = await planner.create_plan({"name": "My papers", "archetype": "renewals", "is_private": True}, ALEX)
    secret = await renewals.save({"plan_id": mine["id"], "title": "Surprise trip insurance", "due_date": "2026-12-01"}, ALEX)
    document = await renewals.add_document({"renewal_id": secret["id"], "kind": "link", "url": "https://example.com/policy"}, ALEX)
    calls = (
        lambda: renewals.board(mine["id"], SAM),
        lambda: renewals.view(secret["id"], SAM),
        lambda: renewals.history(secret["id"], SAM),
        lambda: renewals.save({"id": secret["id"], "title": "x"}, SAM),
        lambda: renewals.save({"plan_id": mine["id"], "title": "x", "due_date": "2027-01-01"}, SAM),
        lambda: renewals.renew(secret["id"], SAM),
        lambda: renewals.keep(secret["id"], SAM),
        lambda: renewals.cancel(secret["id"], SAM),
        lambda: renewals.resume(secret["id"], SAM),
        lambda: renewals.delete(secret["id"], SAM),
        lambda: renewals.document(document["id"], SAM),
        lambda: renewals.delete_document(document["id"], SAM),
        lambda: renewals.add_document({"renewal_id": secret["id"], "kind": "link", "url": "https://example.com"}, SAM),
    )
    for call in calls:
        with pytest.raises(PlannerError) as err:
            await call()
        assert err.value.code == "not_found"
    assert not has_calendar(mine) and has_calendar(await planner.db.get_plan(renewals.plan_id))
    maintenance = MaintenanceManager(db, planner)
    snapshot = await household_snapshot(db, planner, maintenance, [])
    assert snapshot["renewals"]["due_soon"] == 0


async def test_links_to_maintenance_follow_each_viewer(renewals, planner, db) -> None:
    maintenance = MaintenanceManager(db, planner)
    await maintenance.async_load()
    home = await plan_by_name(planner, "Home Maintenance")
    mine = await planner.create_plan({"name": "My shed", "archetype": "home_maintenance", "is_private": True}, ALEX)
    fridge = await maintenance.save_object({"plan_id": home["id"], "name": "Fridge", "warranty_expiry_date": "2027-02-01"}, ALEX)
    mower = await maintenance.save_object({"plan_id": mine["id"], "name": "Mower", "warranty_expiry_date": "2027-02-01"}, ALEX)
    cover = await add(renewals, "Fridge cover", maint_object_id=fridge["id"])
    secret = await add(renewals, "Mower cover", maint_object_id=mower["id"])
    assert cover["object"]["name"] == "Fridge" and secret["object"]["name"] == "Mower"
    for_sam = {i["title"]: i["object"] for i in (await renewals.board(renewals.plan_id, SAM))["items"]}
    assert for_sam["Mower cover"] is None and for_sam["Fridge cover"]["name"] == "Fridge"
    board = await renewals.board(renewals.plan_id, SAM)
    assert [w["name"] for w in board["warranties"]] == ["Fridge"] and [o["name"] for o in board["objects"]] == ["Fridge"]
    with pytest.raises(PlannerError):
        await add(renewals, "Peek", actor=SAM, maint_object_id=mower["id"])
    # Sam saves the rest of the form of one linked to something Sam can't see: the link stays.
    await renewals.save({"id": secret["id"], "amount": 5}, SAM)
    assert (await stored(renewals, secret["id"]))["maint_object_id"] == mower["id"]
    assert [x["title"] for x in await renewals.linked(home["id"], SAM)] == ["Fridge cover"]
    # Deleting the fridge keeps its renewal, and Undo links it again.
    payload = await maintenance.delete_object(fridge["id"])
    assert (await stored(renewals, cover["id"]))["maint_object_id"] is None
    await maintenance._undo_object(payload, ALEX)
    assert (await stored(renewals, cover["id"]))["maint_object_id"] == fridge["id"]


async def test_deleting_and_undo_bring_everything_back(renewals, planner) -> None:
    gym = await add(renewals)
    await renewals.renew(gym["id"], ALEX)
    await renewals.add_document({"renewal_id": gym["id"], "kind": "file", "sha256": "a" * 64, "filename": "policy.pdf", "content_type": "application/pdf", "size": 10}, ALEX)
    assert await renewals.db.all_document_hashes() == {"a" * 64} and await renewals.db.document_refs("a" * 64) == 1
    token = planner.stash_undo("renewal", await renewals.delete(gym["id"], ALEX), ALEX)
    assert [len(await renewals.db.rows(table)) for table in (RENEWALS, REVENTS, RDOCS)] == [0, 0, 0]
    await planner.undo(token, ALEX)
    assert [len(await renewals.db.rows(table)) for table in (RENEWALS, REVENTS, RDOCS)] == [1, 1, 1]
    view = await renewals.view(gym["id"], ALEX)
    assert view["documents"][0]["title"] == "policy.pdf" and "sha256" not in view["documents"][0]
    token = planner.stash_undo("renewal_document", await renewals.delete_document(view["documents"][0]["id"], ALEX), ALEX)
    assert (await renewals.view(gym["id"], ALEX))["documents"] == []
    await planner.undo(token, ALEX)
    assert len((await renewals.view(gym["id"], ALEX))["documents"]) == 1


async def test_tasks_do_not_end_up_in_a_renewals_list(renewals, planner) -> None:
    with pytest.raises(PlannerError):
        await planner.save_task({"plan_id": renewals.plan_id, "summary": "x"}, ALEX)
    chores = await plan_by_name(planner, "Daily Chores")
    task = await planner.save_task({"plan_id": chores["id"], "summary": "x"}, ALEX)
    with pytest.raises(PlannerError):
        await planner.transfer_task(task["uid"], renewals.plan_id, None, ALEX)
    ctx = BrainDumpContext(now=planner.now_local(), plans=await planner.db.list_plans())
    (action,) = parse_with_rules("add netflix to the renewals list", ctx)
    assert action["type"] == "task" and action["plan_id"] == chores["id"] and "netflix" in action["summary"].lower()
    assert renewals.plan_id not in build_prompt("x", ctx)


async def test_calendar_and_sensors(renewals, planner, db) -> None:
    await add(renewals, "Gym", "2026-11-20", provider="YMCA", amount=300, autopay=True, cancel_notice_days=14, repeat_unit="months")
    await add(renewals, "Passport", "2026-11-10", repeat_every=None, repeat_unit=None)
    await add(renewals, "Registration", "2026-10-20")
    start, end = at("2026-10-01", "00:00"), at("2027-01-01", "00:00")
    events = renewal_events(await renewals.calendar_rows(renewals.plan_id), tz=TZ, today=planner.today(), start=start, end=end)
    assert [(e.start.isoformat(), e.summary) for e in events] == [
        ("2026-10-20", "Registration: due"),
        ("2026-11-06", "Gym: last day to cancel"),
        ("2026-11-10", "Passport: expires"),
        ("2026-11-20", "Gym: renews"),
        ("2026-12-20", "Gym: renews"),
    ]
    assert not any("300" in f"{e.summary} {e.description}" for e in events), "prices stay out of the calendar"
    snapshot = await household_snapshot(db, planner, MaintenanceManager(db, planner), [])
    numbers = snapshot["renewals"]
    assert (numbers["due_soon"], numbers["overdue"], numbers["to_decide"]) == (2, 1, 0)
    assert [i["title"] for i in numbers["due_soon_items"]] == ["Passport", "Gym"] and "amount" not in numbers["due_soon_items"][0]


async def test_an_older_database_gets_the_tables(tmp_path) -> None:
    path = str(tmp_path / "old.db")
    fresh = TaskDragonDB(path)
    await fresh.async_open()
    await fresh.create_plan({"name": "Chores", "archetype": "daily_chores"})
    await fresh.async_close()
    conn = sqlite3.connect(path)
    for table in ("renewal_documents", "renewal_events", "renewals"):
        conn.execute(f"DROP TABLE {table}")
    for table in ("tasks", "maint_tasks"):  # from the version after
        conn.execute(f"ALTER TABLE {table} DROP COLUMN points")
    conn.execute("PRAGMA user_version = 10")
    conn.commit()
    conn.close()
    db = TaskDragonDB(path)
    await db.async_open()
    try:
        assert await db.schema_version() == 12 and [p["name"] for p in await db.list_plans()] == ["Chores"]
        assert await db.rows(RENEWALS) == [] and (await db.counts())["renewals"] == 0
    finally:
        await db.async_close()


async def test_deleting_the_list_deletes_its_renewals(renewals, planner) -> None:
    gym = await add(renewals)
    await renewals.renew(gym["id"], SYSTEM)
    await planner.delete_plan(renewals.plan_id, ALEX)
    assert await renewals.db.rows(RENEWALS) == [] and await renewals.db.rows(REVENTS) == []
    assert await renewals.db.rows(MOBJECTS) == []
