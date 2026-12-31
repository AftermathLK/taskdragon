"""WebSocket commands for the renewal tracker (``taskdragon/renewal_*``).

Every command goes through :func:`.websocket_api._command`, so it is authenticated and errors come back as
codes. Renewal and document ids are checked by :class:`~.renewal_manager.RenewalManager`, which answers
``not_found`` for one on a list that isn't shared with the signed-in user. Undo payloads stay on the server.
"""

from __future__ import annotations

import voluptuous as vol

from .const import RENEWAL_CATEGORIES, RENEWAL_UNITS
from .renewal_manager import MAX_DAYS, MAX_EVERY, MAX_NOTES
from .websocket_api import DATE, ID, OPT_ID, OPT_NAME, _command, _text

MONEY = vol.Any(None, "", vol.All(vol.Coerce(float), vol.Range(min=0, max=9_999_999)))
DAYS = vol.Any(None, "", vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_DAYS)))

RENEWAL_SCHEMA = vol.Schema(
    {
        vol.Optional("id"): ID,
        vol.Optional("plan_id"): ID,
        vol.Optional("title"): _text(200),
        vol.Optional("category"): vol.In(RENEWAL_CATEGORIES),
        vol.Optional("provider"): OPT_NAME,
        vol.Optional("due_date"): DATE,
        vol.Optional("repeat_every"): vol.Any(None, "", vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_EVERY))),
        vol.Optional("repeat_unit"): vol.Any(None, "", vol.In(RENEWAL_UNITS)),
        vol.Optional("autopay"): bool,
        vol.Optional("amount"): MONEY,
        vol.Optional("cancel_notice_days"): DAYS,
        vol.Optional("remind_days"): DAYS,
        vol.Optional("remind_target"): vol.Any(None, _text(140)),
        vol.Optional("assigned_to"): vol.Any(None, _text(255)),
        vol.Optional("link_url"): vol.Any(None, _text(2048)),
        vol.Optional("notes"): vol.Any(None, _text(MAX_NOTES)),
        vol.Optional("maint_object_id"): OPT_ID,
    }
)


async def _changed(coordinator, payload, actor):
    """What a one-tap change answers with: the renewal as it is now, and its undo token."""
    return {
        "renewal": await coordinator.renewals.view(payload["id"], actor),
        "undo": coordinator.planner.stash_undo("renewal_change", payload, actor),
    }


@_command({vol.Required("type"): "taskdragon/renewal_board", vol.Required("plan_id"): ID}, guard=lambda m: {"plans": [m["plan_id"]]})
async def ws_board(hass, connection, msg, coordinator, actor):
    return await coordinator.renewals.board(msg["plan_id"], actor)


@_command({vol.Required("type"): "taskdragon/renewal_save", vol.Required("renewal"): RENEWAL_SCHEMA}, guard=lambda m: {"plans": [m["renewal"].get("plan_id")]})
async def ws_save(hass, connection, msg, coordinator, actor):
    return await coordinator.renewals.save(msg["renewal"], actor)


@_command({vol.Required("type"): "taskdragon/renewal_delete", vol.Required("renewal_id"): ID})
async def ws_delete(hass, connection, msg, coordinator, actor):
    payload = await coordinator.renewals.delete(msg["renewal_id"], actor)
    return {"undo": coordinator.planner.stash_undo("renewal", payload, actor)}


@_command(
    {
        vol.Required("type"): "taskdragon/renewal_renew",
        vol.Required("renewal_id"): ID,
        vol.Optional("due_date"): DATE,
        vol.Optional("next_date"): DATE,
        vol.Optional("amount"): MONEY,
    }
)
async def ws_renew(hass, connection, msg, coordinator, actor):
    price = {"amount": msg["amount"]} if "amount" in msg else {}
    payload = await coordinator.renewals.renew(msg["renewal_id"], actor, due=msg.get("due_date"), next_date=msg.get("next_date"), **price)
    return await _changed(coordinator, payload, actor)


@_command({vol.Required("type"): "taskdragon/renewal_keep", vol.Required("renewal_id"): ID, vol.Optional("due_date"): DATE})
async def ws_keep(hass, connection, msg, coordinator, actor):
    return await _changed(coordinator, await coordinator.renewals.keep(msg["renewal_id"], actor, due=msg.get("due_date")), actor)


@_command({vol.Required("type"): "taskdragon/renewal_cancel", vol.Required("renewal_id"): ID, vol.Optional("due_date"): DATE})
async def ws_cancel(hass, connection, msg, coordinator, actor):
    return await _changed(coordinator, await coordinator.renewals.cancel(msg["renewal_id"], actor, due=msg.get("due_date")), actor)


@_command({vol.Required("type"): "taskdragon/renewal_resume", vol.Required("renewal_id"): ID, vol.Optional("next_date"): DATE})
async def ws_resume(hass, connection, msg, coordinator, actor):
    return await _changed(coordinator, await coordinator.renewals.resume(msg["renewal_id"], actor, next_date=msg.get("next_date")), actor)


@_command({vol.Required("type"): "taskdragon/renewal_history", vol.Required("renewal_id"): ID})
async def ws_history(hass, connection, msg, coordinator, actor):
    return await coordinator.renewals.history(msg["renewal_id"], actor)


@_command(
    {
        vol.Required("type"): "taskdragon/renewal_add_link",
        vol.Required("renewal_id"): ID,
        vol.Required("url"): vol.All(str, vol.Length(min=1, max=2048)),
        vol.Optional("title"): OPT_NAME,
    }
)
async def ws_add_link(hass, connection, msg, coordinator, actor):
    data = {"renewal_id": msg["renewal_id"], "kind": "link", "url": msg["url"], "title": msg.get("title")}
    await coordinator.renewals.add_document(data, actor)
    return await coordinator.renewals.view(msg["renewal_id"], actor)


@_command({vol.Required("type"): "taskdragon/renewal_delete_document", vol.Required("doc_id"): ID})
async def ws_delete_document(hass, connection, msg, coordinator, actor):
    payload = await coordinator.renewals.delete_document(msg["doc_id"], actor)
    return {"undo": coordinator.planner.stash_undo("renewal_document", payload, actor)}


COMMANDS = (
    ws_board,
    ws_save,
    ws_delete,
    ws_renew,
    ws_keep,
    ws_cancel,
    ws_resume,
    ws_history,
    ws_add_link,
    ws_delete_document,
)
__all__ = ["COMMANDS"]
