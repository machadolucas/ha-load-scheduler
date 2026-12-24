"""The Load Scheduler integration.

A hub config entry holds the shared price/solar sources, the coordinator and the
actuator; one config *subentry* per load (water heater, dishwasher, EV, floor
heating, …) carries that load's schedule and owns its device + entities.
"""

from __future__ import annotations

import hashlib
import logging
import math
import pathlib
from collections.abc import Iterable

import probatio as vol
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import target as target_helpers
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType

from . import scheduled
from .actuation import LoadActuator
from .const import (
    ATTR_MINUTES,
    BOOST_MAX_MINUTES,
    BOOST_MIN_MINUTES,
    DEFAULT_BOOST_MINUTES,
    DOMAIN,
    ISSUE_PRICE_GAP,
    ISSUE_PRICE_UNAVAILABLE,
    LOAD_ISSUES,
    PLATFORMS,
    SERVICE_ADJUST_BOOST,
    SERVICE_BOOST,
    SERVICE_CANCEL_BOOST,
)
from .coordinator import LoadSchedulerConfigEntry, LoadSchedulerCoordinator
from .persistence import RuntimeStore
from .relay_binding import (
    actuating_relay,
    async_listen_for_relay_renames,
    async_release_relay,
    async_update_relay_conflict_issue,
)

_LOGGER = logging.getLogger(__name__)
_CARD_FILE = "load-scheduler-card.js"
_CARD_URL = f"/{DOMAIN}/{_CARD_FILE}"

# Every target field the UI's target selector can produce (entity, device, area,
# floor, label) — services.yaml declares a `target:`, so the action editor offers
# them all, and a hand-rolled device/entity-only schema rejected the rest.
_BOOST_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional(ATTR_MINUTES): vol.All(
            vol.Coerce(float), vol.Range(min=BOOST_MIN_MINUTES, max=BOOST_MAX_MINUTES)
        ),
    }
)


def _finite_nonzero(value: float) -> float:
    """Validate an adjustment as a signed, finite, nonzero minute delta."""
    if not math.isfinite(value) or value == 0:
        raise vol.Invalid("minutes must be finite and nonzero")
    return value


_ADJUST_BOOST_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_MINUTES): vol.All(vol.Coerce(float), _finite_nonzero)}
)
_CANCEL_BOOST_SCHEMA = cv.make_entity_service_schema({})


_SCHEDULE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Exclusive("minutes", "goal"): vol.All(vol.Coerce(float), vol.Range(min=15, max=1440)),
        vol.Exclusive("charge_pct", "goal"): vol.All(
            vol.Coerce(float), vol.Range(min=0.01, max=100)
        ),
        vol.Exclusive("within_hours", "end"): vol.All(
            vol.Coerce(float), vol.Range(min=0.01, max=72)
        ),
        vol.Exclusive("deadline", "end"): cv.datetime,
        vol.Optional("preview"): cv.boolean,
        vol.Optional("override_cap"): cv.boolean,
        vol.Optional("replace"): cv.boolean,
    }
)


async def _async_scheduled_service(call: ServiceCall) -> dict:
    """Preview using immutable plan inputs or update the selected loads together."""
    loads = _targeted_loads(call.hass, call)
    now = dt_util.utcnow()
    changes = []
    for hub, sid in loads:
        ctx = hub.schedule_inputs.get(sid)
        if not ctx:
            raise ServiceValidationError("Wait for the first load plan")
        req = None
        if call.service != "cancel_scheduled_boost":
            try:
                req = scheduled.change(
                    ctx,
                    hub.runtime_for(sid).scheduled,
                    now,
                    hub.data[sid].delivered_minutes,
                    dt_util.as_local(now).date().isoformat(),
                    call.data,
                    call.service == "adjust_scheduled_boost",
                )
            except (ValueError, OverflowError) as err:
                raise ServiceValidationError(str(err)) from err
        changes.append((hub, sid, ctx, req))
    result = {}
    if call.data.get("preview"):
        for _, sid, ctx, req in changes:
            _, result[sid], _ = await call.hass.async_add_executor_job(scheduled.solve, ctx, req)
    else:
        for hub, sid, _, req in changes:
            hub.runtime_for(sid).scheduled = req
        for hub in dict.fromkeys(h for h, _ in loads):
            hub.save_runtime()
            await hub.async_refresh()
        result = {sid: hub.data[sid].scheduled_boost for hub, sid in loads}
    return {"scheduled_boost": result}


def _card_version(path: pathlib.Path) -> str:
    """A short content hash of the card file, for cache-busting its URL."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


async def _async_register_resource(hass: HomeAssistant, url: str) -> bool:
    """Add/refresh the card in the Lovelace resource registry (storage mode).

    Preferred over ``add_extra_js_url``: the resource registry is fetched by the
    frontend at runtime over WebSocket, so the card survives a stale app shell —
    a CDN edge or the service worker serving cached index HTML that omits an
    injected ``<script>`` (the failure mode where the browser never even requests
    the card). This is how HACS registers its cards. Returns ``True`` when
    handled, ``False`` when the registry isn't usable (YAML resource mode, or
    Lovelace not ready) so the caller can fall back to ``add_extra_js_url``.

    Idempotent across restarts: it matches on the URL path and updates the version
    in place, so the resource list never accumulates duplicates.
    """
    try:
        from homeassistant.components.lovelace.const import LOVELACE_DATA
        from homeassistant.components.lovelace.resources import ResourceStorageCollection
    except ImportError:
        return False
    data = hass.data.get(LOVELACE_DATA)
    if data is None:
        return False
    resources = data.resources
    if not isinstance(resources, ResourceStorageCollection):
        return False  # YAML resource mode — can't be edited programmatically
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    base = url.split("?", 1)[0]
    existing = [
        item
        for item in resources.async_items()
        if str(item.get("url", "")).split("?", 1)[0] == base
    ]
    if existing:
        keep, *dupes = existing
        if keep.get("url") != url:
            await resources.async_update_item(keep["id"], {"url": url})
        for dupe in dupes:  # collapse duplicates from older registrations
            await resources.async_delete_item(dupe["id"])
    else:
        await resources.async_create_item({"res_type": "module", "url": url})
    return True


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Register the bundled Lovelace card (best-effort).

    The card is added to the Lovelace **resource registry** (like HACS) rather
    than injected into the index HTML via ``add_extra_js_url``: an injected
    ``<script>`` is dropped whenever a cached app shell — a CDN edge or the
    frontend service worker serving stale index HTML — is used, which makes the
    card vanish ("Custom element doesn't exist") until a hard refresh. The
    resource registry is fetched by the frontend at runtime, so it is immune;
    ``add_extra_js_url`` remains a fallback for YAML resource mode.

    The file is served with long-lived cache headers (``cache_headers=True``) and
    the URL carries a ``?v=<content-hash>`` query so a changed card refetches
    while unchanged files stay cached. The static route matches on path only, so
    the query is ignored server-side; the bare path is what's registered.

    Skipped silently when the frontend/http components aren't available (e.g. in
    the test harness); the integration works without the card.
    """
    if hass.data.get(f"{DOMAIN}_card"):
        return
    try:
        from homeassistant.components.http import StaticPathConfig

        path = pathlib.Path(__file__).parent / "frontend" / _CARD_FILE
        # Register the static route *first*: serving the card must never depend on
        # the cache-buster below. Computing the hash reads the file, and any
        # failure there must not leave the card unregistered (a silent 404).
        await hass.http.async_register_static_paths([StaticPathConfig(_CARD_URL, str(path), True)])
        url = _CARD_URL
        try:
            version = await hass.async_add_executor_job(_card_version, path)
            url = f"{_CARD_URL}?v={version}"
        except Exception as err:  # noqa: BLE001 - cache-bust is best-effort
            _LOGGER.debug("Load Scheduler card cache-buster skipped: %s", err)
        # Prefer the resource registry; fall back to extra-JS for YAML mode.
        if not await _async_register_resource(hass, url):
            from homeassistant.components.frontend import add_extra_js_url

            add_extra_js_url(hass, url)
        hass.data[f"{DOMAIN}_card"] = True
    except Exception as err:  # noqa: BLE001 - best-effort; core may be partial
        _LOGGER.debug("Load Scheduler card not registered: %s", err)


def _load_for_device(
    hass: HomeAssistant, device_id: str
) -> tuple[LoadSchedulerCoordinator, str] | None:
    """Map a device to its coordinator + subentry id, or None if it isn't a load.

    One load subentry owns exactly one device, identified as
    ``(DOMAIN, subentry_id)`` (see ``entity.LoadSchedulerEntity``), so the
    device *is* the load. The owning hub is found through the device's config
    entries rather than assumed, since several hubs may coexist.
    """
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    subentry_id = next((ident[1] for ident in device.identifiers if ident[0] == DOMAIN), None)
    entry = hass.config_entries.async_get_entry(device.config_entry_id or "")
    if (
        subentry_id is None
        or entry is None
        or entry.domain != DOMAIN
        or subentry_id not in entry.subentries
    ):
        return None
    coordinator = getattr(entry, "runtime_data", None)
    return None if coordinator is None else (coordinator, subentry_id)


def _resolve_load(hass: HomeAssistant, device_id: str) -> tuple[LoadSchedulerCoordinator, str]:
    """Like `_load_for_device`, but a device that isn't a loaded load is an error."""
    load = _load_for_device(hass, device_id)
    if load is None:
        raise ServiceValidationError(
            f"Device {device_id} is not a Load Scheduler load (or its hub is not loaded)"
        )
    return load


def _targeted_loads(
    hass: HomeAssistant, call: ServiceCall
) -> list[tuple[LoadSchedulerCoordinator, str]]:
    """Every load a call targets, deduplicated, validated before anything acts.

    Explicitly named devices and entities must be loads — naming a foreign one
    is a mistake worth an error. Area/floor/label targets are broader by nature
    (a room holds lamps too), so what they pull in that isn't a load is skipped;
    they only fail the call if they match no load at all.
    """
    # The target helper (the service-call one was removed in HA 2026.8). Its
    # selection class was renamed TargetSelectorData → TargetSelection.
    selection_cls = getattr(target_helpers, "TargetSelection", None) or getattr(  # noqa: B009
        target_helpers, "TargetSelectorData"
    )
    selected = target_helpers.async_extract_referenced_entity_ids(hass, selection_cls(call.data))
    # Either field may also be the "all"/"none" match keyword rather than a list.
    devices, entities = call.data.get(ATTR_DEVICE_ID), call.data.get(ATTR_ENTITY_ID)
    explicit_devices = set(devices) if isinstance(devices, list) else set()
    explicit_entities = set(entities) if isinstance(entities, list) else set()
    registry = er.async_get(hass)

    device_ids: dict[str, bool] = {}  # device id → explicitly named
    for device_id in selected.referenced_devices:
        device_ids[device_id] = device_ids.get(device_id, False) or device_id in explicit_devices
    for entity_id in selected.referenced | selected.indirectly_referenced:
        explicit = entity_id in explicit_entities
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            if explicit:
                raise ServiceValidationError(
                    f"{entity_id} does not belong to a Load Scheduler load"
                )
            continue
        device_ids[entry.device_id] = device_ids.get(entry.device_id, False) or explicit

    loads: dict[tuple[str, str], tuple[LoadSchedulerCoordinator, str]] = {}
    for device_id, explicit in sorted(device_ids.items()):
        load = _resolve_load(hass, device_id) if explicit else _load_for_device(hass, device_id)
        if load is not None:
            coordinator, subentry_id = load
            loads[(coordinator.config_entry.entry_id, subentry_id)] = load
    if not loads:
        raise ServiceValidationError("No Load Scheduler load was targeted")
    return list(loads.values())


async def _async_boost_service(call: ServiceCall) -> None:
    """Handle ``load_scheduler.boost``."""
    minutes = call.data.get(ATTR_MINUTES)
    # Resolve every target before acting, so a call naming one bad device does
    # not boost half the others first. A load named twice (its device and one of
    # its entities) is boosted once.
    for coordinator, subentry_id in _targeted_loads(call.hass, call):
        run = minutes
        if run is None:
            # Same default as the boost button: the load's own target runtime.
            rt = coordinator.runtime_for(subentry_id)
            run = rt.target_minutes if rt.target_minutes > 0 else DEFAULT_BOOST_MINUTES
        await coordinator.async_boost(subentry_id, run)


async def _async_adjust_boost_service(call: ServiceCall) -> ServiceResponse:
    """Adjust each targeted active boost by the signed minute delta."""
    return await LoadSchedulerCoordinator.async_adjust_boosts(
        _targeted_loads(call.hass, call), call.data[ATTR_MINUTES]
    )


async def _async_cancel_boost_service(call: ServiceCall) -> ServiceResponse:
    """Explicitly stop targeted active boosts and report their current ends."""
    updated_at = dt_util.utcnow().isoformat()
    result: dict[str, JsonValueType] = {}
    for coordinator, subentry_id in _targeted_loads(call.hass, call):
        await coordinator.async_stop_boost(subentry_id)
        current_end = coordinator.runtime_for(subentry_id).boost_until
        result[subentry_id] = current_end.isoformat() if current_end is not None else None
    return {"boost_until": result, "updated_at": updated_at}


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    """Register the domain-level services once, on the first hub set up.

    Like the bundled card, these are shared resources rather than per-entry
    ones: the handler resolves the hub from the targeted device, and a second
    hub must not re-register (or, on unload, tear down) what the first owns.
    """
    for name, schema in (
        ("schedule_boost", _SCHEDULE_SCHEMA),
        ("adjust_scheduled_boost", _ADJUST_BOOST_SCHEMA),
        ("cancel_scheduled_boost", _CANCEL_BOOST_SCHEMA),
    ):
        if not hass.services.has_service(DOMAIN, name):
            hass.services.async_register(
                DOMAIN,
                name,
                _async_scheduled_service,
                schema=schema,
                supports_response=SupportsResponse.OPTIONAL,
            )
    if not hass.services.has_service(DOMAIN, SERVICE_BOOST):
        hass.services.async_register(
            DOMAIN, SERVICE_BOOST, _async_boost_service, schema=_BOOST_SCHEMA
        )
    if not hass.services.has_service(DOMAIN, SERVICE_ADJUST_BOOST):
        hass.services.async_register(
            DOMAIN,
            SERVICE_ADJUST_BOOST,
            _async_adjust_boost_service,
            schema=_ADJUST_BOOST_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_CANCEL_BOOST):
        hass.services.async_register(
            DOMAIN,
            SERVICE_CANCEL_BOOST,
            _async_cancel_boost_service,
            schema=_CANCEL_BOOST_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )


async def async_setup_entry(hass: HomeAssistant, entry: LoadSchedulerConfigEntry) -> bool:
    """Set up Load Scheduler from the hub config entry."""
    # Loads present when setup starts. Setup awaits a lot before it registers the
    # reload listener below, so a subentry added or removed in that window never
    # triggers a reload. One landing while the platforms are being set up would
    # be missed by some of them (see the check at the end).
    loads_at_start = set(entry.subentries)
    coordinator = LoadSchedulerCoordinator(hass, entry)
    await coordinator.async_load_runtime()
    await coordinator.async_refresh_baseline()
    coordinator.async_setup_listeners()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await _async_register_frontend(hass)
    _async_register_services(hass)

    # Actuation: drive controlled entities + reconcile on startup (catch-up).
    actuator = LoadActuator(hass, coordinator)
    coordinator.actuator = actuator  # let entities signal an explicit stop
    await actuator.async_start()
    entry.async_on_unload(actuator.async_shutdown)
    entry.async_on_unload(coordinator.async_add_listener(actuator.async_handle_update))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    async_listen_for_relay_renames(hass, entry)
    async_update_relay_conflict_issue(hass)
    if set(entry.subentries) != loads_at_start:
        # A load was added/removed mid-setup, before the listener existed:
        # reload once so its entities are created (or torn down).
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LoadSchedulerConfigEntry) -> bool:
    """Unload the hub config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    coordinator = entry.runtime_data
    if coordinator.actuator is not None:
        coordinator.actuator.async_shutdown()
    # HA removes subentries before notifying us. Only the outgoing coordinator
    # still knows which relay a removed load actually owned.
    for sid, (entity, registry_id) in list(coordinator.bindings.items()):
        sub = entry.subentries.get(sid)
        new = actuating_relay(sub.data) if sub else None
        registered = er.async_get(hass).async_get(new) if new else None
        if not entity or entity == new or (registered and registered.id == registry_id):
            continue
        if coordinator.runtime[sid].driven:
            await async_release_relay(hass, entity, registry_id, (entry.entry_id, sid))
    _async_delete_load_issues(hass, coordinator.bindings.keys() - entry.subentries.keys())
    await coordinator.async_close()
    return True


@callback
def _async_delete_load_issues(hass: HomeAssistant, subentry_ids: Iterable[str]) -> None:
    """Remove the repairs of loads that are gone. No later plan would clear them."""
    for sid in subentry_ids:
        for issue in LOAD_ISSUES:
            ir.async_delete_issue(hass, DOMAIN, f"{issue}_{sid}")


async def _async_reload_entry(hass: HomeAssistant, entry: LoadSchedulerConfigEntry) -> None:
    """Reload on options/subentry changes (picks up added/removed loads)."""
    async_update_relay_conflict_issue(hass)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: LoadSchedulerConfigEntry) -> None:
    """Remove only runs that are still demonstrably ours after hub unload."""
    store = RuntimeStore(hass, entry.entry_id)
    for sid, saved in (await store.async_load()).items():
        if saved.get("driven") and (entity := saved.get("controlled_entity")):
            await async_release_relay(
                hass,
                entity,
                saved.get("registry_id"),
                (entry.entry_id, sid),
                last_change=saved.get("relay_changed", ""),
            )
    await store.async_remove()
    async_update_relay_conflict_issue(hass)
    _async_delete_load_issues(hass, entry.subentries)
    # Another hub that still has one of these raises it again with its next plan.
    for issue in (ISSUE_PRICE_UNAVAILABLE, ISSUE_PRICE_GAP):
        ir.async_delete_issue(hass, DOMAIN, issue)
