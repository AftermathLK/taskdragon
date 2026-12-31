"""Kitchen logic: Mealie prep-timeline rules and leftover naming (pure logic).

Prep rules come from three places, merged per recipe:

* **Recipe tags** shaped ``<action>-<hours>h`` (``thaw-36h``, ``brine-24h``).
* **Recipe extras / notes / description** containing ``taskdragon: thaw 36h, smoker 4h``
  or ``lead time: thaw 36h``.
* **Configured rules** (one per line): ``<tag or keyword> => <hours> | <template>``.
  A configured rule overrides the hours and wording for a matching tag.

Templates may use ``{recipe}``, ``{meat}`` and ``{action}``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .const import AISLE_MEAT
from .migration import LEGACY_PREP_MARKERS
from .units import categorize

DEFAULT_TEMPLATES: dict[str, str] = {
    "thaw": "Move {meat} from freezer to fridge to thaw for {recipe}",
    "defrost": "Move {meat} from freezer to fridge to thaw for {recipe}",
    "brine": "Start the brine for {recipe}",
    "marinate": "Start marinating {meat} for {recipe}",
    "smoker": "Prep rub and fire up smoker for {recipe}",
    "smoke": "Prep rub and fire up smoker for {recipe}",
    "soak": "Soak the beans for {recipe}",
    "rise": "Start the dough for {recipe}",
    "proof": "Start the dough for {recipe}",
    "dough": "Start the dough for {recipe}",
    "dry-rub": "Apply dry rub to {meat} for {recipe}",
    "rub": "Apply rub to {meat} for {recipe}",
    "temper": "Take {meat} out of the fridge to temper for {recipe}",
    "preheat": "Preheat the oven for {recipe}",
    "slow-cooker": "Load the slow cooker for {recipe}",
    "crockpot": "Load the slow cooker for {recipe}",
}

_TAG_RE = re.compile(r"^(?P<action>[a-z][a-z\- ]*?)[\s_-]*(?P<hours>\d+(?:\.\d+)?)[\s_-]*(?P<unit>h|hr|hrs|hour|hours|m|min|mins|d|day|days|minute|minutes)$")
_INLINE_RE = re.compile(
    r"(?P<action>[a-z][a-z\-]*(?:\s[a-z\-]+)?)\s*[:=]?\s*(?P<hours>\d+(?:\.\d+)?)\s*(?P<unit>h|hr|hrs|hour|hours|m|min|mins|d|day|days|minute|minutes)\b",
    re.IGNORECASE,
)
_INLINE_MARKERS = re.compile(r"(?:taskdragon|omniplan|lead[\s-]?times?|prep[\s-]?ahead)\s*[:\-]\s*(?P<body>[^\n]+)", re.IGNORECASE)

# Steps that need a head start. Other tags with a time in them ("Under 30 min", "Keeps 3 days") only describe the recipe.
KNOWN_ACTIONS = frozenset(DEFAULT_TEMPLATES) | {
    "dry-brine", "rest", "chill", "refrigerate", "freeze", "cool", "ferment", "cure", "age", "pickle", "steep", "infuse",
    "autolyse", "sprout", "season", "sous-vide",
}
_OWN_ACTION_TAG_RE = re.compile(r"[a-z][a-z\-]*?[-_]?\d+(?:\.\d+)?(?:h|d)")
_DESCRIBES_RE = re.compile(
    r"\b(?:under|over|less|than|within|keeps?|lasts?|good|ready|up|about|max|maximum|minimum|total|takes?|serves?|cooks?|prep|bakes?|"
    r"active|hands|quick|easy|only|in|time|freezes?|meals?|dinners?|weeknight)\b"
)
_FILLER_RE = re.compile(r"(?:[\s-]+(?:for|at|least|about|around|overnight|the|it))+$")

MEAT_WORDS = (
    "brisket", "pork shoulder", "pork butt", "pork loin", "tenderloin", "chuck roast", "short rib",
    "ribs", "turkey", "whole chicken", "chicken thighs", "chicken breasts", "chicken wings", "chicken",
    "steak", "ribeye", "sirloin", "ground beef", "beef", "pork chops", "pork", "lamb", "salmon",
    "shrimp", "fish", "sausage", "venison", "ham", "duck",
)


# "chicken broth" in a pork stew is nothing to thaw.
_NOT_MEAT_RE = re.compile(
    r"\b(?:broth|stock|bouillon|consomm[eé]|base|seasoning|rub|spice|sauce|gravy|drippings|fat|lard|powder|cubes?|flavou?r(?:ed|ing)?|gelatine?|masala)\b"
)


@dataclass(frozen=True)
class PrepRule:
    """A configured or discovered lead-time rule."""

    key: str  # stable identifier (e.g. "thaw")
    hours: float
    template: str | None = None
    match: str | None = None  # tag/keyword this rule matches, for configured rules


@dataclass(frozen=True)
class PrepStep:
    """A concrete prep task to create for a scheduled meal."""

    key: str
    hours: float
    summary: str
    due: datetime


def _to_hours(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit.startswith("m"):
        return value / 60.0
    if unit.startswith("d"):
        return value * 24.0
    return value


def parse_configured_rules(text: str | None) -> list[PrepRule]:
    """Parse ``tag => hours | template`` lines from the options flow."""
    rules: list[PrepRule] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=>" not in line:
            continue
        match_part, _, rest = line.partition("=>")
        hours_part, _, template = rest.partition("|")
        try:
            hours = float(hours_part.strip().rstrip("hH"))
        except ValueError:
            continue
        match = match_part.strip().lower()
        if not match:
            continue
        key = _TAG_RE.match(match)
        rule_key = key.group("action").strip().replace(" ", "-") if key else re.sub(r"[^a-z0-9]+", "-", match).strip("-")
        rules.append(PrepRule(key=rule_key, hours=hours, template=template.strip() or None, match=match))
    return rules


def _action(raw: str) -> tuple[str, bool]:
    """The step's key and whether it is a known one: "then marinate for" is ``marinate``."""
    words = _FILLER_RE.sub("", raw.strip().lower())
    for candidate in (words, re.split(r"\s+", words)[-1]):
        key = re.sub(r"[\s-]+", "-", candidate)
        if key in KNOWN_ACTIONS:
            return key, True
    return re.sub(r"[\s-]+", "-", words), False


def _tag_names(recipe: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for tag in recipe.get("tags") or []:
        if isinstance(tag, Mapping):
            for field in ("slug", "name"):
                if tag.get(field):
                    names.append(str(tag[field]).strip().lower())
        elif tag:
            names.append(str(tag).strip().lower())
    for category in recipe.get("recipeCategory") or []:
        if isinstance(category, Mapping) and category.get("slug"):
            names.append(str(category["slug"]).strip().lower())
    return list(dict.fromkeys(names))


def _recipe_texts(recipe: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    if recipe.get("description"):
        texts.append(str(recipe["description"]))
    for note in recipe.get("notes") or []:
        if isinstance(note, Mapping):
            texts.append(f"{note.get('title') or ''}: {note.get('text') or ''}")
    extras = recipe.get("extras") or {}
    if isinstance(extras, Mapping):
        for key, value in extras.items():
            texts.append(f"{key}: {value}")
    return texts


def discover_rules(recipe: Mapping[str, Any], configured: Sequence[PrepRule]) -> list[PrepRule]:
    """Return the prep rules that apply to a recipe (one per action key, longest lead first)."""
    found: dict[str, PrepRule] = {}
    tags = _tag_names(recipe)
    texts = _recipe_texts(recipe)
    haystack = " ".join([str(recipe.get("name") or ""), *texts]).lower()

    # 1. Configured rules match a tag exactly; keyword rules ("brisket") may also match the text.
    for rule in configured:
        if not rule.match:
            continue
        keyword_rule = _TAG_RE.match(rule.match) is None
        if rule.match in tags or (keyword_rule and re.search(rf"\b{re.escape(rule.match)}\b", haystack)):
            found.setdefault(rule.key, rule)

    # 2. Any other tag shaped like "<action>-<N>h": a known step in any spelling, or one of your own in just that shape.
    own = {rule.key for rule in configured}
    for tag in tags:
        parsed = _TAG_RE.match(tag)
        if parsed:
            action, known = _action(parsed.group("action"))
            if not known and action not in own and (
                not _OWN_ACTION_TAG_RE.fullmatch(tag) or _DESCRIBES_RE.search(action.replace("-", " "))
            ):
                continue
            hours = _to_hours(float(parsed.group("hours")), parsed.group("unit"))
            found.setdefault(action, PrepRule(key=action, hours=hours))

    # 3. Recipe-specific lead times written in notes/extras win over generic hours.
    for text in texts:
        key, _, value = text.partition(":")
        key = key.strip().lower()
        bodies = [(m.group("body"), False) for m in _INLINE_MARKERS.finditer(text)]
        if key in ("taskdragon", "taskdragon_prep", *LEGACY_PREP_MARKERS, "prep", "lead_time", "lead time"):
            bodies.append((value, key == "prep"))  # a note titled "Prep" is ordinary text: only known steps count
        for body, only_known in bodies:
            for inline in _INLINE_RE.finditer(body):
                action, known = _action(inline.group("action"))
                if only_known and not known and action not in own:
                    continue
                hours = _to_hours(float(inline.group("hours")), inline.group("unit"))
                existing = found.get(action)
                found[action] = PrepRule(key=action, hours=hours, template=existing.template if existing else None)

    # 4. Configured rules supply the wording for actions discovered any other way.
    templates = {rule.key: rule.template for rule in configured if rule.template}
    merged = [
        PrepRule(key=key, hours=rule.hours, template=rule.template or templates.get(key), match=rule.match)
        for key, rule in found.items()
    ]
    return sorted(merged, key=lambda r: -r.hours)


def find_meat(recipe: Mapping[str, Any]) -> str | None:
    """Return the main protein of a recipe from its ingredients, if any."""
    candidates: list[str] = []
    for ingredient in recipe.get("recipeIngredient") or []:
        if not isinstance(ingredient, Mapping):
            continue
        food = ingredient.get("food")
        name = (food or {}).get("name") if isinstance(food, Mapping) else None
        text = str(name or ingredient.get("note") or ingredient.get("display") or ingredient.get("originalText") or "")
        if text and not _NOT_MEAT_RE.search(text.lower()):
            candidates.append(text.lower())

    def meat_in(text: str) -> str | None:
        return next((word for word in MEAT_WORDS if re.search(rf"\b{re.escape(word)}\b", text)), None)

    # The meat the recipe is named after, as its ingredient spells it out ("Pork stew": pork shoulder), else the first one listed.
    named = meat_in(str(recipe.get("name") or "").lower())
    listed = [(word, text) for text in candidates if (word := meat_in(text))]
    for word, text in listed:
        if named and re.search(rf"\b{re.escape(named)}\b", text):
            return word if named in word else named
    if listed:
        return listed[0][0]
    return named or next((text for text in candidates if categorize(text) == AISLE_MEAT), None)


_ISO_TIME_RE = re.compile(r"p(?:0+d)?t?(?:(\d+)h)?(?:(\d+)m)?(?:\d+(?:\.\d+)?s)?")
_TIME_PART_RE = re.compile(
    r"(?P<n>\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|\bhalf\s+an|\ban?)\s*-?\s*(?P<unit>hours?|hrs?|h|minutes?|mins?|m)(?![a-z])(?P<half>\s+and\s+a\s+half)?"
)
_FRACTIONS = {"½": "1/2", "¼": "1/4", "¾": "3/4", "⅓": "1/3", "⅔": "2/3"}


def recipe_minutes(value: Any) -> int | None:
    """Mealie's free-text time in minutes: "1 hour 30 minutes", "1h30m", "1½ hours", "PT1H30M", "1:30" or "45"."""
    raw = str(value or "").strip().lower()
    for sign, plain in _FRACTIONS.items():
        raw = raw.replace(sign, f" {plain}")
    raw = raw.strip()
    if not raw:
        return None
    iso = _ISO_TIME_RE.fullmatch(raw)
    if iso and (iso.group(1) or iso.group(2)):
        return int(iso.group(1) or 0) * 60 + int(iso.group(2) or 0) or None
    clock = re.fullmatch(r"(\d{1,2}):([0-5]\d)", raw)
    if clock:
        return int(clock.group(1)) * 60 + int(clock.group(2)) or None
    if raw.isdigit():
        return int(raw) or None
    totals: dict[str, float] = {}
    for part in _TIME_PART_RE.finditer(raw):
        number = part.group("n")
        if number.startswith("half"):
            amount = 0.5
        elif number.startswith("a"):
            amount = 1.0
        else:
            amount = 0.0
            for piece in number.split():
                top, _, bottom = piece.partition("/")
                amount += float(top) / (float(bottom) if bottom.strip("0") else 1.0)
        unit = part.group("unit")[0]
        totals.setdefault(unit, (amount + (0.5 if part.group("half") else 0)) * (60 if unit == "h" else 1))
    return round(sum(totals.values())) or None


def render_template(template: str, *, recipe: str, meat: str | None, action: str) -> str:
    """Fill a prep template; unknown placeholders are left untouched."""
    values = {"recipe": recipe, "meat": meat or "the meat", "action": action.replace("-", " ")}
    result = re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)
    return result[0].upper() + result[1:] if result else result


def build_prep_steps(
    recipe: Mapping[str, Any],
    meal_time: datetime,
    configured: Sequence[PrepRule],
) -> list[PrepStep]:
    """Turn a scheduled recipe into dated prep steps (T-minus N hours)."""
    name = str(recipe.get("name") or recipe.get("slug") or "dinner")
    meat = find_meat(recipe)
    steps: list[PrepStep] = []
    for rule in discover_rules(recipe, configured):
        if rule.hours <= 0:
            continue
        template = rule.template or DEFAULT_TEMPLATES.get(rule.key) or "{action} for {recipe}"
        steps.append(
            PrepStep(
                key=rule.key,
                hours=rule.hours,
                summary=render_template(template, recipe=name, meat=meat, action=rule.key),
                due=meal_time - timedelta(hours=rule.hours),
            )
        )
    return steps


def leftover_summary(recipe_name: str, cooked_on: date) -> str:
    """``Eat or freeze leftover Chili (Cooked Tuesday)``."""
    return f"Eat or freeze leftover {recipe_name} (Cooked {cooked_on.strftime('%A')})"


def ingredient_lines(recipe: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten Mealie ``recipeIngredient`` entries into ``{name, quantity, note}`` dicts."""
    lines: list[dict[str, Any]] = []
    for ingredient in recipe.get("recipeIngredient") or []:
        if not isinstance(ingredient, Mapping):
            continue
        food = ingredient.get("food") if isinstance(ingredient.get("food"), Mapping) else None
        unit = ingredient.get("unit") if isinstance(ingredient.get("unit"), Mapping) else None
        name = (food or {}).get("name") or ""
        quantity = ingredient.get("quantity")
        unit_name = ((unit or {}).get("abbreviation") or (unit or {}).get("name") or "") if unit else ""
        note = str(ingredient.get("note") or "").strip()
        if not name:
            # Unparsed ingredient: the whole line lives in note/display.
            text = note or str(ingredient.get("display") or ingredient.get("originalText") or "").strip()
            if not text:
                continue
            lines.append({"name": text, "quantity": None, "note": None, "text": text})
            continue
        qty_text = None
        if quantity:
            qty_value = float(quantity)
            qty_text = (f"{qty_value:g} {unit_name}").strip()
        text = " ".join(part for part in (qty_text, name) if part)
        lines.append({"name": name, "quantity": qty_text, "note": note or None, "text": text})
    return lines


def ingredients_markdown(lines: Iterable[Mapping[str, Any]]) -> str:
    """Render an ingredient list for a task description."""
    out = []
    for line in lines:
        qty = f"{line['quantity']} " if line.get("quantity") else ""
        note = f" — {line['note']}" if line.get("note") else ""
        out.append(f"- {qty}{line['name']}{note}")
    return "\n".join(out)
