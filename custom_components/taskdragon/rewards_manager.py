"""Points, rewards and the ledger between them (no Home Assistant imports, so it can be unit tested).

The ledger is one table of entries: points for a finished task, points an administrator gave or took, and
rewards, which cost points. A balance is the sum of the entries that count, so nothing has to be kept in
step. A reward that waits for a yes already holds its points: nobody can ask for more than they have.

What a task is worth is worked out in :mod:`.points`. The planner and the maintenance manager call
:meth:`RewardsManager.tx_award` in the transaction that completes a task, and take the entry away again
when the completion is undone.

Everybody in the household can see balances, rewards and the history. Only administrators change settings,
rewards and points, and grant what was asked for.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, time, timedelta
from typing import Any

from . import points as pt
from .const import (
    ARCHETYPE_DAILY,
    EVENT_REWARD_REDEEMED,
    EVENT_REWARD_REQUESTED,
    MAX_NAME,
    ROLE_CHORES,
)
from .database import POINTS, REWARDS, TaskDragonDB
from .planner import Actor, Planner, PlannerError
from .timeutil import to_utc_iso

SETTINGS_KEY = "rewards"
CHORE, ADJUST, REWARD = "chore", "adjust", "reward"
DONE, PENDING, APPROVED, DECLINED, CANCELLED = "done", "pending", "approved", "declined", "cancelled"
COUNTED = (DONE, PENDING, APPROVED)
MAX_REWARDS = 200
MAX_REWARD_NOTES = 500
HISTORY_PAGE = 40
MAX_HISTORY = 1000
RECENT_DAYS = 7
_REWARD_VIEW = ("id", "title", "cost", "icon", "notes", "people", "needs_approval")
_ENTRY_VIEW = (
    "id", "person_entity_id", "kind", "points", "title", "detail", "status", "reward_id", "user_name",
    "decided_by", "decided_at", "voided_at", "voided_by", "created_at",
)


def _not_found() -> PlannerError:
    return PlannerError("not_found", "That's no longer there")


def _invalid(message: str) -> PlannerError:
    return PlannerError("invalid", message)


def _line(value: Any, limit: int = MAX_NAME) -> str:
    return " ".join(str(value or "").split())[:limit]


class RewardsManager:
    def __init__(self, db: TaskDragonDB, planner: Planner) -> None:
        self.db = db
        self.planner = planner
        # Called with an entry when somebody asked for a reward, and when they got an answer (phone messages).
        self.on_request: Any = None
        self.on_answer: Any = None

    # ------------------------------------------------------------------
    # Settings and access
    # ------------------------------------------------------------------
    async def settings(self) -> dict[str, Any]:
        return pt.clean_settings({}, await self.db.get_meta(SETTINGS_KEY))

    async def _on(self) -> dict[str, Any]:
        settings = await self.settings()
        if not settings["enabled"]:
            raise PlannerError("points_off", "Points and rewards are turned off")
        return settings

    async def save_settings(self, changes: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        self._require_admin(actor)
        try:
            settings = pt.clean_settings(changes, await self.db.get_meta(SETTINGS_KEY))
        except ValueError as err:
            raise _invalid(str(err)) from None
        await self.db.set_meta(SETTINGS_KEY, settings)
        await self._changed()
        return settings

    @staticmethod
    def is_admin(actor: Actor) -> bool:
        """Administrators, and TaskDragon itself (automations)."""
        return actor.user_id is None or actor.is_admin

    def _require_admin(self, actor: Actor) -> None:
        if not self.is_admin(actor):
            raise PlannerError("unauthorized", "Only an administrator can do that")

    def participants(self, settings: Mapping[str, Any]) -> list[str]:
        """Who collects points, in the household's order. Somebody who left the household no longer does."""
        household = self.planner.household()
        return [person for person in household if not settings["people"] or person in settings["people"]]

    def _participant(self, person: str | None, settings: Mapping[str, Any]) -> str:
        if not person or person not in self.participants(settings):
            raise _invalid("Pick somebody who collects points")
        return person

    async def _changed(self) -> None:
        """Refresh every open card: balances aren't part of a list, so say one that everybody can see changed."""
        plan = await self.planner.plan_for_role(ROLE_CHORES, ARCHETYPE_DAILY)
        if plan is None:
            plan = next((p for p in await self.db.list_plans() if not p["is_private"]), None)
        if plan is not None:
            self.planner.notify([plan["id"]])

    # ------------------------------------------------------------------
    # Points for finished tasks
    # ------------------------------------------------------------------
    async def award_for(self, task: Mapping[str, Any], plan: Mapping[str, Any] | None, person: str | None, *, streak: int = 0) -> pt.Award | None:
        """What ``person`` is about to earn with this task, or ``None``."""
        settings = await self.settings()
        if not settings["enabled"] or person not in self.participants(settings):
            return None
        return pt.award(task, plan, person, settings, streak=streak)

    async def tx_award(self, award: pt.Award, person: str, title: str, plan_id: str, actor: Actor, moment: str) -> dict[str, Any]:
        """Write the points down, inside the caller's transaction. Returns what the card shows about them."""
        row = await self.db.tx_insert_row(
            POINTS,
            {
                "person_entity_id": person,
                "kind": CHORE,
                "points": award.total,
                "title": _line(title),
                "detail": award.detail(),
                "status": DONE,
                "plan_id": plan_id,
                "user_id": actor.user_id,
                "user_name": actor.user_name,
                "created_at": moment,
            },
        )
        return {"id": row["id"], "person": person, "points": award.total, **row["detail"]}

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def _recent_since(self) -> str:
        """The start of the day a week ago, in the household's time."""
        start = self.planner.today() - timedelta(days=RECENT_DAYS - 1)
        return to_utc_iso(datetime.combine(start, time(self.planner.rollover_hour), self.planner.tz))

    async def _people(self, settings: Mapping[str, Any]) -> list[dict[str, Any]]:
        totals = await self.db.point_totals(self._recent_since())
        empty = {"points": 0, "recent": 0, "waiting": 0}
        return [{"person": person, **totals.get(person, empty)} for person in self.participants(settings)]

    async def summary(self, actor: Actor) -> dict[str, Any]:
        """The little that every open card needs: whether points are on, balances, and requests to answer."""
        settings = await self.settings()
        if not settings["enabled"]:
            return {"enabled": False}
        people = await self._people(settings)
        return {
            "enabled": True,
            "chore_points": settings["chore_points"],
            "points": {who["person"]: who["points"] for who in people},
            "waiting": sum(who["waiting"] for who in people) if self.is_admin(actor) else 0,
        }

    async def sensor_data(self) -> dict[str, dict[str, Any]]:
        """Per person for the sensors, which every Home Assistant user can read: numbers only."""
        settings = await self.settings()
        return {who["person"]: {k: who[k] for k in ("points", "recent", "waiting")} for who in await self._people(settings)} if settings["enabled"] else {}

    async def _views(self, rows: list[dict[str, Any]], actor: Actor) -> list[dict[str, Any]]:
        """Entries for ``actor``. What was done on a list that has since become private isn't named."""
        plans = {plan["id"]: plan for plan in await self.db.list_plans(include_archived=True)}
        out = []
        for row in rows:
            view = {key: row[key] for key in _ENTRY_VIEW}
            plan = plans.get(row["plan_id"] or "")
            if plan is not None and not self.planner.can_access(plan, actor):
                view["title"] = None
            view["mine"] = actor.user_id is not None and (row["user_id"] == actor.user_id or row["person_entity_id"] == actor.person)
            out.append(view)
        return out

    async def board(self, actor: Actor, *, person: str | None = None, limit: int = HISTORY_PAGE) -> dict[str, Any]:
        settings = await self.settings()
        admin = self.is_admin(actor)
        out: dict[str, Any] = {"enabled": settings["enabled"], "admin": admin, "settings": settings if admin else None}
        if not settings["enabled"]:
            return out
        limit = max(1, min(int(limit), MAX_HISTORY))
        rows = await self.db.rows(POINTS, {"person_entity_id": person} if person else None, order=("created_at DESC", "id"), limit=limit + 1)
        waiting = await self.db.rows(POINTS, {"status": PENDING, "voided_at": None}, order=("created_at", "id"))
        rewards = await self.db.rows(REWARDS, order=("cost", "title", "id"))
        return out | {
            "people": await self._people(settings),
            "rewards": [{key: row[key] for key in _REWARD_VIEW} for row in rewards],
            "requests": await self._views(waiting, actor),
            "history": await self._views(rows[:limit], actor),
            "more": len(rows) > limit,
            # A shared tablet signs in as somebody who isn't a person: whoever stands there picks who they are.
            "ask_for": "anyone" if admin or actor.person is None else actor.person,
        }

    # ------------------------------------------------------------------
    # Rewards
    # ------------------------------------------------------------------
    async def save_reward(self, data: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        self._require_admin(actor)
        await self._on()
        current = await self.db.row(REWARDS, data["id"]) if data.get("id") else None
        if data.get("id") and current is None:
            raise _not_found()
        fields: dict[str, Any] = {}
        try:
            if "title" in data or current is None:
                fields["title"] = _line(data.get("title"))
                if not fields["title"]:
                    raise _invalid("A reward needs a name")
            if "cost" in data or current is None:
                fields["cost"] = pt.whole(data.get("cost"), 1, pt.MAX_COST, "The cost")
            if "people" in data:
                fields["people"] = pt.clean_people(data["people"])
        except ValueError as err:
            raise _invalid(str(err)) from None
        if "icon" in data:
            fields["icon"] = _line(data["icon"], 64) or None
        if "notes" in data:
            fields["notes"] = str(data["notes"] or "").strip()[:MAX_REWARD_NOTES] or None
        if "needs_approval" in data or current is None:
            fields["needs_approval"] = bool(data.get("needs_approval", True))
        if current is None:
            if len(await self.db.rows(REWARDS)) >= MAX_REWARDS:
                raise _invalid(f"There can be at most {MAX_REWARDS} rewards")
            saved = await self.db.insert_row(REWARDS, {"people": [], "created_by": actor.label, **fields})
        else:
            saved = await self.db.update_row(REWARDS, current["id"], fields)
            if saved is None:
                raise _not_found()
        await self._changed()
        return {key: saved[key] for key in _REWARD_VIEW}

    async def delete_reward(self, reward_id: str, actor: Actor) -> dict[str, Any]:
        """Take a reward off the list; what was asked for or granted before stays in the history."""
        self._require_admin(actor)
        row = await self.db.row(REWARDS, reward_id)
        if row is None:
            raise _not_found()
        await self.db.delete_row(REWARDS, reward_id)
        await self._changed()
        return {"row": row}

    async def undo_delete(self, payload: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        self._require_admin(actor)
        await self.db.restore_rows(REWARDS, [payload["row"]])
        await self._changed()
        return {"restored": [payload["row"]["id"]]}

    async def redeem(self, reward_id: str, person: str | None, actor: Actor) -> dict[str, Any]:
        """Ask for a reward, or get it right away when nobody has to say yes."""
        settings = await self._on()
        who = person or actor.person
        if not who:
            raise PlannerError("no_person", "Say who the reward is for")
        self._participant(who, settings)
        own = actor.person == who
        if not self.is_admin(actor) and actor.person is not None and not own:
            raise PlannerError("unauthorized", "You can only ask for a reward for yourself")
        async with self.db.transaction():
            reward = await self.db.row(REWARDS, reward_id)
            if reward is None:
                raise _not_found()
            if reward["people"] and who not in reward["people"]:
                raise _invalid("That reward is for somebody else")
            missing = reward["cost"] - await self.db.point_balance(who)
            if missing > 0:
                raise PlannerError("not_enough", f"{pt.count(missing)} short for {reward['title']}")
            # An administrator's own request needs no second yes; on a shared tablet somebody always has to look.
            granted = (own and actor.is_admin) if reward["needs_approval"] else (own or self.is_admin(actor))
            now = to_utc_iso(self.planner.now())
            entry = await self.db.tx_insert_row(
                POINTS,
                {
                    "person_entity_id": who,
                    "kind": REWARD,
                    "points": -reward["cost"],
                    "title": reward["title"],
                    "detail": {},
                    "status": APPROVED if granted else PENDING,
                    "reward_id": reward["id"],
                    "user_id": actor.user_id,
                    "user_name": actor.user_name,
                    "decided_by": actor.label if granted else None,
                    "decided_at": now if granted else None,
                    "created_at": now,
                },
            )
        balance = await self.db.point_balance(who)
        self.planner.fire(EVENT_REWARD_REDEEMED if granted else EVENT_REWARD_REQUESTED, self._event(entry, balance))
        if not granted and settings["notify"] and self.on_request is not None:
            self.on_request(entry, balance)
        await self._changed()
        return {"entry": (await self._views([entry], actor))[0], "granted": granted, "points": balance}

    @staticmethod
    def _event(entry: Mapping[str, Any], balance: int) -> dict[str, Any]:
        return {
            "entry_id": entry["id"],
            "reward_id": entry["reward_id"],
            "title": entry["title"],
            "cost": -entry["points"],
            "person": entry["person_entity_id"],
            "points_left": balance,
            "approved_by": entry["decided_by"],
        }

    # ------------------------------------------------------------------
    # The ledger
    # ------------------------------------------------------------------
    async def _set(self, entry_id: str, allowed: Any, changes: Mapping[str, Any], *, covered: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        """Change an entry if it's still as expected. Returns it, and how to put it back.

        ``covered`` refuses a change that would use points the person no longer has.
        """
        async with self.db.transaction():
            row = await self.db.row(POINTS, entry_id)
            if row is None:
                raise _not_found()
            if not allowed(row):
                raise PlannerError("conflict", "Somebody else just changed that")
            if covered and await self.db.point_balance(row["person_entity_id"]) + row["points"] < 0:
                raise PlannerError("not_enough", "Those points have been used for something else since")
            await self.db.tx_update_row(POINTS, entry_id, dict(changes))
        payload = {"id": entry_id, "now": dict(changes), "before": {key: row[key] for key in changes}}
        return {**row, **changes}, payload

    async def decide(self, entry_id: str, approve: bool, actor: Actor) -> dict[str, Any]:
        """Say yes or no to a request. A no gives the points back."""
        self._require_admin(actor)
        settings = await self._on()
        entry, payload = await self._set(
            entry_id,
            lambda row: row["status"] == PENDING and row["voided_at"] is None,
            {"status": APPROVED if approve else DECLINED, "decided_by": actor.label, "decided_at": to_utc_iso(self.planner.now())},
        )
        balance = await self.db.point_balance(entry["person_entity_id"])
        if approve:
            self.planner.fire(EVENT_REWARD_REDEEMED, self._event(entry, balance))
        if settings["notify"] and self.on_answer is not None and actor.person != entry["person_entity_id"]:
            self.on_answer(entry, balance)
        await self._changed()
        return payload

    async def cancel(self, entry_id: str, actor: Actor) -> dict[str, Any]:
        """Take a request back, for whoever it's for, whoever made it, or an administrator."""
        row = await self.db.row(POINTS, entry_id)
        if row is None:
            raise _not_found()
        if not self.is_admin(actor) and actor.person != row["person_entity_id"] and actor.user_id != row["user_id"]:
            raise PlannerError("unauthorized", "Only whoever asked can take that back")
        _, payload = await self._set(entry_id, lambda entry: entry["status"] == PENDING and entry["voided_at"] is None, {"status": CANCELLED})
        await self._changed()
        return payload

    async def adjust(self, person: str, points: Any, reason: Any, actor: Actor) -> dict[str, Any]:
        """Give points (or take them, with a negative number)."""
        self._require_admin(actor)
        settings = await self._on()
        self._participant(person, settings)
        try:
            number = pt.whole(points, -pt.MAX_COST, pt.MAX_COST, "Points")
        except ValueError as err:
            raise _invalid(str(err)) from None
        if number == 0:
            raise _invalid("Say how many points to give or take")
        entry = await self.db.insert_row(
            POINTS,
            {
                "person_entity_id": person,
                "kind": ADJUST,
                "points": number,
                "title": _line(reason) or None,
                "detail": {},
                "status": DONE,
                "user_id": actor.user_id,
                "user_name": actor.user_name,
                "created_at": to_utc_iso(self.planner.now()),
            },
        )
        await self._changed()
        return {"id": entry["id"], "delete": True, "person": person, "points": await self.db.point_balance(person)}

    async def void(self, entry_id: str, voided: bool, actor: Actor) -> dict[str, Any]:
        """Strike an entry out so it no longer counts, or count it again. It stays in the history."""
        self._require_admin(actor)
        await self._on()
        now = to_utc_iso(self.planner.now())
        _, payload = await self._set(
            entry_id,
            lambda row: row["status"] in (DONE, APPROVED) and (row["voided_at"] is None) == voided,
            {"voided_at": now if voided else None, "voided_by": actor.label if voided else None},
        )
        await self._changed()
        return payload

    async def undo_change(self, payload: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        """Put an entry back as it was, unless it changed again since."""
        if payload.get("delete"):
            self._require_admin(actor)
            await self.db.delete_row(POINTS, payload["id"])
        else:
            # Taking back a "no" or a cancelled request holds its points again.
            again = payload["now"].get("status") in (DECLINED, CANCELLED)
            await self._set(payload["id"], lambda row: all(row[key] == value for key, value in payload["now"].items()), payload["before"], covered=again)
        await self._changed()
        return {"restored": [payload["id"]]}
