"""Native Home Assistant binary sensors: household problem flags for state-based automations.

On while any household task is overdue, any maintenance task is overdue or
triggered, any pantry item is low or out, a renewal is overdue or has its last day
to cancel coming up, or a water softener's salt is below its warning level. Built from the same household snapshot as the sensors, so
private plans, wishlists and templates never count.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import TaskDragonCoordinator
from .entity import StatsEntity, async_track_keyed_entities

Stats = dict[str, Any]


@dataclass(frozen=True, kw_only=True)
class TaskDragonBinaryDescription(BinarySensorEntityDescription):
    is_on_fn: Callable[[Stats], bool]
    attrs_fn: Callable[[Stats], dict[str, Any]] | None = None


HOUSEHOLD_FLAGS: tuple[TaskDragonBinaryDescription, ...] = (
    TaskDragonBinaryDescription(
        key="tasks_overdue_problem",
        name="Tasks overdue",
        icon="mdi:calendar-alert",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: s["tasks"]["overdue"] > 0,
    ),
    TaskDragonBinaryDescription(
        key="maintenance_attention",
        name="Maintenance needs attention",
        icon="mdi:wrench-clock",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: s["maintenance"]["overdue"] + s["maintenance"]["triggered"] > 0,
    ),
    TaskDragonBinaryDescription(
        key="pantry_low_stock_problem",
        name="Pantry low stock",
        icon="mdi:basket-unfill",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: s["pantry"]["low"] + s["pantry"]["out"] > 0,
    ),
    TaskDragonBinaryDescription(
        key="renewals_attention",
        name="Renewals need attention",
        icon="mdi:calendar-sync-outline",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: s["renewals"]["overdue"] + s["renewals"]["to_decide"] > 0,
        attrs_fn=lambda s: {"overdue": s["renewals"]["overdue_items"], "to_decide": s["renewals"]["to_decide_items"]},
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: TaskDragonCoordinator = entry.runtime_data
    async_add_entities(TaskDragonBinarySensor(coordinator, description) for description in HOUSEHOLD_FLAGS)

    def softener_flags(object_id: str) -> Iterable[BinarySensorEntity]:
        return [SaltLowBinarySensor(coordinator, object_id)]

    async_track_keyed_entities(hass, entry, coordinator, async_add_entities, lambda s: s["softeners"], softener_flags)


class TaskDragonBinarySensor(StatsEntity, BinarySensorEntity):
    """A household-wide problem flag."""

    entity_description: TaskDragonBinaryDescription

    def __init__(self, coordinator: TaskDragonCoordinator, description: TaskDragonBinaryDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.is_on_fn(self.stats) if self.stats else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attrs = self.entity_description.attrs_fn
        return attrs(self.stats) if self.stats and attrs else None


class SaltLowBinarySensor(StatsEntity, BinarySensorEntity):
    """On while the softener's salt is below its warning level (unknown until the model has a reading)."""

    _attr_icon = "mdi:shaker-outline"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: TaskDragonCoordinator, object_id: str) -> None:
        super().__init__(coordinator, f"softener_{object_id}_salt_low")
        self._object_id = object_id

    @property
    def _salt(self) -> dict[str, Any] | None:
        return (self.stats or {}).get("softeners", {}).get(self._object_id)

    @property
    def name(self) -> str:
        salt = self._salt
        return f"{salt['name'] if salt else 'Water softener'} salt low"

    @property
    def available(self) -> bool:
        return self._salt is not None

    @property
    def is_on(self) -> bool | None:
        salt = self._salt
        if not salt or not salt.get("known"):
            return None
        return bool(salt.get("below_warning"))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        salt = self._salt
        if salt is None:
            return None
        return {k: salt.get(k) for k in ("percent", "label", "days_until_refill", "plan")}
