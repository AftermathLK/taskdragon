"""Native Home Assistant calendar entities: one read-only ``calendar.*`` entity per plan.

They put TaskDragon's due dates on the Calendar dashboard, in calendar cards,
``calendar.get_events`` and calendar triggers. Which items appear, and how
recurring tasks repeat, is described in :mod:`.calendar_feed`. Editing stays on
the to-do entities and the TaskDragon card.

Calendar events are readable by every Home Assistant user, so private plans and
wishlists never get a calendar (the same rule as the to-do entities), and a plan
made private loses its calendar. Shopping and packing calendars are created
disabled; enable them in the entity settings if you want them.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .calendar_feed import (
    ENABLED_BY_DEFAULT,
    NEXT_EVENT_WINDOWS,
    FeedEvent,
    has_calendar,
    maintenance_events,
    next_event,
    renewal_events,
    task_events,
)
from .const import (
    ARCHETYPE_MAINTENANCE,
    ARCHETYPE_PACKING,
    ARCHETYPE_RENEWALS,
    SIGNAL_PLAN_ADDED,
    SIGNAL_PLAN_REMOVED,
    SIGNAL_UPDATED,
)
from .coordinator import TaskDragonCoordinator
from .entity import async_remove_entity, device_info

_LOGGER = logging.getLogger(__name__)

# The state (current / next event) moves on with the clock as well as with edits.
SCAN_INTERVAL = timedelta(minutes=5)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: TaskDragonCoordinator = entry.runtime_data
    entities: dict[str, TaskDragonCalendar] = {}

    def build(plan: dict[str, Any]) -> TaskDragonCalendar:
        entity = TaskDragonCalendar(coordinator, plan)
        entities[plan["id"]] = entity
        return entity

    plans = [plan for plan in await coordinator.db.list_plans() if has_calendar(plan)]
    async_add_entities([build(plan) for plan in plans], update_before_add=True)

    @callback
    def plan_added(plan: dict[str, Any]) -> None:
        if plan["id"] not in entities and not plan.get("archived") and has_calendar(plan):
            async_add_entities([build(plan)], update_before_add=True)

    @callback
    def plan_removed(plan_id: str) -> None:
        entity = entities.pop(plan_id, None)
        if entity is not None:
            async_remove_entity(hass, entity)

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_PLAN_ADDED, plan_added))
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_PLAN_REMOVED, plan_removed))


class TaskDragonCalendar(CalendarEntity):
    """A plan's due dates as a read-only calendar."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TaskDragonCoordinator, plan: dict[str, Any]) -> None:
        self.coordinator = coordinator
        self._plan_id = plan["id"]
        self._archetype = plan["archetype"]
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{plan['id']}_calendar"
        self._attr_name = plan["name"]
        self._attr_icon = plan.get("icon")
        self._attr_entity_registry_enabled_default = plan["archetype"] in ENABLED_BY_DEFAULT
        self._attr_device_info = device_info(coordinator)
        self._attr_extra_state_attributes = {"plan_id": plan["id"], "archetype": plan["archetype"]}
        self._event: CalendarEvent | None = None

    @property
    def event(self) -> CalendarEvent | None:
        return self._event

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATED, self._handle_update))

    @callback
    def _handle_update(self, plan_ids: set[str]) -> None:
        if self._plan_id in plan_ids and not self.coordinator.closing:
            self.async_schedule_update_ha_state(True)

    async def async_update(self) -> None:
        if self.coordinator.closing:
            return
        now = dt_util.now()
        try:
            for days in NEXT_EVENT_WINDOWS:
                events = await self._feed(now, now + timedelta(days=days))
                found = next_event(events, now, self.coordinator.tz)
                if found is not None:
                    break
        except (ValueError, RuntimeError, sqlite3.Error) as err:
            _LOGGER.debug("Could not refresh %s: %s", self.entity_id, err)
            return
        self._event = _calendar_event(found) if found else None

    async def async_get_events(self, hass: HomeAssistant, start_date: datetime, end_date: datetime) -> list[CalendarEvent]:
        return [_calendar_event(event) for event in await self._feed(start_date, end_date)]

    async def _feed(self, start: datetime, end: datetime) -> list[FeedEvent]:
        coordinator = self.coordinator
        plan = await coordinator.db.get_plan(self._plan_id)
        if plan is None or not has_calendar(plan):
            return []  # deleted or made private since this entity was created
        self._attr_name = plan["name"]
        self._attr_icon = plan.get("icon")
        tz = coordinator.tz
        if self._archetype == ARCHETYPE_MAINTENANCE:
            items = await coordinator.maintenance.manager.todo_items(self._plan_id)
            warranties = await coordinator.maintenance.manager.warranties(self._plan_id)
            return maintenance_events(items, tz=tz, start=start, end=end, warranties=warranties)
        if self._archetype == ARCHETYPE_RENEWALS:
            rows = await coordinator.renewals.calendar_rows(self._plan_id)
            return renewal_events(rows, tz=tz, today=coordinator.planner.today(), start=start, end=end)
        tasks = await coordinator.db.list_dated_tasks(self._plan_id, end.astimezone(tz).date().isoformat())
        trips = await coordinator.db.list_trips([self._plan_id]) if self._archetype == ARCHETYPE_PACKING else []
        return task_events(tasks, tz=tz, today=coordinator.planner.today(), start=start, end=end, trips=trips)


def _calendar_event(event: FeedEvent) -> CalendarEvent:
    return CalendarEvent(
        start=event.start,
        end=event.end,
        summary=event.summary,
        description=event.description,
        uid=event.uid,
        recurrence_id=event.recurrence_id,
    )
