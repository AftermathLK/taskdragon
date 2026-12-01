"""Pieces shared by TaskDragon's native entity platforms."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STATS, VERSION
from .coordinator import TaskDragonCoordinator


def device_info(coordinator: TaskDragonCoordinator) -> DeviceInfo:
    """Every TaskDragon entity belongs to one service device."""
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.entry.entry_id)},
        name="TaskDragon",
        manufacturer="TaskDragon",
        model="Household planner",
        sw_version=VERSION,
        entry_type=DeviceEntryType.SERVICE,
    )


@callback
def async_remove_entity(hass: HomeAssistant, entity: Entity) -> None:
    """Drop an entity whose data went away (deleted, or made private) from the registry too."""
    registry = er.async_get(hass)
    if entity.entity_id and registry.async_get(entity.entity_id):
        registry.async_remove(entity.entity_id)
    else:
        hass.async_create_task(entity.async_remove())


class StatsEntity(Entity):
    """An entity whose state comes from the coordinator's household snapshot."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: TaskDragonCoordinator, key: str) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_device_info = device_info(coordinator)

    @property
    def stats(self) -> dict[str, Any] | None:
        return self.coordinator.stats

    @property
    def available(self) -> bool:
        return self.coordinator.stats is not None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_STATS, self.async_write_ha_state))


@callback
def async_track_keyed_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: TaskDragonCoordinator,
    async_add_entities: AddEntitiesCallback,
    keys: Callable[[dict[str, Any]], Mapping[str, Any]],
    build: Callable[[str], Iterable[Entity]],
) -> None:
    """Keep one group of entities per key of the snapshot (a person, a water softener).

    Groups appear when their key does and leave the registry when it goes away.
    """
    groups: dict[str, list[Entity]] = {}

    @callback
    def sync() -> None:
        if coordinator.stats is None:
            return
        wanted = set(keys(coordinator.stats))
        new: list[Entity] = []
        for key in wanted - set(groups):
            groups[key] = list(build(key))
            new.extend(groups[key])
        for key in set(groups) - wanted:
            for entity in groups.pop(key):
                async_remove_entity(hass, entity)
        if new:
            async_add_entities(new)

    sync()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_STATS, sync))
