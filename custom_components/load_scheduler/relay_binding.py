"""Resolve competing load assignments and track controlled-entity renames."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from .const import CONF_CONTROLLED_ENTITY, CONF_MODE, DOMAIN, MODE_INFORMATIONAL, SUBENTRY_TYPE_LOAD

ISSUE_RELAY_CONFLICT = "relay_conflict"


def actuating_relay(data: Mapping[str, Any]) -> str | None:
    """Return a relay only when the load is configured to drive it."""
    if data.get(CONF_MODE) == MODE_INFORMATIONAL:
        return None
    return data.get(CONF_CONTROLLED_ENTITY)


def _actuating_relays(hass: HomeAssistant) -> Iterator[tuple[str, str, str]]:
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        for sid, subentry in entry.subentries.items():
            if subentry.subentry_type == SUBENTRY_TYPE_LOAD and (
                entity_id := actuating_relay(subentry.data)
            ):
                yield entry.entry_id, sid, entity_id


@callback
def async_relay_is_assigned(
    hass: HomeAssistant, entity_id: str, *, except_load: tuple[str, str] | None = None
) -> bool:
    """Check all hubs, optionally ignoring the load being edited."""
    return any(
        current == entity_id and (entry_id, sid) != except_load
        for entry_id, sid, current in _actuating_relays(hass)
    )


@callback
def async_relay_has_conflict(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether a configured relay currently has more than one actuator."""
    matching = (current for _, _, current in _actuating_relays(hass) if current == entity_id)
    next(matching, None)
    return next(matching, None) is not None


@callback
def async_update_relay_conflict_issue(hass: HomeAssistant) -> None:
    """Show the relay conflicts that predate cross-hub validation."""
    counts = Counter(entity_id for _, _, entity_id in _actuating_relays(hass))
    conflicts = sorted(entity_id for entity_id, count in counts.items() if count > 1)
    if not conflicts:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_RELAY_CONFLICT)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_RELAY_CONFLICT,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_RELAY_CONFLICT,
        translation_placeholders={"entities": ", ".join(conflicts)},
    )


async def async_release_relay(
    hass: HomeAssistant,
    entity: str,
    registry_id: str | None,
    owner: tuple[str, str],
    *,
    last_change: str | None = None,
) -> None:
    """Stop only a verified owned relay. Surface ambiguous and unconfirmed removals."""
    registered = er.async_get(hass).async_get(entity)
    state = hass.states.get(entity)
    if (
        state
        and state.state == "on"
        and (last_change is None or state.last_changed.isoformat() == last_change)
        and (registered.id if registered else None) == registry_id
        and not async_relay_is_assigned(hass, entity, except_load=owner)
    ):
        try:
            await hass.services.async_call(
                "homeassistant", "turn_off", {"entity_id": entity}, blocking=True
            )
        except (HomeAssistantError, TimeoutError):
            pass  # The observed state below decides whether to warn.
        if hass.states.is_state(entity, "off"):
            return
    # A still-owned OFF can be an unconfirmed start. Never assume it is safe.
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"detached_relay_{owner[1]}",
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="detached_relay",
        translation_placeholders={"entity": entity},
    )


@callback
def async_listen_for_relay_renames(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Follow entity-registry renames and reload the hub's entity listeners."""

    @callback
    def _renamed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if (previous := event.data.get("old_entity_id")) is None:
            return
        entity_id = event.data["entity_id"]
        # The regular update listener reloads the hub with the new relay.
        for subentry in entry.subentries.values():
            if (
                subentry.subentry_type == SUBENTRY_TYPE_LOAD
                and subentry.data.get(CONF_CONTROLLED_ENTITY) == previous
            ):
                hass.config_entries.async_update_subentry(
                    entry, subentry, data={**subentry.data, CONF_CONTROLLED_ENTITY: entity_id}
                )

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _renamed))
