"""Native Home Assistant sensors: household task, maintenance, pantry, renewal and water-softener numbers.

Values come from the coordinator's household snapshot (:mod:`.household_stats`),
which leaves out private plans, wishlists and templates because sensor state is
readable by every Home Assistant user. People get a "tasks left" sensor each,
and every water softener a salt level and days-left sensor; those appear and go
away with the person or softener.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .coordinator import TaskDragonCoordinator
from .entity import StatsEntity, async_track_keyed_entities

Stats = dict[str, Any]


@dataclass(frozen=True, kw_only=True)
class TaskDragonSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Stats], StateType]
    attrs_fn: Callable[[Stats], dict[str, Any]] = lambda _stats: {}


HOUSEHOLD_SENSORS: tuple[TaskDragonSensorDescription, ...] = (
    TaskDragonSensorDescription(
        key="tasks_due_today",
        name="Tasks due today",
        icon="mdi:calendar-today",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["tasks"]["due_today"],
        attrs_fn=lambda s: {"tasks": s["tasks"]["due_today_tasks"]},
    ),
    TaskDragonSensorDescription(
        key="tasks_overdue",
        name="Tasks overdue",
        icon="mdi:calendar-alert",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["tasks"]["overdue"],
        attrs_fn=lambda s: {"tasks": s["tasks"]["overdue_tasks"]},
    ),
    TaskDragonSensorDescription(
        key="maintenance_overdue",
        name="Maintenance overdue",
        icon="mdi:wrench-clock",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["maintenance"]["overdue"],
        attrs_fn=lambda s: {
            "triggered": s["maintenance"]["triggered"],
            "tasks": [t for t in s["maintenance"]["tasks"] if t["status"] != "due_soon"],
        },
    ),
    TaskDragonSensorDescription(
        key="maintenance_due_soon",
        name="Maintenance due soon",
        icon="mdi:calendar-clock",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["maintenance"]["due_soon"],
        attrs_fn=lambda s: {"tasks": [t for t in s["maintenance"]["tasks"] if t["status"] == "due_soon"]},
    ),
    TaskDragonSensorDescription(
        key="pantry_low_stock",
        name="Pantry low stock",
        icon="mdi:basket-unfill",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["pantry"]["low"] + s["pantry"]["out"],
        attrs_fn=lambda s: {"low": s["pantry"]["low"], "out": s["pantry"]["out"], "items": s["pantry"]["items"]},
    ),
    TaskDragonSensorDescription(
        key="pantry_use_soon",
        name="Pantry use soon",
        icon="mdi:food-apple-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["pantry"]["use_soon"],
        attrs_fn=lambda s: {"past_use_by": s["pantry"]["past_use_by"], "items": s["pantry"]["use_soon_items"]},
    ),
    TaskDragonSensorDescription(
        key="renewals_due_soon",
        name="Renewals due in 30 days",
        icon="mdi:calendar-sync-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["renewals"]["due_soon"],
        attrs_fn=lambda s: {"items": s["renewals"]["due_soon_items"]},
    ),
    TaskDragonSensorDescription(
        key="renewals_overdue",
        name="Renewals overdue",
        icon="mdi:calendar-remove-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s["renewals"]["overdue"],
        attrs_fn=lambda s: {"items": s["renewals"]["overdue_items"]},
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: TaskDragonCoordinator = entry.runtime_data
    async_add_entities(TaskDragonSensor(coordinator, description) for description in HOUSEHOLD_SENSORS)

    def person_sensors(person: str) -> Iterable[SensorEntity]:
        return [PersonTasksSensor(coordinator, person)]

    def point_sensors(person: str) -> Iterable[SensorEntity]:
        return [PersonPointsSensor(coordinator, person)]

    def softener_sensors(object_id: str) -> Iterable[SensorEntity]:
        return [SaltLevelSensor(coordinator, object_id), SaltDaysSensor(coordinator, object_id)]

    async_track_keyed_entities(hass, entry, coordinator, async_add_entities, lambda s: s["people"], person_sensors)
    async_track_keyed_entities(hass, entry, coordinator, async_add_entities, lambda s: s["points"], point_sensors)
    async_track_keyed_entities(hass, entry, coordinator, async_add_entities, lambda s: s["softeners"], softener_sensors)


class TaskDragonSensor(StatsEntity, SensorEntity):
    """A household-wide count."""

    entity_description: TaskDragonSensorDescription

    def __init__(self, coordinator: TaskDragonCoordinator, description: TaskDragonSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self.stats) if self.stats else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self.entity_description.attrs_fn(self.stats) if self.stats else None


class _PersonSensor(StatsEntity, SensorEntity):
    """One number about one person."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    group = ""  # the part of the household numbers it reads
    suffix = ""  # name after the person's name

    def __init__(self, coordinator: TaskDragonCoordinator, person: str) -> None:
        super().__init__(coordinator, f"person_{person}_{self.suffix.replace(' ', '_')}")
        self._person = person

    @property
    def name(self) -> str:
        state = self.hass.states.get(self._person) if self.hass else None
        label = (state.attributes.get("friendly_name") if state else None) or self._person.split(".", 1)[-1].replace("_", " ").title()
        return f"{label} {self.suffix}"

    @property
    def _entry(self) -> dict[str, Any] | None:
        return (self.stats or {}).get(self.group, {}).get(self._person)

    @property
    def available(self) -> bool:
        return self._entry is not None


class PersonPointsSensor(_PersonSensor):
    """How many points one person has. Only there while points are turned on."""

    _attr_icon = "mdi:star-circle-outline"
    _attr_native_unit_of_measurement = "points"
    group = "points"
    suffix = "points"

    @property
    def native_value(self) -> StateType:
        return self._entry["points"] if self._entry else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        entry = self._entry
        if entry is None:
            return None
        return {"person": self._person, "earned_last_7_days": entry["recent"], "requests_waiting": entry["waiting"]}


class PersonTasksSensor(_PersonSensor):
    """Open tasks assigned to one person that are due today or overdue."""

    _attr_icon = "mdi:account-check-outline"
    group = "people"
    suffix = "tasks left"

    @property
    def native_value(self) -> StateType:
        return self._entry["remaining"] if self._entry else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        entry = self._entry
        if entry is None:
            return None
        return {"person": self._person, "due_today": entry["due_today"], "overdue": entry["overdue"], "tasks": entry["tasks"]}


class _SoftenerSensor(StatsEntity, SensorEntity):
    kind = ""  # unique-id suffix
    suffix = ""  # name after the softener's name

    def __init__(self, coordinator: TaskDragonCoordinator, object_id: str) -> None:
        super().__init__(coordinator, f"softener_{object_id}_{self.kind}")
        self._object_id = object_id

    @property
    def _salt(self) -> dict[str, Any] | None:
        return (self.stats or {}).get("softeners", {}).get(self._object_id)

    @property
    def name(self) -> str:
        salt = self._salt
        return f"{salt['name'] if salt else 'Water softener'} {self.suffix}"

    @property
    def available(self) -> bool:
        return self._salt is not None


class SaltLevelSensor(_SoftenerSensor):
    """How full the softener's salt tank is, from the learned salt model."""

    kind = "salt_level"
    suffix = "salt level"
    _attr_icon = "mdi:shaker-outline"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    @property
    def native_value(self) -> StateType:
        salt = self._salt
        return salt.get("percent") if salt else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        salt = self._salt
        if salt is None:
            return None
        return {k: salt.get(k) for k in ("level", "label", "below_warning", "confidence", "plan")}


class SaltDaysSensor(_SoftenerSensor):
    """Days until the salt runs out at the recent daily water use."""

    kind = "salt_days_left"
    suffix = "salt days left"
    _attr_icon = "mdi:calendar-end"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.DAYS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    @property
    def native_value(self) -> StateType:
        salt = self._salt
        return salt.get("days_until_empty") if salt else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        salt = self._salt
        if salt is None:
            return None
        return {
            "days_until_refill": salt.get("days_until_refill"),
            "daily_use": salt.get("daily_use"),
            "unit": salt.get("unit"),
            "confidence": salt.get("confidence"),
        }
