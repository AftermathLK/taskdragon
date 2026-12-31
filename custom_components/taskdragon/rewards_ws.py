"""WebSocket commands for points and rewards (``taskdragon/rewards_*``).

Every command goes through :func:`.websocket_api._command`, so it is authenticated and errors come back as
codes. :class:`~.rewards_manager.RewardsManager` checks who may do what. Undo payloads stay on the server.
"""

from __future__ import annotations

import voluptuous as vol

from .points import MAX_COST
from .rewards_manager import MAX_HISTORY, MAX_REWARD_NOTES
from .websocket_api import ID, _command, _text

PERSON = _text(255)
PEOPLE = vol.All([PERSON], vol.Length(max=50))
COUNT = vol.All(vol.Coerce(int), vol.Range(min=0, max=100_000))

SETTINGS_SCHEMA = vol.Schema(
    {
        vol.Optional("enabled"): bool,
        vol.Optional("chore_points"): COUNT,
        vol.Optional("claim_bonus"): COUNT,
        vol.Optional("streak_bonus"): COUNT,
        vol.Optional("streak_every"): COUNT,
        vol.Optional("people"): PEOPLE,
        vol.Optional("notify"): bool,
    }
)
REWARD_SCHEMA = vol.Schema(
    {
        vol.Optional("id"): ID,
        vol.Optional("title"): _text(200),
        vol.Optional("cost"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_COST)),
        vol.Optional("icon"): vol.Any(None, _text(64)),
        vol.Optional("notes"): vol.Any(None, _text(MAX_REWARD_NOTES)),
        vol.Optional("people"): PEOPLE,
        vol.Optional("needs_approval"): bool,
    }
)


def _undo(coordinator, kind, payload, actor):
    return {"undo": coordinator.planner.stash_undo(kind, payload, actor)}


@_command(
    {
        vol.Required("type"): "taskdragon/rewards_board",
        vol.Optional("person"): vol.Any(None, PERSON),
        vol.Optional("limit", default=40): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_HISTORY)),
    }
)
async def ws_board(hass, connection, msg, coordinator, actor):
    return await coordinator.rewards.board(actor, person=msg.get("person"), limit=msg["limit"])


@_command({vol.Required("type"): "taskdragon/rewards_settings", vol.Required("settings"): SETTINGS_SCHEMA})
async def ws_settings(hass, connection, msg, coordinator, actor):
    return await coordinator.rewards.save_settings(msg["settings"], actor)


@_command({vol.Required("type"): "taskdragon/rewards_save", vol.Required("reward"): REWARD_SCHEMA})
async def ws_save(hass, connection, msg, coordinator, actor):
    return await coordinator.rewards.save_reward(msg["reward"], actor)


@_command({vol.Required("type"): "taskdragon/rewards_delete", vol.Required("reward_id"): ID})
async def ws_delete(hass, connection, msg, coordinator, actor):
    return _undo(coordinator, "reward", await coordinator.rewards.delete_reward(msg["reward_id"], actor), actor)


@_command({vol.Required("type"): "taskdragon/rewards_redeem", vol.Required("reward_id"): ID, vol.Optional("person"): vol.Any(None, PERSON)})
async def ws_redeem(hass, connection, msg, coordinator, actor):
    return await coordinator.rewards.redeem(msg["reward_id"], msg.get("person"), actor)


@_command({vol.Required("type"): "taskdragon/rewards_decide", vol.Required("entry_id"): ID, vol.Required("approve"): bool})
async def ws_decide(hass, connection, msg, coordinator, actor):
    return _undo(coordinator, "points_entry", await coordinator.rewards.decide(msg["entry_id"], msg["approve"], actor), actor)


@_command({vol.Required("type"): "taskdragon/rewards_cancel", vol.Required("entry_id"): ID})
async def ws_cancel(hass, connection, msg, coordinator, actor):
    return _undo(coordinator, "points_entry", await coordinator.rewards.cancel(msg["entry_id"], actor), actor)


@_command(
    {
        vol.Required("type"): "taskdragon/rewards_adjust",
        vol.Required("person"): PERSON,
        vol.Required("points"): vol.All(vol.Coerce(int), vol.Range(min=-MAX_COST, max=MAX_COST)),
        vol.Optional("reason"): vol.Any(None, _text(200)),
    }
)
async def ws_adjust(hass, connection, msg, coordinator, actor):
    payload = await coordinator.rewards.adjust(msg["person"], msg["points"], msg.get("reason"), actor)
    return {"points": payload["points"], **_undo(coordinator, "points_entry", payload, actor)}


@_command({vol.Required("type"): "taskdragon/rewards_void", vol.Required("entry_id"): ID, vol.Required("voided"): bool})
async def ws_void(hass, connection, msg, coordinator, actor):
    return _undo(coordinator, "points_entry", await coordinator.rewards.void(msg["entry_id"], msg["voided"], actor), actor)


COMMANDS = (ws_board, ws_settings, ws_save, ws_delete, ws_redeem, ws_decide, ws_cancel, ws_adjust, ws_void)
__all__ = ["COMMANDS"]
