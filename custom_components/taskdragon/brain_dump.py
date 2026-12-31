"""Brain-dump parser: free text / voice -> structured planner actions.

``async_parse`` first tries the configured Assist conversation agent (normally
a local LLM) with :data:`PROMPT_TEMPLATE`; if no agent is configured, the call
fails, or the reply is not valid JSON, the deterministic :func:`parse_with_rules`
parser is used instead.

Actions normally have one of two shapes::

    {"type": "task", "summary": ..., "plan_id": ..., "due_date": "YYYY-MM-DD"|None,
     "due_time": "HH:MM"|None, "time_of_day_bucket": ..., "context_tags": [...],
     "assigned_to": [...], "priority": ..., "estimated_minutes": int|None}
    {"type": "shopping", "name": ..., "quantity": str|None, "category": ..., "plan_id": ...}

A repeating task also has ``recurrence_rule``, and a shopping item named with a day ("buy
flowers tomorrow") has ``due_date``. Things added to a wishlist or pantry list by name are
``{"type": "wishlist"|"pantry", "name": ..., "plan_id": ...}``.

The module does not import Home Assistant; ``hass`` is only used for its
service registry, so the parsing logic is unit-testable on its own.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .const import (
    AISLE_HARDWARE,
    AISLES,
    ARCHETYPE_DAILY,
    ARCHETYPE_HOARD,
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_PANTRY,
    ARCHETYPE_PROJECTS,
    ARCHETYPE_RENEWALS,
    ARCHETYPE_SHOPPING,
    BUCKETS,
    CONTEXT_TAGS,
    PRIORITIES,
    ROLE_CHORES,
    ROLE_GROCERIES,
    ROLE_HARDWARE,
)
from .recurrence import first_calendar_occurrence, next_calendar_occurrence, validate_rrule
from .units import categorize_parsed, clean_name, parse_item

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass
class BrainDumpContext:
    """What the parser needs to know about the household."""

    now: datetime  # local, aware
    plans: Sequence[Mapping[str, Any]]
    people: Sequence[Mapping[str, Any]] = field(default_factory=list)  # {entity_id, name}
    speaker: str | None = None  # person entity of whoever is talking

    @property
    def today(self) -> date:
        return self.now.date()

    def plan_for_role(self, role: str) -> Mapping[str, Any] | None:
        for plan in self.plans:
            if (plan.get("settings") or {}).get("role") == role and not plan.get("is_template"):
                return plan
        return None

    def first_plan(self, archetype: str) -> Mapping[str, Any] | None:
        for plan in self.plans:
            if plan.get("archetype") == archetype and not plan.get("is_template"):
                return plan
        return None

    def plan_by_name(self, text: str) -> Mapping[str, Any] | None:
        needle = text.strip().lower()
        if not needle:
            return None
        for plan in self.plans:
            if str(plan.get("name", "")).lower() == needle or plan.get("id") == text:
                return plan
        for plan in self.plans:
            name = str(plan.get("name", "")).lower()
            if needle in name or name in needle:
                return plan
        return None

    def grocery_plan(self) -> Mapping[str, Any] | None:
        return self.plan_for_role(ROLE_GROCERIES) or self.first_plan(ARCHETYPE_SHOPPING)

    def hardware_plan(self) -> Mapping[str, Any] | None:
        return self.plan_for_role(ROLE_HARDWARE)

    def chores_plan(self) -> Mapping[str, Any] | None:
        return (
            self.plan_for_role(ROLE_CHORES)
            or self.first_plan(ARCHETYPE_DAILY)
            or self.first_plan(ARCHETYPE_PROJECTS)
            or self.first_plan(ARCHETYPE_MAINTENANCE)
        )


# ---------------------------------------------------------------------------
# Deterministic parser
# ---------------------------------------------------------------------------
_VERBS = (
    "remind", "add", "put", "buy", "get", "grab", "pick", "schedule", "call", "text", "email",
    "clean", "fix", "make", "book", "order", "pay", "take", "wash", "mow", "water", "feed",
    "change", "replace", "set up", "we need", "need to", "i need", "don't forget", "dont forget",
    "return", "drop off", "move", "start", "finish", "vacuum", "sweep", "mop", "organize",
    "install", "paint", "repair", "bring", "check", "cancel", "renew", "send", "write", "prep",
    "cook", "bake", "plan", "ask", "tell", "remember", "we're out", "we are out", "i have to",
    "empty", "fold", "unload", "load", "trim", "rake", "shovel", "sign up", "register",
)
_VERB_ALT = "|".join(re.escape(v) for v in sorted(_VERBS, key=len, reverse=True))
_SPLIT_RE = re.compile(
    rf"\s*(?:[;\n]+|(?<=[a-z0-9])\.\s+|,?\s+and\s+(?:then\s+|also\s+)?(?=(?:{_VERB_ALT})\b)|,?\s+(?:and\s+)?then\s+|,?\s+also\s+)",
    re.IGNORECASE,
)

# Verbs that are also things to buy: "buy milk and water" is one list, "buy milk and water the plants" is not.
_BUYABLE_VERBS = r"water|paint|trim|feed|book"
_BUYABLE_TOOLS = rf"{_BUYABLE_VERBS}|mop|rake|shovel|vacuum"
_BUYABLE_COMPOUNDS = (
    r"paint\s*(?:brush(?:es)?|rollers?|trays?|tape|thinner|remover|cans?|chips|sticks?)|"
    r"water\s*(?:melons?|bottles?|filters?|balloons?|jugs?|guns?|chestnuts?|crackers?|pitchers?|softener\s+salt)|"
    r"book\s*(?:bags?|ends?|shelf|shelves|covers?)|vacuum\s+(?:bags?|filters?|belts?|cleaners?|sealers?)|"
    r"trim\s+(?:boards?|nails?|paint)|mop\s+(?:heads?|buckets?|pads?|refills?)"
)
_NOUN_END = r"\s*(?:$|[,;.!?&\n]|(?:and|or|plus|for|from|at|to|on|today|tonight|tomorrow|this|next|every|asap)\b)"
_BUYING_RE = re.compile(r"\b(?:buy|purchase|add|out of|low on|need(?!s?\s+to\b))\b", re.IGNORECASE)
_FETCHING_RE = re.compile(r"\b(?:get|grab|pick\s+up)\b", re.IGNORECASE)
_BOUGHT_NEXT_RE = re.compile(rf"(?:(?:{_BUYABLE_TOOLS}){_NOUN_END}|(?:{_BUYABLE_COMPOUNDS})\b)", re.IGNORECASE)
_FETCHED_NEXT_RE = re.compile(rf"(?:(?:{_BUYABLE_VERBS}){_NOUN_END}|(?:{_BUYABLE_COMPOUNDS})\b)", re.IGNORECASE)

_COMPOUND_ITEMS = (
    "salt and pepper", "mac and cheese", "macaroni and cheese", "half and half", "peanut butter and jelly",
    "nuts and bolts", "sour cream and onion", "bread and butter", "oil and vinegar", "pork and beans",
    "cookies and cream", "franks and beans",
)

_LIST_RE = re.compile(
    r"^(?:please\s+)?(?:add|put)\s+(?P<items>.+?)\s+(?:to|on|onto|in)\s+(?:the\s+|my\s+|our\s+)?"
    r"(?P<list>[\w'&/\- ]+?)\s+list\s*$",
    re.IGNORECASE,
)
_TODO_LIST_RE = re.compile(
    r"^(?:please\s+)?(?:add|put)\s+(?P<task>.+?)\s+(?:to|on|onto)\s+(?:the\s+|my\s+|our\s+)?"
    r"(?:to-?do|todo|task|chore)s?(?:\s+list)?\s*$",
    re.IGNORECASE,
)
_NEED_RE = re.compile(
    r"^(?:we\s+|i\s+)?(?:need(?!\s+to\b)(?:\s+more)?|are out of|'re out of|ran out of|re out of|are low on|'re low on|are running low on)\s+(?P<items>.+)$",
    re.IGNORECASE,
)
_WERE_OUT_RE = re.compile(r"^we(?:'re| are)\s+(?:out of|low on|running low on)\s+(?P<items>.+)$", re.IGNORECASE)
_BUY_RE = re.compile(r"^(?:please\s+)?(?:buy|purchase)\s+(?P<items>.+?)(?:\s+(?:at|from)\s+the\s+store)?$", re.IGNORECASE)
_GET_STORE_RE = re.compile(
    r"^(?:please\s+)?(?:get|grab|pick up)\s+(?P<items>.+?)\s+(?:at|from)\s+the\s+(?:grocery\s+)?store$",
    re.IGNORECASE,
)
_BARE_ADD_RE = re.compile(r"^(?:please\s+)?add\s+(?P<items>.+)$", re.IGNORECASE)

_LEAD_INS = re.compile(
    r"^(?:please\s+|hey\s+|ok(?:ay)?\s+|so\s+)*(?:"
    r"(?P<self>remind me to|remind me|don't forget to|dont forget to|do not forget to|i need to|i have to|"
    r"i've got to|i gotta|i should|i must|remember to|i want to|make sure i)"
    r"|(?:we need to|we have to|we should|need to|todo:?|to-do:?|to do:?|task:?)"
    r")\s+",
    re.IGNORECASE,
)
_ASSIGN_LEAD_RE = re.compile(r"^(?:please\s+)?(?P<verb>remind|ask|tell|have|get)\s+(?P<rest>\S.*)$", re.IGNORECASE)
# "remind Sam tomorrow to ...": the day may come before the "to".
_WHEN_THEN_TO_RE = re.compile(r"^(?:today|tonight|tomorrow|on|at|by|in|this|next|every|each)\b.*?\sto\s+\w", re.IGNORECASE)
_FOR_NAME_RE = re.compile(r"\s+for\s+(?P<name>[A-Z][\w'-]*)\s*$")

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_ALT = r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
_PART_ALT = r"morning|afternoon|evening|night|tonight"
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_ALT = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "couple": 2, "a couple": 2, "a couple of": 2, "few": 3, "a few": 3,
}
_NUMBER_ALT = r"\d+|a couple(?:\s+of)?|a few|an?|one|two|three|four|five|six|seven|eight|nine|ten"
# "today's paper" and "Friday's party" name a thing; they don't say when.
_NOT_OWNER = r"(?!'s?\b)"
_ARTICLE_BEFORE_RE = re.compile(r"\b(?:the|a|an|some|my|our|your|full|more)\s*$", re.IGNORECASE)
# What can follow a lone number that is a time ("at 3 downtown") and what can't ("around 5 people").
_COUNTED_NEXT_RE = re.compile(r"\s+(?:people|kids|men|women|percent|feet|inches|degrees|of|more|other|different|(?!sharp)[a-z]{2,}s)\b", re.IGNORECASE)

_CONTEXT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Errand": (
        "pick up", "drop off", "return", "errand", "store", "menards", "home depot", "lowe's", "lowes",
        "costco", "target", "walmart", "aldi", "post office", "bank", "pharmacy", "dry cleaner",
        "hardware store", "grocery", "mall", "dmv", "library",
    ),
    "Garage/Yard": (
        "garage", "yard", "lawn", "mow", "garden", "gutter", "driveway", "deck", "shed", "rake",
        "leaves", "snow", "weed", "hedge", "patio", "fence", "sprinkler", "grill", "smoker", "car",
        "tire", "workbench", "compost", "trash cans", "bins",
    ),
    "Computer": (
        "email", "online", "order", "website", "pay the", "pay bill", "bill", "computer", "laptop",
        "print", "renew", "spreadsheet", "zoom", "amazon", "password", "backup", "update the",
        "register", "sign up", "book a", "reservation", "invoice", "taxes",
    ),
    "Indoor": (
        "clean", "vacuum", "dust", "laundry", "dishes", "dishwasher", "kitchen", "bathroom", "bedroom",
        "closet", "organize", "fold", "mop", "sweep", "toilet", "shower", "fridge", "pantry",
        "sheets", "bed", "living room", "basement", "attic", "windows", "wipe",
    ),
}
_DIY_WORDS = (
    "2x4", "2x6", "lumber", "plywood", "menards", "home depot", "lowe's", "lowes", "drywall", "build",
    "install", "shelf", "shelves", "deck", "framing", "paint the", "stain", "tile", "workbench",
    "project", "screws", "sand the", "caulk",
)
_MAINTENANCE_WORDS = (
    "furnace", "filter", "hvac", "smoke detector", "co detector", "water heater", "oil change",
    "gutters", "dryer vent", "septic", "water softener", "salt the softener", "chimney", "ac unit",
    "air conditioner", "sump pump", "batteries in",
)


_AND, _AMP, _DOT = "\ue000", "\ue001", "\ue002"


def _protect_compounds(text: str) -> str:
    for phrase in _COMPOUND_ITEMS:
        first, second = phrase.split(" and ")
        pattern = rf"\b{re.escape(first)}(?:\s+and\s+|\s*&\s*){re.escape(second)}\b"
        text = re.sub(pattern, lambda m: re.sub(r"\band\b", _AND, m.group(0), flags=re.IGNORECASE).replace("&", _AMP), text, flags=re.IGNORECASE)
    return text


def _restore_compounds(text: str) -> str:
    return text.replace(_AND, "and").replace(_AMP, "&").replace(_DOT, ".")


def _tidy(text: str) -> str:
    """Plain quotes and spaces (phones type curly ones), and no full stops that don't end a sentence."""
    text = re.sub("[\u2018\u2019\u02bc\u2032]", "'", text)
    text = re.sub("[\u201c\u201d]", '"', text)
    text = re.sub("[\u00a0\u2007\u202f]", " ", text)
    # "9 a.m. tomorrow" goes on, "9 a.m. Buy milk" is a new sentence.
    later = rf"(?=\s+(?:{_WEEKDAY_ALT}|{_MONTH_ALT}|today|tonight|tomorrow|[a-z0-9]))"
    text = re.sub(rf"\b([AaPp])\.\s?([Mm])\.{later}", r"\1\2", text)
    text = re.sub(r"\b([AaPp])\.\s?([Mm])\b", r"\1\2", text)
    text = re.sub(r"\b(Dr|Mr|Mrs|Ms|Mx|Prof|Rev|St|Mt|Ft|Sgt|Capt)\.(?=\s+\w)", rf"\1{_DOT}", text, flags=re.IGNORECASE)
    return re.sub(r"(\d\s*(?:lbs?|oz|qts?|pts?|gals?|tbsp|tsp|pkgs?|doz|ct|ft|in|hrs?|mins?|approx))\.(?=\s+[a-z])", r"\1", text)


def _same_list(before: str, separator: str, after: str) -> bool:
    """Whether "... and water" goes on with the things to buy instead of starting a chore."""
    if not re.fullmatch(r",?\s+and\s+", separator, re.IGNORECASE):
        return False
    if _BUYING_RE.search(before) and _BOUGHT_NEXT_RE.match(after):
        return True
    return bool(_FETCHING_RE.search(before) and _FETCHED_NEXT_RE.match(after))


def split_clauses(text: str) -> list[str]:
    """Split a multi-intent utterance into clauses."""
    protected = _protect_compounds(_tidy(text).strip())
    parts, start = [], 0
    for match in _SPLIT_RE.finditer(protected):
        if _same_list(protected[start : match.start()], match.group(0), protected[match.end() :]):
            continue
        parts.append(protected[start : match.start()])
        start = match.end()
    parts.append(protected[start:])
    parts = [_restore_compounds(p.strip(" ,.")) for p in parts]
    return [p for p in parts if p]


def split_items(text: str) -> list[str]:
    """Split ``"milk, eggs and bread"`` into separate items. M&Ms is one item, "milk & eggs" is two."""
    protected = _protect_compounds(text)
    pieces = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+|\s+&\s*|\s*&\s+|\s+plus\s+", protected)
    items = []
    for piece in pieces:
        piece = _restore_compounds(piece).strip(" .")
        piece = re.sub(r"^(?:some|more|a|an|the)\s+", "", piece, flags=re.IGNORECASE)
        if piece:
            items.append(piece)
    return items


def _next_weekday(today: date, weekday: int, *, allow_today: bool) -> date:
    delta = (weekday - today.weekday()) % 7
    if delta == 0 and not allow_today:
        delta = 7
    return today + timedelta(days=delta)


def _weekday_index(token: str) -> int:
    token = token.lower()[:3]
    return [w[:3] for w in WEEKDAYS].index(token)


def _bucket_from_part(part: str | None) -> str | None:
    if not part:
        return None
    part = part.lower()
    if part in ("night", "tonight", "evening"):
        return "evening"
    return part if part in BUCKETS else None


@dataclass
class _DateInfo:
    due_date: date | None = None
    due_time: str | None = None
    bucket: str | None = None


def _upcoming(today: date, month: int, day: int) -> date | None:
    """The next time this day of the year comes round (February 29 can be years away)."""
    for year in range(today.year, today.year + 9):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    return None


def extract_when(text: str, today: date, now: datetime | None = None) -> tuple[str, _DateInfo]:
    """Pull date/time phrases out of ``text``; returns (remaining text, info).

    ``now`` is needed for "in 30 minutes". A handler that returns ``False`` found something
    that only looks like a date ("the sun room", "1/2 gallon"); those words stay.
    """
    info = _DateInfo()

    def cut(pattern: str, handler) -> None:
        nonlocal text
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            if handler(match) is not False:
                text = (text[: match.start()] + " " + text[match.end():]).strip()
                return

    def on_today(m: re.Match) -> None:
        info.due_date = today
        info.bucket = _bucket_from_part(m.group("part")) or ("evening" if m.group(0).lower().strip().endswith("tonight") else info.bucket)

    def on_tomorrow(m: re.Match) -> None:
        info.due_date = today + timedelta(days=1)
        info.bucket = _bucket_from_part(m.group("part")) or info.bucket

    def on_weekday(m: re.Match) -> bool | None:
        rel = (m.group("rel") or "").lower().strip()
        if m.group("day").lower() in ("sun", "sat", "wed") and not rel and not m.group("pre"):
            # Also ordinary words: a day only where one can stand ("dinner sat at 6"), not in "the sun room".
            rest = text[m.end("day"):]
            if _ARTICLE_BEFORE_RE.search(text[: m.start()]) or not re.match(
                rf"\s*(?:$|[,.!?;:]|(?:at|by|around|in\s+the|noon|{_PART_ALT})\b|\d)", rest, re.IGNORECASE
            ):
                return False
        index = _weekday_index(m.group("day"))
        day = _next_weekday(today, index, allow_today=rel == "this")
        # "next Friday" said on a Tuesday means Friday of next week, not this one.
        if rel == "next" and day.isocalendar()[:2] == today.isocalendar()[:2]:
            day += timedelta(days=7)
        info.due_date = day
        info.bucket = _bucket_from_part(m.group("part")) or info.bucket
        return None

    def on_weekend(m: re.Match) -> bool | None:
        if not m.group("pre") and not m.group("rel") and text[m.end():].strip(" ,.!?"):
            return False  # "pack the weekend bag"
        info.due_date = today if today.weekday() >= 5 else _next_weekday(today, 5, allow_today=True)
        if (m.group("rel") or "").lower() == "next" and today.weekday() >= 5:
            info.due_date = _next_weekday(today, 5, allow_today=False)
        return None

    def on_next_week(_m: re.Match) -> None:
        info.due_date = _next_weekday(today, 0, allow_today=False)

    def on_in(m: re.Match) -> bool | None:
        raw = re.sub(r"\s+", " ", m.group("n").lower())
        unit = m.group("unit").lower()
        half = raw == "half an"
        count = 1 if half else int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 1)
        if unit.startswith(("min", "h")):
            if now is None or (half and not unit.startswith("h")) or count > 10_000:
                return False
            minutes = 30 if half else count * (60 if unit.startswith("h") else 1)
            moment = now + timedelta(minutes=minutes)
            info.due_date = moment.date()
            set_time(moment.hour, moment.minute)
            return None
        if half or count > 3650:
            return False
        if unit.startswith("month"):
            months = today.year * 12 + today.month - 1 + count
            for day in range(today.day, 27, -1):  # January 31 + 1 month is the last day of February
                try:
                    info.due_date = date(months // 12, months % 12 + 1, day)
                    return None
                except ValueError:
                    continue
            info.due_date = date(months // 12, months % 12 + 1, min(today.day, 28))
            return None
        info.due_date = today + timedelta(days=count * (7 if unit.startswith("week") else 1))
        return None

    def on_numeric_date(m: re.Match) -> bool | None:
        month, day = int(m.group("m")), int(m.group("d"))
        rest = text[m.end():]
        if not m.group("pre") and not m.group("y"):
            # "1/2 gallon of milk", "1 1/2 cups" and 3/4" plywood are amounts.
            words = re.match(r"\s+(?!(?:at|by|from|for|about|with|and|in|to|noon|due)\b|(?:" + _PART_ALT + r")\b)[a-z]", rest, re.IGNORECASE)
            if re.search(r"\d\s+$", text[: m.start()]) or re.match(r"\s*[\"\u2033]|-[a-z]", rest, re.IGNORECASE) or (month < day and words):
                return False
        if m.group("y"):
            year = int(m.group("y"))
            try:
                info.due_date = date(year + 2000 if year < 100 else year, month, day)
            except ValueError:
                return False
        else:
            found = _upcoming(today, month, day)
            if found is None:
                return False
            info.due_date = found
        info.bucket = _bucket_from_part(m.group("part")) or info.bucket
        return None

    def on_month_date(m: re.Match) -> bool | None:
        month, day = MONTHS.index(m.group("mon").lower()[:3]) + 1, int(m.group("d"))
        if m.group("mon").lower() in ("march", "may") and not m.group("pre") and _COUNTED_NEXT_RE.match(text[m.end("d"):]):
            return False  # "march 3 miles"
        if m.group("y"):
            try:
                found = date(int(m.group("y")), month, day)
            except ValueError:
                return False
        else:
            found = _upcoming(today, month, day)
        if found is None:
            return False
        info.due_date = found
        info.bucket = _bucket_from_part(m.group("part")) or info.bucket
        return None

    def set_time(hour: int, minute: int) -> None:
        info.due_time = f"{hour:02d}:{minute:02d}"
        info.bucket = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"

    def on_time(m: re.Match) -> bool | None:
        if info.due_time:
            return False
        hour = int(m.group("h"))
        minute = int(m.group("min") or 0)
        meridiem = (m.group("ampm") or "").lower().replace(".", "")
        if not meridiem and not m.group("min") and (
            _COUNTED_NEXT_RE.match(text[m.end():]) or re.search(r"\blook(?:ing)?\s+$", text[: m.start()], re.IGNORECASE)
        ):
            return False  # "look at 2 houses", "around 5 people"
        if meridiem.startswith("p") and hour < 12:
            hour += 12
        elif meridiem.startswith("a") and hour == 12:
            hour = 0
        elif not meridiem and 1 <= hour <= 7:
            hour += 12  # "at 5" almost always means 5 PM
        if hour > 23 or minute > 59:
            return False
        set_time(hour, minute)
        return None

    def on_plain_clock(m: re.Match) -> bool | None:
        # "tomorrow 7:30", but not the 3:16 in a title.
        if info.due_date is None and int(m.group("h")) < 13:
            return False
        return on_time(m)

    def on_noon(m: re.Match) -> bool | None:
        if not m.group("pre") and text[m.end():].strip(" ,.!?"):
            return False  # "buy midnight snacks"
        word = m.group(0).lower()
        info.due_time = "12:00" if "noon" in word else "00:00"
        info.bucket = "afternoon" if "noon" in word else info.bucket
        return None

    def on_part(m: re.Match) -> None:
        info.bucket = _bucket_from_part(m.group("part"))

    part = rf"(?:\s+(?:in\s+the\s+)?(?P<part>{_PART_ALT})\b{_NOT_OWNER})?"
    clock_ampm = r"\s*(?P<ampm>a\.?m\.?|p\.?m\.?)"
    cut(rf"\b(?:by\s+|on\s+)?(?:today|this\s+(?P<part>{_PART_ALT}))\b{_NOT_OWNER}|\btonight\b{_NOT_OWNER}(?P<x>)", on_today)
    cut(rf"\b(?:by\s+)?tomorrow\b{_NOT_OWNER}{part}", on_tomorrow)
    cut(rf"\b(?P<pre>on\s+|by\s+|over\s+)?(?:(?P<rel>this|next)\s+|the\s+)?weekend\b{_NOT_OWNER}", on_weekend)
    cut(rf"\bnext\s+week\b{_NOT_OWNER}", on_next_week)
    cut(rf"\b(?P<pre>on\s+|by\s+)?(?:(?P<rel>this|next|coming)\s+)?(?P<day>{_WEEKDAY_ALT})\b{_NOT_OWNER}{part}", on_weekday)
    cut(rf"\bin\s+(?:about\s+)?(?P<n>half\s+an|{_NUMBER_ALT})\s+(?P<unit>minutes?|mins?|hours?|hrs?|days?|weeks?|months?)\b", on_in)
    cut(rf"(?<![\d/.])\b(?P<pre>on\s+|by\s+|due\s+)?(?P<m>1[0-2]|0?[1-9])/(?P<d>3[01]|[12]\d|0?[1-9])(?:/(?P<y>\d{{4}}|\d{{2}}))?\b(?!/){part}", on_numeric_date)
    cut(rf"\b(?P<pre>on\s+|by\s+)?(?P<mon>{_MONTH_ALT})\b\.?\s+(?P<d>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?\b(?:,?\s+(?P<y>20\d\d)\b)?{part}", on_month_date)
    cut(
        rf"\b(?:at|by|around)\s+(?P<h>1[0-2]|0?\d|1\d|2[0-3])(?::(?P<min>[0-5]\d))?(?:{clock_ampm})?(?:\s*o'?clock)?(?=\s|$|[,.!?])",
        on_time,
    )
    cut(rf"(?<![\d:/.$-])\b(?P<h>1[0-2]|0?[1-9])(?::(?P<min>[0-5]\d))?{clock_ampm}(?=\s|$|[,.!?])", on_time)
    cut(r"(?<![\d:/.$-])\b(?P<h>[01]?\d|2[0-3]):(?P<min>[0-5]\d)\b(?![:\d])(?P<ampm>)", on_plain_clock)
    cut(rf"\b(?P<pre>(?:at|by|around)\s+)?(?:noon|midnight)\b{_NOT_OWNER}", on_noon)
    cut(rf"\b(?:in\s+the\s+|at\s+)(?P<part>{_PART_ALT})\b{_NOT_OWNER}", on_part)
    return re.sub(r"\s{2,}", " ", text).strip(" ,."), info


@dataclass
class _Repeat:
    rule: str
    bucket: str | None = None


_DAY_LIST = rf"(?:{_WEEKDAY_ALT})s?\b(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*)(?:{_WEEKDAY_ALT})s?\b)*"
_FULL_DAYS = r"(?:mon|tues|wednes|thurs|fri|satur|sun)days"
_UNIT_FREQ = {"day": "DAILY", "week": "WEEKLY", "month": "MONTHLY", "year": "YEARLY"}
_ADVERB_RULES = {
    "daily": "FREQ=DAILY", "nightly": "FREQ=DAILY", "weekly": "FREQ=WEEKLY", "biweekly": "FREQ=WEEKLY;INTERVAL=2",
    "monthly": "FREQ=MONTHLY", "yearly": "FREQ=YEARLY", "annually": "FREQ=YEARLY",
}


def _by_day(days: str) -> str:
    found = {_weekday_index(token) for token in re.findall(rf"\b(?:{_WEEKDAY_ALT})(?=s?\b)", days, re.IGNORECASE)}
    return "BYDAY=" + ",".join(_WEEKDAY_CODES[index] for index in sorted(found))


def extract_repeat(text: str) -> tuple[str, _Repeat | None]:
    """Pull "every Tuesday", "every 2 weeks", "daily" ... out of ``text``."""
    every = r"\b(?:every|each)\s+(?:single\s+)?"
    part = rf"(?:\s+(?P<part>{_PART_ALT})\b)?"
    attempts = (
        (r"\b(?:on\s+)?the\s+(?P<dom>\d{1,2})(?:st|nd|rd|th)\s+(?:day\s+)?(?:of\s+)?(?:every|each|the)\s+month\b", "dom"),
        (rf"{every}month\s+on\s+the\s+(?P<dom>\d{{1,2}})(?:st|nd|rd|th)\b", "dom"),
        (rf"{every}other\s+(?P<unit>day|week|month|year)\b", "other"),
        (rf"{every}other\s+(?P<days>{_DAY_LIST}){part}", "other_days"),
        (rf"{every}(?P<n>\d{{1,3}}|two|three|four|five|six|seven|eight|nine|ten)\s+(?P<unit>day|week|month|year)s\b", "count"),
        (rf"{every}(?:week|work|business\s+)day\b{part}|\b(?:on\s+)?weekdays\b(?P<x>)", "weekdays"),
        (rf"{every}weekend\b|\b(?:on\s+)?weekends\b", "weekend"),
        (rf"{every}(?P<unit>day|week|month|year)\b{_NOT_OWNER}", "unit"),
        (rf"{every}(?P<part>morning|afternoon|evening|night)\b{_NOT_OWNER}", "part"),
        (rf"{every}(?P<days>{_DAY_LIST}){_NOT_OWNER}{part}", "days"),
        (rf"\b(?:on\s+)?(?P<days>{_FULL_DAYS}(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*){_FULL_DAYS})*)\b{part}", "days"),
        (rf"(?<!twice )(?<!the )(?<!a )(?<!my )(?<!our )\b(?P<adverb>{'|'.join(_ADVERB_RULES)})(?=\s*$|\s+(?:at|around|by|on|starting)\b)", "adverb"),
    )
    for pattern, kind in attempts:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        found = match.groupdict()
        bucket = _bucket_from_part(found.get("part"))
        unit = _UNIT_FREQ.get((found.get("unit") or "").lower())
        if kind == "dom":
            if not 1 <= int(found["dom"]) <= 31:
                continue
            rule = f"FREQ=MONTHLY;BYMONTHDAY={int(found['dom'])}"
        elif kind == "other":
            rule = f"FREQ={unit};INTERVAL=2"
        elif kind == "count":
            count = int(found["n"]) if found["n"].isdigit() else _NUMBER_WORDS[found["n"].lower()]
            if count < 1:
                continue
            rule = f"FREQ={unit};INTERVAL={count}" if count > 1 else f"FREQ={unit}"
        elif kind == "weekdays":
            rule = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
        elif kind == "weekend":
            rule = "FREQ=WEEKLY;BYDAY=SA"
        elif kind == "unit":
            rule = f"FREQ={unit}"
        elif kind == "part":
            rule = "FREQ=DAILY"
        elif kind == "adverb":
            rule = _ADVERB_RULES[found["adverb"].lower()]
            bucket = "evening" if found["adverb"].lower() == "nightly" else None
        else:
            rule = f"FREQ=WEEKLY;{'INTERVAL=2;' if kind == 'other_days' else ''}{_by_day(found['days'])}"
        text = (text[: match.start()] + " " + text[match.end():]).strip()
        return re.sub(r"\s{2,}", " ", text).strip(" ,."), _Repeat(rule, bucket)
    return text, None


def _trailing_when(text: str, ctx: BrainDumpContext) -> tuple[str, str]:
    """Split "flowers tomorrow at 5" into ("flowers", "tomorrow at 5"); the second part is empty without a date."""
    words = text.split()
    for index in range(1, len(words)):
        tail = " ".join(words[index:])
        if re.fullmatch(r"\d+/\d+", tail) or _ARTICLE_BEFORE_RE.search(" ".join(words[:index])):
            continue  # "plywood 3/4", "something for the sun"
        rest, repeat = extract_repeat(tail)
        rest, when = extract_when(rest, ctx.today, ctx.now)
        if not rest and (repeat or when.due_date or when.due_time or when.bucket):
            return re.sub(r"\s+(?:on|by|at|for)$", "", " ".join(words[:index]).strip(" ,.")), tail
    return text, ""


def _detect_tags(text: str) -> list[str]:
    lowered = f" {text.lower()} "
    tags = []
    for tag in CONTEXT_TAGS:
        for keyword in _CONTEXT_KEYWORDS.get(tag, ()):
            if re.search(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", lowered):
                tags.append(tag)
                break
    if "Garage/Yard" in tags and "Indoor" in tags:
        tags.remove("Indoor")
    return tags


def _detect_priority(text: str) -> tuple[str, str]:
    priority = "none"
    patterns = (
        (r"\b(?:urgent(?:ly)?|asap|right away|immediately)\b|!{2,}", "urgent"),
        (r"\b(?:high priority|important)\b", "high"),
        (r"\blow priority\b|\bwhenever\b|\bsomeday\b", "low"),
    )
    for pattern, value in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            priority = value
            text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
            break
    return re.sub(r"\s{2,}", " ", text).strip(" ,.!"), priority


_HOURS_RE = r"(?P<h>\d+(?:\.\d+)?|half\s+an|an?)\s*(?:(?:hours?|hrs?)\b|h(?=\b|\d))(?P<half>\s+and\s+a\s+half\b)?(?:\s*(?:and\s+)?(?P<hm>\d{1,2})\s*(?:minutes?|mins?|m)\b)?"
_MINUTES_RE = r"(?P<m>\d+)(?:\s*(?:minutes?|mins?)|m)\b"
_ESTIMATE_RE = re.compile(
    r"\(?(?P<pre>\b(?:(?:it\s+)?(?:should\s+|will\s+)?takes?\s+(?:me\s+)?(?:about\s+|around\s+)?|for\s+(?:about\s+|around\s+)?|about\s+|around\s+)|~\s*)?"
    rf"(?<![\d./:$-])(?:\d+\s*-\s*)?(?:{_HOURS_RE}|{_MINUTES_RE})\)?",
    re.IGNORECASE,
)


def _detect_estimate(text: str) -> tuple[str, int | None]:
    # "1 1/2 hours", "1/2 hour" and "1½ hours" are 1.5, 0.5 and 1.5.
    text = re.sub(
        r"(?<![\d/.])(?:(\d+)\s*)?(?:(?<!\d)1/2|½)(?=\s*(?:hours?|hrs?)\b)", lambda m: f"{int(m.group(1) or 0)}.5", text, flags=re.IGNORECASE
    )
    for match in _ESTIMATE_RE.finditer(text):
        hours = (match.group("h") or "").lower()
        if hours and not hours[0].isdigit() and not match.group("pre"):
            continue  # "happy an hour": words only count after "takes" or "for"
        if re.search(r"\b(?:in|every|each|within|after|last|past|next)\s+$", text[: match.start()], re.IGNORECASE):
            continue
        if hours:
            value = 0.5 if hours.startswith("half") else float(hours) if hours[0].isdigit() else 1.0
            minutes = round((value + (0.5 if match.group("half") else 0)) * 60) + int(match.group("hm") or 0)
        else:
            minutes = int(match.group("m"))
        if not 1 <= minutes <= 10_000:
            continue
        text = (text[: match.start()] + " " + text[match.end():]).strip()
        return re.sub(r"\s{2,}", " ", text).strip(" ,."), minutes
    if re.search(r"\b(?:quick|quickly|real quick)\b", text, re.IGNORECASE):
        return re.sub(r"\b(?:real\s+)?quick(?:ly)?\b", " ", text, flags=re.IGNORECASE).strip(" ,."), 5
    return text, None


def _match_person(name: str, ctx: BrainDumpContext) -> str | None:
    lowered = name.lower()
    for person in ctx.people:
        full = str(person.get("name") or "").lower()
        if full == lowered or full.split(" ")[0] == lowered or person.get("entity_id") == f"person.{lowered}":
            return str(person["entity_id"])
    return None


def _route_task(summary: str, ctx: BrainDumpContext) -> Mapping[str, Any] | None:
    lowered = summary.lower()
    if any(word in lowered for word in _DIY_WORDS):
        plan = ctx.first_plan(ARCHETYPE_PROJECTS) or ctx.hardware_plan()
        if plan:
            return plan
    if any(word in lowered for word in _MAINTENANCE_WORDS):
        plan = ctx.first_plan(ARCHETYPE_MAINTENANCE)
        if plan:
            return plan
    return ctx.chores_plan()


def _shopping_plan_for(list_hint: str | None, category: str, ctx: BrainDumpContext) -> Mapping[str, Any] | None:
    if list_hint:
        hint = list_hint.lower().strip()
        if re.search(r"hardware|menards|home depot|lowe", hint):
            plan = ctx.hardware_plan() or ctx.plan_by_name(hint)
            if plan:
                return plan
        if re.search(r"grocer|shopping|food|store", hint):
            plan = ctx.grocery_plan()
            if plan:
                return plan
        plan = ctx.plan_by_name(hint)
        if plan and plan.get("archetype") == ARCHETYPE_SHOPPING:
            return plan
    if category == AISLE_HARDWARE and ctx.hardware_plan():
        return ctx.hardware_plan()
    return ctx.grocery_plan()


def _shopping_actions(items_text: str, list_hint: str | None, ctx: BrainDumpContext, day: str = "") -> list[dict[str, Any]]:
    actions = []
    _, when = extract_when(day, ctx.today, ctx.now)
    due = {"due_date": when.due_date.isoformat()} if when.due_date else {}
    for raw in split_items(items_text):
        parsed = parse_item(raw)
        if not parsed.name:
            continue
        category = categorize_parsed(parsed)
        plan = _shopping_plan_for(list_hint, category, ctx)
        actions.append(
            {
                "type": "shopping",
                "name": parsed.name,
                "quantity": parsed.raw_quantity if parsed.quantity is not None else None,
                "category": category,
                "plan_id": plan.get("id") if plan else None,
                **due,
            }
        )
    return actions


def _assigned_to_someone(text: str, ctx: BrainDumpContext) -> tuple[str, str] | None:
    """("person.sam", "take out the trash") for "Remind Sam to take out the trash", in any case."""
    match = _ASSIGN_LEAD_RE.match(text)
    if not match:
        return None
    words = match.group("rest").split()
    for count in (2, 1):
        name, rest = " ".join(words[:count]), " ".join(words[count:])
        person = _match_person(name.rstrip(","), ctx) if rest and name.lower() not in ("me", "us", "the", "a", "my") else None
        if not person:
            continue
        told = re.match(r"(?:to|about)\s+(?P<what>\S.*)$", rest, re.IGNORECASE)
        if told:
            return person, told.group("what")
        # "remind Sam tomorrow to ..." and "have Sam mow the lawn", but not "get Sam a present".
        if _WHEN_THEN_TO_RE.match(rest) or (match.group("verb").lower() == "have" and name[0].isupper()):
            return person, rest
    return None


def _task_action(clause: str, ctx: BrainDumpContext) -> dict[str, Any] | None:
    assigned: list[str] = []
    text = clause.strip()
    someone = _assigned_to_someone(text, ctx)
    if someone:
        assigned.append(someone[0])
        text = someone[1]
    lead = _LEAD_INS.match(text)
    if lead:
        if lead.group("self") and ctx.speaker and not assigned:
            assigned.append(ctx.speaker)
        text = text[lead.end():]
    for_match = _FOR_NAME_RE.search(text)
    if for_match:
        person = _match_person(for_match.group("name"), ctx)
        if person:
            assigned = [person]
            text = text[: for_match.start()]

    text, priority = _detect_priority(text)
    text, repeat = extract_repeat(text)
    text, estimate = _detect_estimate(text)
    text, when = extract_when(text, ctx.today, ctx.now)
    text = text.strip(" ,.")
    if lead or someone or not re.match(r"(?:to|that)\b", clause.strip(), re.IGNORECASE):
        text = re.sub(r"^(?:to|that)\s+", "", text, flags=re.IGNORECASE)  # "remind me tomorrow to ..."
    text = re.sub(r"\s+(?:on|by|at)$", "", text)
    if repeat or estimate or when.due_date or when.due_time:
        text = re.sub(r"(?:\s+(?:on|by|at|due|before|until|for|starting|beginning|from|and|it))+$", "", text, flags=re.IGNORECASE)
    summary = clean_name(text)
    if not summary:
        return None
    plan = _route_task(summary, ctx)
    if repeat:
        _first_due(repeat, when, plan, ctx)
    return {
        "type": "task",
        "summary": summary,
        "plan_id": plan.get("id") if plan else None,
        "due_date": when.due_date.isoformat() if when.due_date else None,
        "due_time": when.due_time,
        "time_of_day_bucket": when.bucket or "anytime",
        "context_tags": _detect_tags(clause),
        "assigned_to": assigned,
        "priority": priority,
        "estimated_minutes": estimate,
        **({"recurrence_rule": repeat.rule} if repeat else {}),
    }


def _first_due(repeat: _Repeat, when: _DateInfo, plan: Mapping[str, Any] | None, ctx: BrainDumpContext) -> None:
    """Give a repeating task its first date. Maintenance works out its own from the interval."""
    when.bucket = when.bucket or repeat.bucket
    if when.due_date is not None or (plan and plan.get("archetype") == ARCHETYPE_MAINTENANCE):
        return
    when.due_date = first_calendar_occurrence(repeat.rule, ctx.today, ctx.today)
    if when.due_time and when.due_date == ctx.today and time.fromisoformat(when.due_time) <= ctx.now.time():
        when.due_date = next_calendar_occurrence(repeat.rule, ctx.today, ctx.today)


def _named_items(items: str, plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Things added by name to a wishlist or pantry list, which don't hold tasks."""
    kind = "wishlist" if plan.get("archetype") == ARCHETYPE_HOARD else "pantry"
    return [{"type": kind, "name": clean_name(item), "plan_id": plan.get("id")} for item in split_items(items) if clean_name(item)]


def _spell_out_list(clause: str, ctx: BrainDumpContext) -> str:
    """"to my wishlist", "add rice to the pantry" and "add milk to groceries" -> "... wish list", "... pantry list", "... groceries list"."""
    shops = {"groceries", "grocery", "shopping"} | {str(p.get("name", "")).strip().lower() for p in ctx.plans if p.get("archetype") == ARCHETYPE_SHOPPING}
    names = "|".join(re.escape(name) for name in sorted(shops, key=len, reverse=True) if name and not name.endswith("list"))
    clause = re.sub(rf"^((?:please\s+)?(?:add|put)\s.+?\s(?:to|on|onto)\s+(?:(?:the|my|our)\s+)?(?:{names}))$", r"\1 list", clause, flags=re.IGNORECASE)
    clause = re.sub(r"\b(to|on|onto|in)\s+((?:the|my|our)\s+)?wishlist$", r"\1 \2wish list", clause, flags=re.IGNORECASE)
    return re.sub(r"^((?:please\s+)?add\s.+\sto\s+(?:the|my|our)\s+pantry)$", r"\1 list", clause, flags=re.IGNORECASE)


def parse_with_rules(text: str, ctx: BrainDumpContext) -> list[dict[str, Any]]:
    """Deterministic multi-intent parser used when no LLM agent is available."""
    actions: list[dict[str, Any]] = []

    def add_task(words: str, plan: Mapping[str, Any] | None = None) -> None:
        action = _task_action(words, ctx)
        if action:
            if plan is not None:
                action["plan_id"] = plan.get("id")
            actions.append(action)

    for clause in split_clauses(text):
        clause = clause.strip()
        # "... to the chores list tomorrow": the day can come after the list.
        body, day = _trailing_when(clause, ctx)
        clause, body = _spell_out_list(clause, ctx), _spell_out_list(body, ctx)
        todo = _TODO_LIST_RE.match(clause) or _TODO_LIST_RE.match(body)
        if todo:
            add_task(todo.group("task") if todo.string == clause else f"{todo.group('task')} {day}")
            continue
        list_match = _LIST_RE.match(clause) or _LIST_RE.match(body)
        if list_match:
            hint, items = list_match.group("list"), list_match.group("items")
            after = "" if list_match.string == clause else day
            target = ctx.plan_by_name(hint)
            if target is not None and target.get("archetype") in (ARCHETYPE_HOARD, ARCHETYPE_PANTRY):
                actions.extend(_named_items(items, target))
            elif target is not None and target.get("archetype") == ARCHETYPE_RENEWALS:
                add_task(clause)  # a renewal needs a date and more, so the words are kept as a task
            elif target is not None and target.get("archetype") not in (ARCHETYPE_SHOPPING, None):
                # "add mow the lawn to the chores list" -> a task in that plan
                add_task(f"{items} {after}".strip(), target)
            else:
                actions.extend(_shopping_actions(items, hint, ctx, after))
            continue
        for pattern in (_WERE_OUT_RE, _NEED_RE, _GET_STORE_RE, _BUY_RE):
            match = pattern.match(body)
            if match:
                if extract_repeat(day)[1]:
                    add_task(clause)  # "buy milk every Friday" is a chore that comes back
                else:
                    actions.extend(_shopping_actions(match.group("items"), None, ctx, day))
                break
        else:
            bare = _BARE_ADD_RE.match(clause)
            if bare and not _LEAD_INS.match(clause):
                clause = bare.group("items")
                when = extract_when(clause, ctx.today, ctx.now)[1]
                if when.due_date is None and when.due_time is None and not extract_repeat(clause)[1] and len(clause.split()) <= 6:
                    actions.extend(_shopping_actions(clause, None, ctx))
                    continue
            add_task(clause)
    return actions


# ---------------------------------------------------------------------------
# LLM path
# ---------------------------------------------------------------------------
PROMPT_TEMPLATE = """You are the parser for a household planner. Convert the user's brain dump into JSON.
Respond with ONLY a JSON object, no prose, no code fences, of this exact shape:
{{"actions": [ ... ]}}

Each action is one of:
1. A task:
{{"type": "task", "summary": "<short imperative title without date words>", "plan_id": "<one of the plan ids below>",
 "due_date": "YYYY-MM-DD" or null, "due_time": "HH:MM" (24h) or null,
 "time_of_day_bucket": "anytime"|"morning"|"afternoon"|"evening",
 "context_tags": subset of ["Indoor", "Garage/Yard", "Computer", "Errand"],
 "assigned_to": list of person entity ids from the people below (use the speaker for "remind me"/"I need to"),
 "priority": "none"|"low"|"medium"|"high"|"urgent", "estimated_minutes": integer or null,
 "recurrence_rule": null, or an RRULE for "every ..." such as "FREQ=WEEKLY;BYDAY=TU" (due_date is then the first one)}}
2. A shopping item:
{{"type": "shopping", "name": "<item name>", "quantity": "<amount and unit>" or null,
 "category": one of {aisles}, "plan_id": "<a shopping plan id below>"}}

Rules:
- Split multi-intent sentences into separate actions; split "milk, eggs and bread" into separate shopping items.
- Hardware / lumber / DIY errands go to the projects plan if one exists; hardware shopping items go to the hardware list.
- Resolve relative dates against today: {today} ({weekday}). "Saturday" means the next upcoming Saturday.
- Never invent plan ids or person ids.

Plans:
{plans}

People (speaker: {speaker}):
{people}

Brain dump:
{text}
"""


def build_prompt(text: str, ctx: BrainDumpContext) -> str:
    plans = "\n".join(
        f"- id={plan.get('id')} name={plan.get('name')!r} archetype={plan.get('archetype')}"
        + (f" role={(plan.get('settings') or {}).get('role')}" if (plan.get("settings") or {}).get("role") else "")
        for plan in ctx.plans
        if not plan.get("is_template") and plan.get("archetype") != ARCHETYPE_RENEWALS
    )
    people = "\n".join(f"- {person.get('entity_id')} ({person.get('name')})" for person in ctx.people) or "- none"
    return PROMPT_TEMPLATE.format(
        aisles=json.dumps(list(AISLES)),
        today=ctx.today.isoformat(),
        weekday=ctx.today.strftime("%A"),
        plans=plans or "- none",
        speaker=ctx.speaker or "unknown",
        people=people,
        text=text.strip(),
    )


def extract_json(reply: str) -> Any:
    """Find and decode the first JSON object/array in an LLM reply."""
    fenced = re.search(r"```(?:json)?\s*(.+?)```", reply, re.DOTALL)
    if fenced:
        reply = fenced.group(1)
    start_candidates = [i for i in (reply.find("{"), reply.find("[")) if i >= 0]
    if not start_candidates:
        raise ValueError("no JSON found in reply")
    start = min(start_candidates)
    end = max(reply.rfind("}"), reply.rfind("]"))
    if end <= start:
        raise ValueError("no JSON found in reply")
    return json.loads(reply[start : end + 1])


def _valid_date(value: Any) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def _valid_rule(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 400:
        return None
    try:
        return validate_rrule(value)
    except ValueError:
        return None


def _valid_time(value: Any) -> str | None:
    if not value:
        return None
    match = re.match(r"^(\d{1,2}):(\d{2})", str(value))
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return None
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def normalize_llm_actions(payload: Any, ctx: BrainDumpContext) -> list[dict[str, Any]]:
    """Validate LLM output against the schema, repairing what can be repaired."""
    raw_actions = payload.get("actions") if isinstance(payload, Mapping) else payload
    if not isinstance(raw_actions, list):
        raise ValueError("'actions' must be a list")
    plan_ids = {str(plan.get("id")): plan for plan in ctx.plans}
    people = {str(person.get("entity_id")) for person in ctx.people}
    actions: list[dict[str, Any]] = []
    for raw in raw_actions:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("type") or "").lower()
        if kind in ("shopping", "shopping_item", "add_shopping_item", "grocery"):
            name = clean_name(str(raw.get("name") or raw.get("summary") or ""))
            if not name:
                continue
            parsed = parse_item(name)
            category = raw.get("category") if raw.get("category") in AISLES else categorize_parsed(parsed)
            plan = plan_ids.get(str(raw.get("plan_id")))
            if plan is not None and plan.get("archetype") in (ARCHETYPE_HOARD, ARCHETYPE_PANTRY):
                actions.extend(_named_items(name, plan))
                continue
            if plan is None or plan.get("archetype") != ARCHETYPE_SHOPPING:
                plan = _shopping_plan_for(None, str(category), ctx)
            quantity = raw.get("quantity")
            actions.append(
                {
                    "type": "shopping",
                    "name": parsed.name or name,
                    "quantity": str(quantity).strip() if quantity not in (None, "", 0) else parsed.raw_quantity,
                    "category": category,
                    "plan_id": plan.get("id") if plan else None,
                }
            )
        elif kind in ("task", "create_task", "todo", "reminder"):
            summary = clean_name(str(raw.get("summary") or raw.get("title") or ""))
            if not summary:
                continue
            plan = plan_ids.get(str(raw.get("plan_id")))
            if plan is not None and plan.get("archetype") in (ARCHETYPE_HOARD, ARCHETYPE_PANTRY):
                actions.extend(_named_items(summary, plan))
                continue
            if plan is None or plan.get("archetype") in (ARCHETYPE_SHOPPING, ARCHETYPE_RENEWALS):
                plan = _route_task(summary, ctx)
            rule = _valid_rule(raw.get("recurrence_rule"))
            estimate = raw.get("estimated_minutes")
            try:
                estimate = int(estimate) if estimate not in (None, "") else None
            except (TypeError, ValueError):
                estimate = None
            actions.append(
                {
                    "type": "task",
                    "summary": summary,
                    "plan_id": plan.get("id") if plan else None,
                    "due_date": _valid_date(raw.get("due_date")),
                    "due_time": _valid_time(raw.get("due_time")),
                    "time_of_day_bucket": raw.get("time_of_day_bucket") if raw.get("time_of_day_bucket") in BUCKETS else "anytime",
                    "context_tags": [t for t in raw.get("context_tags") or [] if t in CONTEXT_TAGS],
                    "assigned_to": [p for p in raw.get("assigned_to") or [] if p in people],
                    "priority": raw.get("priority") if raw.get("priority") in PRIORITIES else "none",
                    "estimated_minutes": estimate,
                    **({"recurrence_rule": rule} if rule else {}),
                }
            )
    return actions


def _speech_from_response(response: Any) -> str:
    if not isinstance(response, Mapping):
        return ""
    inner = response.get("response", response)
    speech = (inner or {}).get("speech") or {}
    plain = speech.get("plain") or {}
    return str(plain.get("speech") or "")


async def async_parse(
    hass: HomeAssistant,
    text: str,
    ctx: BrainDumpContext,
    agent_id: str | None,
) -> tuple[list[dict[str, Any]], str]:
    """Parse a brain dump. Returns ``(actions, engine)`` where engine is ``llm`` or ``rules``."""
    text = (text or "").strip()
    if not text:
        return [], "rules"
    if agent_id:
        try:
            response = await hass.services.async_call(
                "conversation",
                "process",
                {"text": build_prompt(text, ctx), "agent_id": agent_id},
                blocking=True,
                return_response=True,
            )
            reply = _speech_from_response(response)
            actions = normalize_llm_actions(extract_json(reply), ctx)
            if actions:
                return actions, "llm"
            _LOGGER.debug("LLM brain dump returned no actions; falling back to rules: %s", reply)
        except Exception as err:  # noqa: BLE001 - any agent failure falls back to the rules parser
            _LOGGER.warning("Brain dump via %s failed (%s); using the rules parser", agent_id, err)
    return parse_with_rules(text, ctx), "rules"
