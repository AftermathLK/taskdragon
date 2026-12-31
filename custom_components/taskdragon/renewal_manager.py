"""Storage and rules of the renewal tracker (no Home Assistant imports, so it can be unit tested).

A renewals plan (archetype ``renewals``) holds what the household pays for or has to renew. The dates,
statuses and reminder stages are worked out in :mod:`.renewals`; this module checks who may see and change
what, keeps the history, and moves autopay renewals along once a minute.

Two people can tap *Renewed* at the same time, and a notification can be tapped weeks later, so every change
names the due date it is about and is refused when the renewal has moved on since.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from itertools import pairwise
from typing import Any
from urllib.parse import urlsplit

from . import reminders
from . import renewals as r
from .const import (
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_RENEWALS,
    LINK_SCHEMES,
    MAX_NAME,
    RENEWAL_ACTIVE,
    RENEWAL_CANCELLED,
    RENEWAL_CATEGORIES,
    RENEWAL_EXPIRED,
    RENEWAL_UNITS,
)
from .database import MOBJECTS, RDOCS, RENEWALS, REVENTS, TaskDragonDB
from .maintenance import UNIT_DAYS, UNIT_SINGULAR
from .planner import SYSTEM, Actor, Planner, PlannerError
from .timeutil import parse_date, parse_time

MAX_PER_PLAN = 500
MAX_DOCUMENTS = 20
MAX_NOTES = 5000
MAX_DAYS = 365
MAX_EVERY = 120
HISTORY_LIMIT = 60
CATCH_UP_LOG = 24  # missed autopay dates that get a history line each; Home Assistant was off for longer than that
FIRST_YEAR, YEARS_AHEAD = 2000, 60
_PERSON_RE = re.compile(r"^person\.[a-z0-9_]{1,250}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_UNSET: Any = object()

RENEWED, RENEWED_AUTO, CANCELLED, EXPIRED, RESUMED = "renewed", "auto", "cancelled", "expired", "resumed"
_SCHEDULE = ("due_date", "repeat_every", "repeat_unit", "autopay", "cancel_notice_days", "remind_days")
_VIEW = (
    "id", "plan_id", "title", "category", "provider", "due_date", "repeat_every", "repeat_unit", "autopay", "amount",
    "cancel_notice_days", "remind_days", "remind_target", "assigned_to", "link_url", "notes", "ended_on", "created_at",
)
_DOC_VIEW = ("id", "renewal_id", "title", "kind", "url", "filename", "content_type", "size", "created_at")


def _not_found() -> PlannerError:
    return PlannerError("not_found", "Not found (or not shared with you)")


def _invalid(message: str) -> PlannerError:
    return PlannerError("invalid", message)


def _line(value: Any) -> str | None:
    return " ".join(str(value).split())[:MAX_NAME] or None if value is not None else None


def _whole(value: Any, label: str, low: int, high: int) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _invalid(f"{label} must be a whole number") from None
    if not low <= number <= high:
        raise _invalid(f"{label} must be between {low} and {high}")
    return number


def _money(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = round(float(value), 2)
    except (TypeError, ValueError):
        raise _invalid("The price must be a number") from None
    if not 0 <= number < 10_000_000:
        raise _invalid("The price must be between 0 and 10,000,000")
    return number


def _link(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        parts = None
    if parts is None or parts.scheme.lower() not in LINK_SCHEMES or not parts.netloc or len(text) > 2048:
        raise _invalid("Links must start with http:// or https://")
    return text


def repeat_label(row: Mapping[str, Any]) -> str | None:
    """``every month``, ``every 2 years``, or ``None`` for a one-off."""
    if not r.repeats(row):
        return None
    every, word = int(row["repeat_every"]), UNIT_SINGULAR[str(row["repeat_unit"])].lower()
    return f"every {word}" if every == 1 else f"every {every} {word}s"


class RenewalManager:
    def __init__(self, db: TaskDragonDB, planner: Planner) -> None:
        self.db = db
        self.planner = planner
        # Reading a renewal and moving it on is one step: two taps must not skip a year.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------
    async def _require_plan(self, plan_id: str | None, actor: Actor) -> dict[str, Any]:
        plan = await self.db.get_plan(plan_id) if plan_id else None
        if plan is None or plan["archetype"] != ARCHETYPE_RENEWALS or not self.planner.can_access(plan, actor):
            raise _not_found()
        return plan

    async def _require(self, renewal_id: str | None, actor: Actor) -> tuple[dict[str, Any], dict[str, Any]]:
        row = await self.db.row(RENEWALS, renewal_id) if renewal_id else None
        if row is None:
            raise _not_found()
        return row, await self._require_plan(row["plan_id"], actor)

    async def _require_current(self, renewal_id: str, actor: Actor, due: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        """An active renewal that is still at the due date the caller saw."""
        row, plan = await self._require(renewal_id, actor)
        if row["status"] != RENEWAL_ACTIVE:
            raise PlannerError("conflict", f"{row['title']} isn't being tracked any more")
        if due is not None and due != row["due_date"]:
            raise PlannerError("conflict", f"{row['title']} has already moved on to {row['due_date']}")
        return row, plan

    async def _objects(self, actor: Actor) -> dict[str, dict[str, Any]]:
        """The maintenance objects ``actor`` can see, by id."""
        plans = [p["id"] for p in await self.planner.accessible_plans(actor) if p["archetype"] == ARCHETYPE_MAINTENANCE]
        return {obj["id"]: obj for obj in await self.db.rows(MOBJECTS, {"plan_id": plans, "archived": 0}, order=("plan_id", "number"))}

    async def _notify(self, row: Mapping[str, Any], *object_ids: str | None) -> None:
        """Refresh the renewal's list and the maintenance list of an object it is (or was) linked to."""
        plans = {row["plan_id"]}
        for object_id in {row.get("maint_object_id"), *object_ids} - {None}:
            obj = await self.db.row(MOBJECTS, object_id)
            if obj is not None:
                plans.add(obj["plan_id"])
        self.planner.notify(plans)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @staticmethod
    def clock(plan: Mapping[str, Any]) -> Any:
        return parse_time((plan.get("settings") or {}).get("renew_time"), r.REMIND_TIME)

    @staticmethod
    def target(row: Mapping[str, Any], plan: Mapping[str, Any]) -> str | None:
        """Where a renewal's reminders go: its own choice, or the list's, which starts as the household's phones."""
        target = row.get("remind_target") or (plan.get("settings") or {}).get("renew_target") or reminders.REMIND_ASSIGNED
        return None if target == r.REMIND_OFF else target

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def _view(
        self, row: Mapping[str, Any], today: date, objects: Mapping[str, Mapping[str, Any]], documents: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        status = r.status_of(row, today)
        obj = objects.get(row["maint_object_id"] or "")
        yearly = r.yearly_cost(row)
        return {
            **{key: row[key] for key in _VIEW},
            "status": status.status,
            "active": row["status"] == RENEWAL_ACTIVE,
            "days_left": status.days_left,
            "cancel_by": status.cancel_by.isoformat() if status.cancel_by else None,
            "cancel_days_left": status.cancel_days_left,
            "can_cancel": r.can_still_cancel(row, today),
            "kept": r.kept(row),
            "needs_action": r.needs_action(row, status),
            "verb": r.verb(row),
            "repeat_label": repeat_label(row),
            "yearly": round(yearly, 2) if yearly is not None else None,
            "object": {"id": obj["id"], "plan_id": obj["plan_id"], "name": obj["name"], "code": f"#{obj['number']}"} if obj else None,
            "documents": [{key: doc[key] for key in _DOC_VIEW} for doc in documents],
        }

    async def _views(self, rows: Sequence[Mapping[str, Any]], actor: Actor) -> list[dict[str, Any]]:
        documents: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for doc in await self.db.rows(RDOCS, {"renewal_id": [row["id"] for row in rows]}, order=("created_at",)):
            documents[doc["renewal_id"]].append(doc)
        objects = await self._objects(actor) if any(row["maint_object_id"] for row in rows) else {}
        today = self.planner.today()
        return [self._view(row, today, objects, documents[row["id"]]) for row in rows]

    async def view(self, renewal_id: str, actor: Actor) -> dict[str, Any]:
        row, _plan = await self._require(renewal_id, actor)
        return (await self._views([row], actor))[0]

    async def board(self, plan_id: str, actor: Actor) -> dict[str, Any]:
        plan = await self._require_plan(plan_id, actor)
        rows = await self.db.rows(RENEWALS, {"plan_id": plan_id}, order=("due_date", "title"))
        views = await self._views(rows, actor)
        settings = plan.get("settings") or {}
        today = self.planner.today()
        objects = (await self._objects(actor)).values()
        warranties = [
            {
                "id": obj["id"],
                "plan_id": obj["plan_id"],
                "name": obj["name"],
                "code": f"#{obj['number']}",
                "expires": obj["warranty_expiry_date"],
                "days_left": (expires - today).days,
            }
            for obj in objects
            if (expires := parse_date(obj["warranty_expiry_date"])) is not None and expires >= today
        ]
        return {
            "plan_id": plan_id,
            "today": today.isoformat(),
            "currency": settings.get("currency") or "$",
            "remind_target": settings.get("renew_target") or reminders.REMIND_ASSIGNED,
            "remind_time": self.clock(plan).strftime("%H:%M"),
            "items": [view for view in views if view["active"]],
            "ended": sorted((view for view in views if not view["active"]), key=lambda view: view["ended_on"] or "", reverse=True),
            "totals": r.totals(rows),
            "objects": [{"id": o["id"], "plan_id": o["plan_id"], "name": o["name"], "code": f"#{o['number']}"} for o in objects],
            "warranties": sorted(warranties, key=lambda row: row["days_left"]),
        }

    async def attention(self, plan_ids: Iterable[str]) -> dict[str, int]:
        """How many renewals on each list want something done now, for the number next to the list's name."""
        today = self.planner.today()
        counts = dict.fromkeys(plan_ids, 0)
        for row in await self._active(counts):
            counts[row["plan_id"]] += r.needs_action(row, r.status_of(row, today))
        return counts

    async def linked(self, maint_plan_id: str, actor: Actor) -> list[dict[str, Any]]:
        """Active renewals linked to a maintenance plan's objects, for the object pages."""
        objects = [obj["id"] for obj in await self.db.rows(MOBJECTS, {"plan_id": maint_plan_id})]
        plans = {plan["id"] for plan in await self.planner.accessible_plans(actor)}
        rows = await self.db.rows(RENEWALS, {"maint_object_id": objects, "status": RENEWAL_ACTIVE}, order=("due_date",))
        today = self.planner.today()
        return [
            {
                "id": row["id"],
                "plan_id": row["plan_id"],
                "object_id": row["maint_object_id"],
                "title": row["title"],
                "due_date": row["due_date"],
                "verb": r.verb(row),
                "status": r.status_of(row, today).status,
            }
            for row in rows
            if row["plan_id"] in plans
        ]

    async def history(self, renewal_id: str, actor: Actor) -> list[dict[str, Any]]:
        await self._require(renewal_id, actor)
        rows = await self.db.rows(REVENTS, {"renewal_id": renewal_id}, order=("created_at DESC", "due_date DESC"), limit=HISTORY_LIMIT)
        return [{key: row[key] for key in ("id", "kind", "due_date", "next_date", "amount", "user_name", "person_entity_id", "created_at")} for row in rows]

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------
    def _date(self, value: Any, label: str) -> str:
        parsed = parse_date(value)
        if parsed is None:
            raise _invalid(f"{label} must be a date")
        if not FIRST_YEAR <= parsed.year <= self.planner.today().year + YEARS_AHEAD:
            raise _invalid(f"{label} is too far away")
        return parsed.isoformat()

    async def _clean(self, data: Mapping[str, Any], current: Mapping[str, Any] | None, actor: Actor) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "title" in data or current is None:
            out["title"] = _line(data.get("title"))
            if not out["title"]:
                raise _invalid("Give it a name")
        if "category" in data:
            if data["category"] not in RENEWAL_CATEGORIES:
                raise _invalid("Unknown kind of renewal")
            out["category"] = data["category"]
        if "due_date" in data or current is None:
            if not data.get("due_date"):
                raise _invalid("Pick the date it renews or expires")
            out["due_date"] = self._date(data["due_date"], "The date")
        if "repeat_every" in data or "repeat_unit" in data:
            every, unit = _whole(data.get("repeat_every"), "The number of weeks, months or years", 1, MAX_EVERY), data.get("repeat_unit") or None
            if unit is not None and unit not in RENEWAL_UNITS:
                raise _invalid("Renewals repeat every so many weeks, months or years")
            out.update(repeat_every=every if unit else None, repeat_unit=unit if every else None)
        if "provider" in data:
            out["provider"] = _line(data["provider"])
        if "autopay" in data:
            out["autopay"] = bool(data["autopay"])
        if "amount" in data:
            out["amount"] = _money(data["amount"])
        if "cancel_notice_days" in data:
            out["cancel_notice_days"] = _whole(data["cancel_notice_days"], "The notice", 0, MAX_DAYS) or None
        if "remind_days" in data:
            days = _whole(data["remind_days"], "The reminder days", 0, MAX_DAYS)
            out["remind_days"] = r.DEFAULT_REMIND_DAYS if days is None else days
        if "remind_target" in data:
            out["remind_target"] = self.clean_target(data["remind_target"], (current or {}).get("remind_target"), actor)
        if "assigned_to" in data:
            person = str(data["assigned_to"] or "").strip() or None
            if person is not None and not _PERSON_RE.match(person):
                raise _invalid("Pick a household member (a person.* entity)")
            out["assigned_to"] = person
        if "link_url" in data:
            out["link_url"] = _link(data["link_url"])
        if "notes" in data:
            out["notes"] = str(data["notes"] or "").strip()[:MAX_NOTES] or None
        if "maint_object_id" in data:
            object_id = data["maint_object_id"] or None
            if object_id is not None and object_id != (current or {}).get("maint_object_id") and object_id not in await self._objects(actor):
                raise _not_found()
            out["maint_object_id"] = object_id
        merged = {**(current or {}), **out}
        if merged.get("autopay") and not r.repeats(merged):
            raise _invalid("Pick how often it renews, or turn autopay off")
        notice = merged.get("cancel_notice_days")
        if notice and r.repeats(merged) and notice >= int(merged["repeat_every"]) * UNIT_DAYS[merged["repeat_unit"]]:
            raise _invalid("The notice to cancel has to be shorter than the time between renewals")
        return out

    def clean_target(self, value: Any, current: str | None, actor: Actor) -> str | None:
        """A reminder target, checked against what ``actor`` may notify; also used for the list's own setting."""
        text = str(value or "").strip()
        if text in ("", r.REMIND_OFF):
            return text or None
        try:
            target = reminders.clean_target(text)
        except ValueError as err:
            raise _invalid(str(err)) from None
        allowed = self.planner.reminder_allowed
        if target != current and allowed is not None and not allowed(str(target), actor):
            raise _invalid("Pick a phone from the list (other notify services need an administrator)")
        return target

    async def save(self, data: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        """Add a renewal (no ``id``) or change one."""
        async with self._lock:
            if data.get("id"):
                current, plan = await self._require(data["id"], actor)
            else:
                current, plan = None, await self._require_plan(data.get("plan_id"), actor)
                if len(await self.db.rows(RENEWALS, {"plan_id": plan["id"]})) >= MAX_PER_PLAN:
                    raise _invalid(f"A list can hold {MAX_PER_PLAN} renewals")
            changes = await self._clean(data, current, actor)
            base = current or {"category": "other", "autopay": False, "remind_days": r.DEFAULT_REMIND_DAYS, "status": RENEWAL_ACTIVE}
            moved = [key for key in _SCHEDULE if key in changes and changes[key] != base.get(key)]
            if any(key in moved for key in ("due_date", "repeat_every", "repeat_unit")):
                # Saved from a form that still says 28 February, one due on the 31st must stay on the 31st.
                changes["anchor_date"] = changes.get("due_date") or base["due_date"]
            if moved:
                changes["alerted"] = r.already_reached({**base, **changes}, self.planner.now_local(), self.clock(plan))
            if current is None:
                row = await self.db.insert_row(RENEWALS, {**base, **changes, "plan_id": plan["id"], "created_by": actor.user_id})
            else:
                row = await self.db.update_row(RENEWALS, current["id"], changes) or current
        await self._notify(row, (current or {}).get("maint_object_id"))
        return (await self._views([row], actor))[0]

    async def delete(self, renewal_id: str, actor: Actor) -> dict[str, Any]:
        """Delete it with its history and files; returns the undo payload."""
        row, _plan = await self._require(renewal_id, actor)
        payload = {
            "renewal": row,
            "events": await self.db.rows(REVENTS, {"renewal_id": renewal_id}),
            "documents": await self.db.rows(RDOCS, {"renewal_id": renewal_id}),
        }
        await self.db.delete_row(RENEWALS, renewal_id)
        await self._notify(row)
        return payload

    async def undo_delete(self, payload: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        row = dict(payload["renewal"])
        await self._require_plan(row["plan_id"], actor)
        if row["maint_object_id"] and await self.db.row(MOBJECTS, row["maint_object_id"]) is None:
            row["maint_object_id"] = None
        await self.db.restore_rows(RENEWALS, [row])
        await self.db.restore_rows(REVENTS, payload["events"])
        await self.db.restore_rows(RDOCS, payload["documents"])
        await self._notify(row)
        return {"restored": [row["id"]]}

    # ------------------------------------------------------------------
    # Renewing, keeping and cancelling
    # ------------------------------------------------------------------
    async def _change(self, row: Mapping[str, Any], changes: dict[str, Any], kind: str | None, actor: Actor) -> dict[str, Any]:
        """Apply a one-tap change with its history line. Returns what :meth:`undo_change` needs."""
        event_id = None
        async with self.db.transaction():
            await self.db.tx_update_row(RENEWALS, row["id"], changes)
            if kind is not None:
                event = await self.db.tx_insert_row(
                    REVENTS,
                    {
                        "renewal_id": row["id"],
                        "kind": kind,
                        "due_date": row["due_date"],
                        "next_date": changes.get("due_date"),
                        "amount": changes.get("amount", row["amount"]) if kind == RENEWED else None,
                        "user_id": actor.user_id,
                        "user_name": actor.user_name,
                        "person_entity_id": actor.person,
                    },
                )
                event_id = event["id"]
        await self._notify(row)
        return {"id": row["id"], "before": {key: row[key] for key in changes}, "after": changes, "event_id": event_id}

    async def undo_change(self, payload: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        async with self._lock:
            row, _plan = await self._require(payload["id"], actor)
            # ``alerted`` moves on by itself when a reminder goes out; that doesn't stand in the way.
            if any(row[key] != value for key, value in payload["after"].items() if key != "alerted"):
                raise PlannerError("undo_expired", "It has changed since")
            await self.db.update_row(RENEWALS, row["id"], dict(payload["before"]))
            if payload["event_id"]:
                await self.db.delete_row(REVENTS, payload["event_id"])
        await self._notify(row)
        return {"restored": [row["id"]]}

    async def renew(
        self, renewal_id: str, actor: Actor, *, due: str | None = None, next_date: Any = None, amount: Any = _UNSET
    ) -> dict[str, Any]:
        """Mark it renewed: on to its next date (or ``next_date``, which a one-off needs), at a new price if there is one."""
        async with self._lock:
            row, plan = await self._require_current(renewal_id, actor, due)
            changes: dict[str, Any] = {}
            if next_date:
                changes["due_date"] = changes["anchor_date"] = self._date(next_date, "The new date")
                if changes["due_date"] <= row["due_date"]:
                    raise _invalid("The new date has to be later than the current one")
            else:
                following = r.next_due(row, self.planner.today())
                if following is None:
                    raise _invalid("Pick the date it's good until now")
                changes["due_date"] = following.isoformat()
            if amount is not _UNSET:
                changes["amount"] = _money(amount)
            changes["alerted"] = r.already_reached({**row, **changes}, self.planner.now_local(), self.clock(plan), whole_day=True)
            return await self._change(row, changes, RENEWED, actor)

    async def keep(self, renewal_id: str, actor: Actor, *, due: str | None = None) -> dict[str, Any]:
        """Decided to keep it this time: no more reminders about the last day to cancel until the next due date."""
        async with self._lock:
            row, _plan = await self._require_current(renewal_id, actor, due)
            return await self._change(row, {"kept_for": row["due_date"]}, None, actor)

    async def cancel(self, renewal_id: str, actor: Actor, *, due: str | None = None) -> dict[str, Any]:
        """It was cancelled (or isn't needed any more): stop tracking it, but keep it under *Ended*."""
        async with self._lock:
            row, _plan = await self._require_current(renewal_id, actor, due)
            changes = {"status": RENEWAL_CANCELLED, "ended_on": self.planner.today().isoformat()}
            return await self._change(row, changes, CANCELLED, actor)

    async def resume(self, renewal_id: str, actor: Actor, *, next_date: Any = None) -> dict[str, Any]:
        """Track an ended one again, from ``next_date`` or its next date that isn't past."""
        async with self._lock:
            row, plan = await self._require(renewal_id, actor)
            if row["status"] == RENEWAL_ACTIVE:
                raise PlannerError("conflict", f"{row['title']} is already being tracked")
            today = self.planner.today()
            changes: dict[str, Any] = {"status": RENEWAL_ACTIVE, "ended_on": None}
            if next_date:
                changes["due_date"] = changes["anchor_date"] = self._date(next_date, "The new date")
            elif row["due_date"] < today.isoformat():
                following = r.next_due(row, today)
                if following is None:
                    raise _invalid("Pick the date it's good until now")
                changes["due_date"] = following.isoformat()
            changes["alerted"] = r.already_reached({**row, **changes}, self.planner.now_local(), self.clock(plan))
            return await self._change(row, changes, RESUMED, actor)

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------
    async def add_document(self, data: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        row, _plan = await self._require(data.get("renewal_id"), actor)
        if len(await self.db.rows(RDOCS, {"renewal_id": row["id"]})) >= MAX_DOCUMENTS:
            raise _invalid(f"A renewal can hold {MAX_DOCUMENTS} files and links")
        record: dict[str, Any] = {"renewal_id": row["id"], "created_by": actor.label}
        if data.get("kind") == "link":
            url = _link(data.get("url"))
            if url is None:
                raise _invalid("A link needs a URL")
            record.update(kind="link", url=url, title=_line(data.get("title")) or urlsplit(url).netloc[:MAX_NAME])
        else:
            sha = str(data.get("sha256") or "")
            if not _SHA_RE.match(sha):
                raise _invalid("Unknown file")
            filename = _line(data.get("filename")) or "file"
            record.update(
                kind="file",
                sha256=sha,
                filename=filename,
                content_type=str(data.get("content_type") or "application/octet-stream"),
                size=int(data.get("size") or 0),
                title=_line(data.get("title")) or filename,
            )
        document = await self.db.insert_row(RDOCS, record)
        await self._notify(row)
        return document

    async def document(self, doc_id: str, actor: Actor) -> dict[str, Any]:
        document = await self.db.row(RDOCS, doc_id)
        if document is None:
            raise _not_found()
        await self._require(document["renewal_id"], actor)
        return document

    async def delete_document(self, doc_id: str, actor: Actor) -> dict[str, Any]:
        document = await self.document(doc_id, actor)
        await self.db.delete_row(RDOCS, doc_id)
        await self._notify((await self._require(document["renewal_id"], actor))[0])
        return {"document": document}

    async def undo_document(self, payload: Mapping[str, Any], actor: Actor) -> dict[str, Any]:
        document = payload["document"]
        row, _plan = await self._require(document["renewal_id"], actor)
        await self.db.restore_rows(RDOCS, [document])
        await self._notify(row)
        return {"restored": [document["id"]]}

    # ------------------------------------------------------------------
    # Upkeep
    # ------------------------------------------------------------------
    async def _active(self, plan_ids: Iterable[str]) -> list[dict[str, Any]]:
        return await self.db.rows(RENEWALS, {"plan_id": list(plan_ids), "status": RENEWAL_ACTIVE})

    async def roll_over(self) -> int:
        """Move autopay renewals whose date has passed to the next one, and end warranties that ran out."""
        today = self.planner.today()
        moved: list[dict[str, Any]] = []
        async with self._lock:
            plans = [p["id"] for p in await self.db.list_plans() if p["archetype"] == ARCHETYPE_RENEWALS]
            for row in await self._active(plans):
                due = parse_date(row["due_date"])
                if due is None or due >= today:
                    continue
                if r.runs_out_quietly(row):
                    changes = {"status": RENEWAL_EXPIRED, "ended_on": row["due_date"]}
                    events = [{"kind": EXPIRED, "due_date": row["due_date"]}]
                elif row["autopay"] and (following := r.next_due(row, today)) is not None:
                    changes = {"due_date": following.isoformat()}
                    passed = [due, *r.due_dates(row, due + timedelta(days=1), today - timedelta(days=1)), following]
                    events = [
                        {"kind": RENEWED_AUTO, "due_date": day.isoformat(), "next_date": after.isoformat(), "amount": row["amount"]}
                        for day, after in pairwise(passed)
                    ][-CATCH_UP_LOG:]
                else:
                    continue
                async with self.db.transaction():
                    await self.db.tx_update_row(RENEWALS, row["id"], changes)
                    for event in events:
                        await self.db.tx_insert_row(REVENTS, {**event, "renewal_id": row["id"], "user_name": SYSTEM.user_name})
                moved.append(row)
        for row in moved:
            await self._notify(row)
        return len(moved)

    async def tick(self) -> list[dict[str, Any]]:
        """Once a minute: move dates along and return the reminders to send now, each at most once.

        They're marked before they're returned: a failing notify service must not repeat them every minute.
        """
        await self.roll_over()
        now = self.planner.now_local()
        today = now.date()
        alerts: list[dict[str, Any]] = []
        plans = {p["id"]: p for p in await self.db.list_plans() if p["archetype"] == ARCHETYPE_RENEWALS and not p["is_template"]}
        for row in await self._active(plans):
            plan = plans[row["plan_id"]]
            stage, marker = r.due_stage(row, now, self.clock(plan))
            if marker is None:
                continue
            await self.db.update_row(RENEWALS, row["id"], {"alerted": marker}, touch=False)
            if stage is None:
                continue
            status = r.status_of(row, today)
            alerts.append(
                {
                    "renewal": row,
                    "plan": plan,
                    "target": self.target(row, plan),
                    "message": r.alert_message(row, today, (plan.get("settings") or {}).get("currency") or "$"),
                    "event": {
                        "renewal_id": row["id"],
                        "plan_id": row["plan_id"],
                        "title": row["title"],
                        "category": row["category"],
                        "stage": stage.name,
                        "due_date": row["due_date"],
                        "days_left": status.days_left,
                        "cancel_by": status.cancel_by.isoformat() if r.can_still_cancel(row, today) and status.cancel_by else None,
                        "autopay": row["autopay"],
                    },
                }
            )
        return alerts

    async def calendar_rows(self, plan_id: str) -> list[dict[str, Any]]:
        return await self._active([plan_id])
