"""Chore points: what a finished task is worth, and the words for reward requests (pure logic).

Points are off until an administrator turns them on. A chore earns its own number of points, or the
household's usual number when it's on a chore list and has none of its own. Anything else (to-dos, projects,
maintenance) only earns when it was given points. Private lists, shopping, packing, wishlists, renewals and
checklist items never do.

Two bonuses can come on top, for a chore that is worth something: one for taking a chore that wasn't
assigned to anybody, and one each time a repeating chore was done on time so many times in a row.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .const import ARCHETYPE_DAILY, ARCHETYPE_MAINTENANCE, ARCHETYPE_PROJECTS, ARCHETYPE_QUICK
from .reminders import ANDROID_ALERT

EARNING = (ARCHETYPE_QUICK, ARCHETYPE_DAILY, ARCHETYPE_PROJECTS, ARCHETYPE_MAINTENANCE)
MAX_TASK_POINTS = 10_000
MAX_COST = 1_000_000
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "chore_points": 5,
    "claim_bonus": 0,
    "streak_bonus": 0,
    "streak_every": 7,
    "people": [],  # who collects points; empty is the whole household
    "notify": True,  # ask administrators, and tell people the answer, on their phones
}
_LIMITS = {
    "chore_points": (0, 1000, "Points for a chore"),
    "claim_bonus": (0, 1000, "The extra for taking a chore"),
    "streak_bonus": (0, 1000, "The extra for a streak"),
    "streak_every": (2, 365, "The length of a streak"),
}
PERSON_RE = re.compile(r"^person\.[a-z0-9_]{1,250}$")
CLAIMED = "claimed"  # in a task's ``extra``: who took it while it was up for grabs

ACTION_APPROVE = "TASKDRAGON_REWARD_OK_"
ACTION_DECLINE = "TASKDRAGON_REWARD_NO_"
_ACTION_RE = re.compile(r"^TASKDRAGON_REWARD_(OK|NO)_([A-Za-z0-9-]{1,64})$")


def whole(value: Any, low: int, high: int, label: str) -> int:
    """``value`` as a whole number within the limits, or a ``ValueError`` that can be shown."""
    try:
        number = int(value)
        exact = number == float(value)
    except (TypeError, ValueError, OverflowError):
        exact = False
    if not exact or isinstance(value, bool):
        raise ValueError(f"{label} must be a whole number")
    if not low <= number <= high:
        raise ValueError(f"{label} must be between {low} and {high:,}")
    return number


def clean_points(value: Any) -> int | None:
    """A task's own points: 0 means it never earns any, ``None`` that it goes by the household's number."""
    return None if value in (None, "") else whole(value, 0, MAX_TASK_POINTS, "Points")


def clean_people(value: Any) -> list[str]:
    people = list(dict.fromkeys(str(person) for person in value or []))
    if len(people) > 50 or not all(PERSON_RE.match(person) for person in people):
        raise ValueError("Pick people from the household")
    return people


def clean_settings(changes: Mapping[str, Any], current: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings with ``changes`` applied; unknown keys are dropped."""
    out = {**DEFAULTS, **{k: v for k, v in (current or {}).items() if k in DEFAULTS}}
    for key, value in changes.items():
        if key in ("enabled", "notify"):
            out[key] = bool(value)
        elif key == "people":
            out[key] = clean_people(value)
        elif key in _LIMITS:
            out[key] = whole(value, *_LIMITS[key])
    return out


def task_points(task: Mapping[str, Any], plan: Mapping[str, Any] | None, settings: Mapping[str, Any]) -> int:
    """What finishing the task earns, without bonuses."""
    if not plan or plan.get("is_private") or plan.get("is_template") or plan.get("archetype") not in EARNING or task.get("parent_uid"):
        return 0
    own = task.get("points")
    if own is not None:
        return int(own)
    return int(settings["chore_points"]) if plan["archetype"] == ARCHETYPE_DAILY else 0


def up_for_grabs(task: Mapping[str, Any], person: str) -> bool:
    """Whether ``person`` picked this one up: nobody was assigned, or they claimed it when nobody was."""
    assigned = list(task.get("assigned_to") or [])
    return not assigned or (assigned == [person] and (task.get("extra") or {}).get(CLAIMED) == person)


@dataclass(frozen=True)
class Award:
    base: int
    claim: int = 0
    streak: int = 0
    in_a_row: int = 0

    @property
    def total(self) -> int:
        return self.base + self.claim + self.streak

    def detail(self) -> dict[str, int]:
        """What the total is made of, when it's more than the chore itself."""
        out = {"base": self.base}
        if self.claim:
            out["claim"] = self.claim
        if self.streak:
            out |= {"streak": self.streak, "in_a_row": self.in_a_row}
        return out if len(out) > 1 else {}


def award(
    task: Mapping[str, Any], plan: Mapping[str, Any] | None, person: str | None, settings: Mapping[str, Any], *, streak: int = 0
) -> Award | None:
    """What ``person`` earns for finishing the task now, or ``None``. ``streak`` counts this time too."""
    if not settings["enabled"] or not person:
        return None
    base = task_points(task, plan, settings)
    if base <= 0:
        return None
    every = int(settings["streak_every"])
    row = streak > 0 and streak % every == 0 and int(settings["streak_bonus"]) > 0
    return Award(
        base=base,
        claim=int(settings["claim_bonus"]) if up_for_grabs(task, person) else 0,
        streak=int(settings["streak_bonus"]) if row else 0,
        in_a_row=streak if row else 0,
    )


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def count(points: int) -> str:
    return f"{points:,} point{'' if abs(points) == 1 else 's'}"


def request_message(name: str, title: str, cost: int, left: int) -> tuple[str, str]:
    """For administrators, when somebody asks for a reward. ``left`` is what remains if it's granted."""
    return f"{name} would like: {title}", f"It costs {count(cost)}, which leaves {name} {count(left)}."


def answer_message(title: str, cost: int, granted: bool, balance: int) -> tuple[str, str]:
    """For the person who asked."""
    if granted:
        return f"Yes to {title}", f"{count(cost)} used. You have {count(balance)} left."
    return f"Not this time: {title}", f"You keep your {count(cost)} and have {count(balance)}."


def notification_data(entry_id: str, link: str, *, ask: bool) -> dict[str, Any]:
    """Companion-app data: a newer message about the same request replaces the older one."""
    data: dict[str, Any] = {**ANDROID_ALERT, "tag": f"taskdragon-reward-{entry_id}", "group": "taskdragon", "url": link, "clickAction": link}
    if ask:
        data["actions"] = [{"action": ACTION_APPROVE + entry_id, "title": "Approve"}, {"action": ACTION_DECLINE + entry_id, "title": "Decline"}]
    return data


def parse_action(action: Any) -> tuple[str, bool] | None:
    """The request a notification button is about, and whether it says yes."""
    match = _ACTION_RE.match(action) if isinstance(action, str) else None
    return (match.group(2), match.group(1) == "OK") if match else None


def fair_share(counts: Sequence[int]) -> float:
    """What everybody would have done with the work split evenly."""
    return round(sum(counts) / len(counts), 1) if counts else 0.0
