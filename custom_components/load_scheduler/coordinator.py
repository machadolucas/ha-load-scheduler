"""Hub coordinator: read the price forecast, compute a plan per load.

One coordinator per hub config entry (stored in ``entry.runtime_data``). It
normalises the price entity into UTC slots once, then runs the pure scheduling
engine for every load subentry, keyed by ``subentry_id``. Recompute is
event-driven (price-entity change, a load's target/enable change, a periodic
safety tick) — there is no polling of an external API.

Solar excess is folded into each slot from the configured solar forecast(s)
minus a consumption baseline (an hour-of-day profile from statistics when
available, else a flat value), so the engine values solar slots at the sell
price. Excess is allocated across loads by priority, and a live divert
controller dispatches real-time surplus.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import baseline as baseline_mod
from . import boost as boost_mod
from . import competing, engine, price_source, rationale, reserve, scheduled, solar_source
from .const import (
    CONF_BASELINE_ENTITY,
    CONF_BUY_PRICE_ENTITY,
    CONF_CONSUMPTION_BASELINE_W,
    CONF_CONTROLLED_ENTITY,
    CONF_DELIVERED_ENTITY,
    CONF_FORECAST_PRICE_ENTITY,
    CONF_FORECAST_PRICE_MARGIN,
    CONF_FORECAST_RISK_PCT,
    CONF_RESERVE_ACTIVE,
    CONF_RESERVE_ENTITY,
    CONF_SELL_PRICE_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_SOLAR_HISTORY_DAYS,
    CONF_SOLAR_PRODUCTION,
    CONF_SOLAR_REFERENCE,
    CONF_TARGET_REVISION,
    DEFAULT_BASELINE_W,
    DEFAULT_FORECAST_PRICE_MARGIN,
    DEFAULT_SOLAR_HISTORY_DAYS,
    DOMAIN,
    ERROR_AWAITING_PRICES,
    ISSUE_COMPETING_CONTROLLER,
    ISSUE_PRICE_GAP,
    ISSUE_PRICE_UNAVAILABLE,
    ISSUE_RESERVE_UNUSABLE,
    ISSUE_UNOWNED_RUN,
    LOAD_ISSUES,
    PRICE_DROPOUT_GRACE_S,
    RECORDER_TIMEOUT_S,
    RESERVE_GRACE_S,
    UNOWNED_RUN_HOURS,
    UPDATE_INTERVAL_MINUTES,
    UPDATE_TICK_SECOND,
)
from .engine import Period, RunSource
from .models import LoadConfig, build_load_params
from .persistence import RuntimeStore
from .rationale import PlanRationale
from .units import power_to_watts
from .windows import occurrences

if TYPE_CHECKING:
    from .actuation import LoadActuator

# How often the recorder-backed "delivered today" measurement is recomputed.
DELIVERED_REFRESH_S = 120


def _state_on(value: str, threshold: float | None) -> bool:
    """Whether a recorded state counts as 'delivering'.

    With a power threshold (a numeric feedback sensor) the element is delivering
    at or above it; otherwise an on/off entity simply has to be ``on``. A
    feedback entity can also be a binary_sensor (config allows either), so a
    non-numeric state with a threshold configured falls back to the same on/off
    check the live dot uses (``sensor.py:_actual_state``) instead of silently
    counting as not-delivering — "unavailable"/"unknown" still don't count.
    """
    if threshold is not None:
        try:
            return float(value) >= threshold
        except TypeError, ValueError:
            return str(value).lower() in ("on", "heating")
    return str(value).lower() == "on"


class DeliveryTarget(NamedTuple):
    feedback: str | None
    relay: str | None
    threshold_w: float
    unit: str | None
    live: bool


def _usable(value: str | None) -> bool:
    if value is None:
        return False
    if value in ("on", "heating", "off", "idle"):
        return True
    try:
        return math.isfinite(float(value))
    except ValueError, TypeError:
        return False


def _measure_delivery(
    feedback, relay, start, end, target: DeliveryTarget
) -> tuple[float, str, bool]:
    """Integrate both ordered streams, substituting only for missing feedback."""
    powered = None
    switched = None
    cursor = start
    seconds = 0.0
    sources: set[str] = set()
    incomplete = False

    def accumulate(until):
        nonlocal cursor, seconds, incomplete
        if until <= cursor:
            return
        if powered is not None:
            sources.add("feedback")
            active = powered
        elif switched is not None:
            sources.add("relay")
            active = switched
        else:
            incomplete = True
            active = False
        if active:
            seconds += (until - cursor).total_seconds()
        cursor = until

    for when, is_feedback, row in heapq.merge(
        ((s.last_changed, True, s) for s in feedback),
        ((s.last_changed, False, s) for s in relay),
        key=lambda event: event[0],
    ):
        if when >= end:
            break
        accumulate(when)
        if is_feedback:
            unit = target.unit or getattr(row, "attributes", {}).get("unit_of_measurement")
            threshold = target.threshold_w / power_to_watts(1.0, unit)
            powered = _state_on(row.state, threshold) if _usable(row.state) else None
        else:
            switched = row.state == "on" if row.state in ("on", "off") else None
    accumulate(end)
    source = "mixed" if len(sources) == 2 else next(iter(sources), "unavailable")
    fallback = target.feedback is not None and (not target.live or "relay" in sources)
    return seconds / 60, source, incomplete or fallback


_LOGGER = logging.getLogger(__name__)


@dataclass
class LoadRuntime:
    """Mutable, user-adjustable state for one load (source of truth in memory).

    Persisted to the Store and restored at setup; updated by the load's number /
    switch / boost-button entities.
    """

    target_minutes: float
    enabled: bool = True
    boost_until: datetime | None = None
    # True while the integration itself holds this load's run ON. It lives here,
    # in the persisted runtime, rather than in the actuator's memory because a
    # coexist load is only ever switched *off* by the integration if it was the
    # one that switched it *on*: an in-memory-only flag makes every restart or
    # reload disown a run in progress, and the load then stays on forever
    # (observed on the author's floor heating for three days). One source of
    # truth, mutated through `note_driven` so the debounced save can't drift.
    driven: bool = False
    # Match the saved runtime override to the most recent explicit wizard edit.
    target_revision: int = 0
    scheduled: scheduled.Request | None = None


@dataclass
class LoadPlan:
    """The computed schedule for one load (the coordinator's per-load output)."""

    periods: list[Period] = field(default_factory=list)
    target_minutes: float = 0.0
    enabled: bool = True
    error: str | None = None
    # Rationale the coordinator computes while planning (surfaced by the
    # schedule sensor for the diagnostic card; otherwise discarded).
    delivered_minutes: float = 0.0  # runtime already delivered today
    failsafe: bool = False
    delivery_source: str = "none"
    delivery_provisional: bool = False
    remaining_minutes: float = 0.0  # max(0, target - delivered): what was planned for
    min_service_remaining: float = 0.0  # max(0, min_service - delivered)
    boost_until: datetime | None = None  # active boost end (UTC), else None
    solar_enabled: bool = False  # competed for solar excess this tick
    scheduled_minutes: float = 0.0  # sum of the planned periods' minutes
    est_cost: float | None = 0.0  # euros, when the whole plan can be priced
    solar_prices: list[engine.Slot] = field(default_factory=list, repr=False)
    rationale: PlanRationale | None = None  # narration-ready decision facts
    # Only the current scheduled quarter can be finished on a later refresh.
    # This never survives a reload or comes from an override or failsafe.
    quarter_end: datetime | None = None
    # Retained from the last confirmed ON during a telemetry gap. Only
    # continue it if the relay comes back ON, never start it on that basis.
    awaiting_relay: bool = False
    reserve: dict | None = None
    scheduled_boost: dict | None = None
    charge_supported: bool = False
    daily_progress: dict[str, float | None] = field(default_factory=dict)
    # The plan before boosts and one-shot goals. The next replan stays with it
    # unless another one is clearly better; empty when there is nothing to keep.
    ordinary: list[Period] = field(default_factory=list, repr=False)
    # When the run in progress really began. Every replan starts at "now", so the
    # first period itself only holds what is left of that run.
    run_start: datetime | None = None

    def active_period(self, when: datetime) -> Period | None:
        """The period containing ``when`` (UTC), if any."""
        return next((p for p in self.periods if p.start <= when < p.end), None)

    @property
    def shown_periods(self) -> list[Period]:
        """The periods to display: a run in progress keeps its real start."""
        if self.run_start is None or not self.periods:
            return self.periods
        first = min(self.periods, key=lambda p: p.start)
        return [
            replace(p, start=min(p.start, self.run_start)) if p is first else p
            for p in self.periods
        ]

    def next_period(self, when: datetime) -> Period | None:
        """The run in progress at ``when`` (UTC), else the next one, if any."""
        upcoming = [p for p in self.shown_periods if p.end > when]
        return min(upcoming, key=lambda p: p.start) if upcoming else None


class LoadSchedulerCoordinator(DataUpdateCoordinator[dict[str, LoadPlan]]):
    """Compute and hold every load's plan for one hub."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            # No free-running interval: the safety-net tick is pinned to the
            # clock in ``async_setup_listeners`` (see UPDATE_TICK_SECOND).
            update_interval=None,
            config_entry=entry,
        )
        self.schedule_inputs: dict[str, scheduled.Inputs] = {}
        self._buy_entity: str = entry.data[CONF_BUY_PRICE_ENTITY]
        self._sell_entity: str | None = entry.data.get(CONF_SELL_PRICE_ENTITY)
        solar = entry.data.get(CONF_SOLAR_FORECAST_ENTITY) or []
        self._solar_entities: list[str] = [solar] if isinstance(solar, str) else list(solar)
        self._baseline_kw: float = (
            float(entry.data.get(CONF_CONSUMPTION_BASELINE_W, DEFAULT_BASELINE_W)) / 1000.0
        )
        self._baseline_entity: str | None = entry.data.get(CONF_BASELINE_ENTITY)
        # hour-of-day → kW, built from statistics; None until/unless available.
        self._baseline_profile: dict[int, float] | None = None
        # Auto-measured "delivered today" (minutes), keyed by subentry_id, from
        # the recorder; refreshed on a throttle. Used when a load has no explicit
        # delivered_entity but does have a feedback/controlled entity to measure.
        self._delivered_today: dict[str, float] = {}
        self._delivery_status: dict[str, tuple[str, bool]] = {}
        self._feedback_recheck: CALLBACK_TYPE | None = None
        self._feedback_epoch = 0
        self._delivered_at: datetime | None = None
        # Local date the measurement above belongs to: it must not survive
        # midnight, or the first refreshes of a new day plan against yesterday.
        self._delivered_day: date | None = None
        # Last good reading of each explicit delivered sensor, with its local
        # date, so a dropout doesn't re-plan the whole target.
        self._delivered_last: dict[str, tuple[date, float]] = {}
        # While a load's measurement stands still: the minutes its states have shown
        # since, and until when. Without them every replan would owe the same rest
        # again, and a load running at a flat price would never stop.
        self._delivered_live: dict[str, tuple[float, datetime]] = {}
        # Source-parse failures already warned about (logged on transition only,
        # like the price gap), keyed by a short source label.
        self._source_errors: set[str] = set()
        # Reads the recorder hasn't answered yet, by name.
        self._recorder_reads: dict[str, asyncio.Future] = {}
        # Since when a load's tank forecast has been unusable, by subentry_id.
        self._reserve_failing: dict[str, datetime] = {}
        self._config_cache: dict[str, tuple[object, LoadConfig]] = {}
        self._keep_on_price_cache: tuple[object, list[price_source.ForecastSlot]] | None = None
        # Last usable price slots and when they were read, to ride out a brief
        # price-entity dropout (see PRICE_DROPOUT_GRACE_S).
        self._last_good_slots: list[engine.Slot] = []
        self._last_good_at: datetime | None = None
        # When this hub started: until prices are first read, or the grace runs
        # out, a missing price feed means "not loaded yet", not "dead".
        self._started_at: datetime = dt_util.utcnow()
        # True while the price forecast has slots but none covering *now*; kept
        # so the warning is logged on transition, not on every 5-minute tick.
        self._price_gap: bool = False
        # Predictor price forecast for slots beyond the real horizon.
        self._forecast_entity: str | None = entry.data.get(CONF_FORECAST_PRICE_ENTITY)
        self._forecast_margin: float = float(
            entry.data.get(CONF_FORECAST_PRICE_MARGIN, DEFAULT_FORECAST_PRICE_MARGIN)
        )
        self.solar_fit = solar_source.SolarFit()
        self.forecast_margins: dict[str, float] = {}
        # Per-load runtime state, keyed by subentry_id.
        self.runtime: dict[str, LoadRuntime] = {}
        # Foreign changes seen on each load's controlled entity (see
        # `competing.py`). Persisted alongside the runtime: the pattern only
        # emerges over days, and the user chasing it will restart HA meanwhile.
        self.foreign_log: dict[str, list[competing.ForeignEvent]] = {}
        self._store = RuntimeStore(hass, entry.entry_id)
        # Keep the original binding even while HA replaces a live subentry.
        self.bindings: dict[str, tuple[str | None, str | None]] = {}
        self.restored_control: dict[str, dict] = {}
        self._init_runtime()
        # Set by __init__.py once the actuator is built (for stop-backoff wiring).
        self.actuator: LoadActuator | None = None

    def _init_runtime(self) -> None:
        """Seed runtime state from each load subentry's stored config."""
        for subentry_id in self.config_entry.subentries:
            self.runtime_for(subentry_id)

    def runtime_for(self, subentry_id: str) -> LoadRuntime:
        """The load's runtime state, seeded from its config on first sight.

        ``config_entry.subentries`` is live, so a load can appear after the
        refresh seeded runtime but before its per-load loop reaches it: two
        subentries added back to back, the second landing while the reload the
        first triggered is awaiting the recorder. Indexing ``self.runtime``
        directly then raised ``KeyError`` and failed the whole refresh, which put
        the hub (every load) into setup-retry. Seeding a default keeps every load
        scheduled; ``async_setup_entry`` reloads if the load set changed under it.
        """
        rt = self.runtime.get(subentry_id)
        if rt is None:
            cfg = LoadConfig.from_subentry(self.config_entry.subentries[subentry_id].data)
            entity = cfg.controlled_entity if not cfg.is_informational else None
            registered = er.async_get(self.hass).async_get(entity) if entity else None
            self.bindings[subentry_id] = (entity, registered.id if registered else None)
            rt = self.runtime[subentry_id] = LoadRuntime(
                target_minutes=cfg.target_minutes,
                target_revision=self.config_entry.subentries[subentry_id].data.get(
                    CONF_TARGET_REVISION, 0
                ),
            )
        return rt

    async def async_load_runtime(self) -> None:
        """Restore per-load runtime (target/enabled) from the Store at setup."""
        data = await self._store.async_load()
        for subentry_id, subentry in self.config_entry.subentries.items():
            cfg = LoadConfig.from_subentry(subentry.data)
            saved = data.get(subentry_id, {})
            self.runtime_for(subentry_id)
            entity, registry_id = self.bindings[subentry_id]
            # Registry renames can also happen while the hub is unloaded.
            if (
                entity
                and entity == saved.get("controlled_entity")
                and saved.get("registry_id")
                and (renamed := er.async_get(self.hass).async_get(saved["registry_id"]))
                and renamed.entity_id != entity
            ):
                self.hass.config_entries.async_update_subentry(
                    self.config_entry,
                    subentry,
                    data={**subentry.data, CONF_CONTROLLED_ENTITY: renamed.entity_id},
                )
                entity, registry_id = self.bindings[subentry_id] = (renamed.entity_id, renamed.id)
            # Pre-binding snapshots migrate in place. Prefer the registry ID
            # so renames survive but reuse of an old entity ID cannot transfer a claim.
            same = (
                saved["registry_id"] == registry_id
                if saved.get("registry_id")
                else saved.get("controlled_entity", entity) == entity
            )
            if same and entity:
                self.restored_control[subentry_id] = saved.get("control", {})
            boost_raw = saved.get("boost_until") if same else None
            revision = subentry.data.get(CONF_TARGET_REVISION, 0)
            self.runtime[subentry_id] = LoadRuntime(
                target_revision=revision,
                target_minutes=(
                    saved.get("target_minutes", cfg.target_minutes)
                    if saved.get(CONF_TARGET_REVISION, 0) == revision
                    else cfg.target_minutes
                ),
                enabled=saved.get("enabled", True),
                boost_until=dt_util.parse_datetime(boost_raw) if boost_raw else None,
                scheduled=scheduled.Request.restore(saved.get("scheduled_boost"))
                if same and entity
                else None,
                driven=bool(entity and same and saved.get("driven", False)),
            )
            self.foreign_log[subentry_id] = [
                ev
                for raw in (saved.get("foreign_events", []) if same else [])
                if (ev := competing.ForeignEvent.from_dict(raw)) is not None
            ]

    @callback
    def save_runtime(self) -> None:
        """Include actuator holds even when ownership has not changed."""
        self._store.async_schedule_save(self._runtime_snapshot)

    async def async_close(self) -> None:
        await self._store.async_close(self._runtime_snapshot)

    def _runtime_snapshot(self) -> dict:
        return {
            sid: {
                "target_minutes": rt.target_minutes,
                CONF_TARGET_REVISION: rt.target_revision,
                "enabled": rt.enabled,
                "boost_until": rt.boost_until.isoformat() if rt.boost_until else None,
                **({"scheduled_boost": rt.scheduled.save()} if rt.scheduled else {}),
                "driven": rt.driven,
                "controlled_entity": self.bindings[sid][0],
                "registry_id": self.bindings[sid][1],
                "relay_changed": (
                    relay.last_changed.isoformat()
                    if (relay := self.hass.states.get(self.bindings[sid][0] or ""))
                    else ""
                ),
                "control": (
                    self.actuator.control_snapshot(sid)
                    if self.actuator
                    else self.restored_control.get(sid, {})
                ),
                "foreign_events": [ev.as_dict() for ev in self.foreign_log.get(sid, [])],
            }
            for sid, rt in self.runtime.items()
            if sid in self.config_entry.subentries
        }

    def load_config(self, subentry_id: str) -> LoadConfig:
        """The static config for a load subentry.

        Cached per subentry: the actuator asks for it several times per load on
        every watched state change (net-energy samples arrive every few seconds),
        and re-parsing the subentry each time is pure waste. Keyed on the data
        mapping's identity — a reconfigure replaces the subentry (and its data)
        rather than mutating it, so a stale entry can't be served.
        """
        data = self.config_entry.subentries[subentry_id].data
        cached = self._config_cache.get(subentry_id)
        if cached is not None and cached[0] is data:
            return cached[1]
        cfg = LoadConfig.from_subentry(data)
        self._config_cache[subentry_id] = (data, cfg)
        return cfg

    @callback
    def _update_price_issue(self, *, has_slots: bool) -> None:
        """Raise/clear a repair issue reflecting price-source usability."""
        if has_slots:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PRICE_UNAVAILABLE)
        else:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_PRICE_UNAVAILABLE,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_PRICE_UNAVAILABLE,
                translation_placeholders={"entity": self._buy_entity},
            )

    @callback
    def _update_price_gap_issue(self, slots: list[engine.Slot], now_utc: datetime) -> None:
        """Flag a forecast that has slots but none covering *now*.

        A price entity anchored to a market day (or one that simply lags) can
        return a full, healthy-looking list whose first slot is still in the
        future. Every load then plans around a hole it cannot see, silently — the
        exact failure that hid a nightly 00:00-01:00 blind spot for weeks. Kept
        separate from ISSUE_PRICE_UNAVAILABLE so a dead sensor raises one issue,
        not two, and logged only on transition so a 5-minute tick can't spam.
        """
        if not slots:  # already covered by ISSUE_PRICE_UNAVAILABLE
            covered = True
        else:
            covered = any(s.start <= now_utc < s.end for s in slots)
        if covered:
            if self._price_gap:
                _LOGGER.info("Price forecast covers the current time again")
            self._price_gap = False
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PRICE_GAP)
            return
        first = min(s.start for s in slots)
        if not self._price_gap:
            _LOGGER.warning(
                "Price forecast %s has no slot covering now; earliest is %s",
                self._buy_entity,
                first.isoformat(),
            )
        self._price_gap = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_PRICE_GAP,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PRICE_GAP,
            translation_placeholders={
                "entity": self._buy_entity,
                "first_slot": dt_util.as_local(first).isoformat(timespec="minutes"),
            },
        )

    @callback
    def note_driven(self, subentry_id: str, driven: bool) -> None:
        """Record whether the integration currently holds this load's run ON.

        Called by the actuator for every ownership change. Persisted through the
        same debounced save as the rest of the runtime — writes happen only on a
        real transition (a command it actually sent, or a foreign change), never
        on a tick, so this cannot turn into a write per reconcile.
        """
        rt = self.runtime.get(subentry_id)
        if rt is None or rt.driven == driven:
            return
        rt.driven = driven
        self._store.async_schedule_save(self._runtime_snapshot)

    @callback
    def note_foreign_change(self, subentry_id: str, ev: competing.ForeignEvent) -> None:
        """Record a foreign change to a load's controlled entity and re-assess.

        Called by the actuator for every change it did not make itself. The log
        is pruned on the way in so it can never outgrow its window or its cap.
        """
        self.foreign_log[subentry_id] = competing.prune(
            [*self.foreign_log.get(subentry_id, []), ev], ev.when
        )
        self._store.async_schedule_save(self._runtime_snapshot)
        self._update_competing_issue(subentry_id)

    @callback
    def _update_competing_issue(self, subentry_id: str) -> None:
        """Raise/clear "something else is driving this load" for one load."""
        subentry = self.config_entry.subentries.get(subentry_id)
        if subentry is None:
            return
        issue_id = f"{ISSUE_COMPETING_CONTROLLER}_{subentry_id}"
        verdict = competing.assess(
            self.foreign_log.get(subentry_id, []),
            dt_util.utcnow(),
            dt_util.get_default_time_zone(),
        )
        if not verdict.competing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        cfg = LoadConfig.from_subentry(subentry.data)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_COMPETING_CONTROLLER,
            translation_placeholders={
                "name": subentry.title,
                "entity": cfg.controlled_entity or "",
                "count": str(verdict.count),
                "scripted": str(verdict.scripted_count),
                "in_period": str(verdict.in_period_count),
                "last_change": (
                    dt_util.as_local(verdict.last).isoformat(timespec="minutes")
                    if verdict.last
                    else ""
                ),
            },
        )

    @callback
    def _update_unowned_run_issue(
        self, subentry_id: str, cfg: LoadConfig, plan: LoadPlan, now_utc: datetime
    ) -> None:
        """Flag a coexist load that is on with nobody left to switch it off.

        A coexist load is deliberately never switched off by the integration
        unless it started the run — so an unowned run outside every scheduled
        period ends only when whoever started it says so. If nobody does, the
        load simply stays on: no error, no wrong plan, just a heater burning for
        days (exactly how the lost-ownership bug hid). The actuator owns the
        on-since/ownership facts; this only decides when the silence is long
        enough to be worth breaking.
        """
        issue_id = f"{ISSUE_UNOWNED_RUN}_{subentry_id}"
        since = self.actuator.unowned_on_since(subentry_id) if self.actuator is not None else None
        if (
            not cfg.coexist
            or since is None
            or plan.active_period(now_utc) is not None
            or now_utc - since < timedelta(hours=UNOWNED_RUN_HOURS)
        ):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_UNOWNED_RUN,
            translation_placeholders={
                "name": self.config_entry.subentries[subentry_id].title,
                "entity": cfg.controlled_entity or "",
                "hours": str(UNOWNED_RUN_HOURS),
                "since": dt_util.as_local(since).isoformat(timespec="minutes"),
            },
        )

    @callback
    def _update_reserve_issue(
        self, subentry_id: str, cfg: LoadConfig, plan: LoadPlan, now_utc: datetime
    ) -> None:
        """Say so when a load no longer follows its tank forecast.

        It then heats by its daily fallback target, which looks like a normal plan:
        nothing else tells that the stored heat is being ignored.
        """
        issue_id = f"{ISSUE_RESERVE_UNUSABLE}_{subentry_id}"
        problem = (plan.reserve or {}).get("problem")
        if problem is None:
            self._reserve_failing.pop(subentry_id, None)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        since = self._reserve_failing.setdefault(subentry_id, now_utc)
        if now_utc - since < timedelta(seconds=RESERVE_GRACE_S):
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_RESERVE_UNUSABLE,
            translation_placeholders={
                "name": self.config_entry.subentries[subentry_id].title,
                "entity": cfg.reserve_entity or "",
                "problem": problem,
                "since": dt_util.as_local(since).strftime("%Y-%m-%d %H:%M"),
            },
        )

    @callback
    def _refresh_competing_issues(self) -> None:
        """Re-assess every load's foreign-change log on the periodic tick.

        Evidence decays with *time*, not with new events, so without this an
        issue raised by an automation that has since been disabled would sit
        there forever — the very silence the detector exists to break.
        """
        for subentry_id in list(self.foreign_log):
            if subentry_id not in self.config_entry.subentries:
                # Load removed: forget its history and the issues it left behind.
                del self.foreign_log[subentry_id]
                for issue in LOAD_ISSUES:
                    ir.async_delete_issue(self.hass, DOMAIN, f"{issue}_{subentry_id}")
                continue
            self.foreign_log[subentry_id] = competing.prune(
                self.foreign_log[subentry_id], dt_util.utcnow()
            )
            self._update_competing_issue(subentry_id)

    @callback
    def async_setup_listeners(self) -> None:
        """Recompute whenever a watched source entity changes."""
        watched = [self._buy_entity]
        if self._sell_entity:
            watched.append(self._sell_entity)
        if self._forecast_entity:
            watched.append(self._forecast_entity)
        watched.extend(self._solar_entities)
        # An explicit delivered sensor reaching the target should stop the run
        # now, not at the next 5-minute tick (the refresh is debounced).
        for subentry in self.config_entry.subentries.values():
            # Replan on updated tank losses, including draws between price ticks.
            if subentry.data.get(CONF_RESERVE_ACTIVE) is True and (
                sensor := subentry.data.get(CONF_RESERVE_ENTITY)
            ):
                watched.append(sensor)
            if delivered := subentry.data.get(CONF_DELIVERED_ENTITY):
                watched.append(delivered)
        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, watched, self._handle_source_change)
        )
        feedback = {
            target.feedback for target in self._delivered_targets().values() if target.feedback
        }
        if feedback:
            self.config_entry.async_on_unload(
                async_track_state_change_event(self.hass, feedback, self._feedback_changed)
            )
            self.config_entry.async_on_unload(self._cancel_feedback_recheck)
        # Safety-net replan every 5 minutes, just past the mark, so one always
        # follows each quarter-hour price boundary within seconds.
        self.config_entry.async_on_unload(
            async_track_time_change(
                self.hass,
                self._handle_source_change,
                minute=list(range(0, 60, UPDATE_INTERVAL_MINUTES)),
                second=UPDATE_TICK_SECOND,
            )
        )
        # Rebuild the statistics baseline once a day (slow-changing).
        self.config_entry.async_on_unload(
            async_track_time_change(
                self.hass, self._async_daily_baseline, hour=3, minute=30, second=0
            )
        )

    @callback
    def _cancel_feedback_recheck(self) -> None:
        if self._feedback_recheck:
            self._feedback_recheck()
            self._feedback_recheck = None

    @callback
    def _feedback_changed(self, event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if _usable(old.state if old else None) == _usable(new.state if new else None):
            return  # ordinary power samples never trigger a recorder query
        if self._feedback_recheck is None:
            # Batch sensors restoring together and allow the recorder to catch up.
            self._feedback_recheck = async_call_later(self.hass, 3, self._recheck_feedback)

    @callback
    def _recheck_feedback(self, _now) -> None:
        self._feedback_recheck = None
        self._feedback_epoch += 1
        self._delivered_at = None
        self._handle_source_change(None)

    @callback
    def _async_daily_baseline(self, _now) -> None:
        self.config_entry.async_create_task(self.hass, self.async_refresh_baseline(), "ls_baseline")

    @callback
    def _handle_source_change(self, _event) -> None:
        self.config_entry.async_create_task(
            self.hass, self.async_request_refresh(), "ls_source_change"
        )

    # User actions refresh immediately rather than through the 10 s debouncer:
    # a boost pressed (or a load disabled) just after any other refresh would
    # otherwise take up to 10 s to reach the relay. They're rare and cheap.
    async def async_set_target(self, subentry_id: str, minutes: float) -> None:
        """Update a load's target, persist it, and recompute."""
        self.runtime_for(subentry_id).target_minutes = minutes
        self._store.async_schedule_save(self._runtime_snapshot)
        await self.async_refresh()

    async def async_set_enabled(self, subentry_id: str, enabled: bool) -> None:
        """Enable/disable a load, persist it, and recompute."""
        self.runtime_for(subentry_id).enabled = enabled
        self._store.async_schedule_save(self._runtime_snapshot)
        await self.async_refresh()

    async def async_boost(self, subentry_id: str, minutes: float) -> None:
        """Force a load to run now for ``minutes`` (overrides price + enable)."""
        self.runtime_for(subentry_id).boost_until = dt_util.utcnow() + timedelta(minutes=minutes)
        self._store.async_schedule_save(self._runtime_snapshot)
        await self.async_refresh()

    async def async_cancel_boost(self, subentry_id: str) -> None:
        """Cancel an active boost, persist, and recompute."""
        self.runtime_for(subentry_id).boost_until = None
        self._store.async_schedule_save(self._runtime_snapshot)
        await self.async_refresh()

    @staticmethod
    async def async_adjust_boosts(loads, minutes: float) -> dict:
        """Validate and commit the entire batch before yielding to another service."""
        now = dt_util.utcnow()
        updates = []
        try:
            for coordinator, sid in loads:
                rt = coordinator.runtime_for(sid)
                updates.append((rt, boost_mod.adjusted_end(now, rt.boost_until, minutes)))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        for rt, end in updates:
            rt.boost_until = end
        hubs = dict.fromkeys(coordinator for coordinator, _ in loads)
        for hub in hubs:
            hub.save_runtime()
        for hub in hubs:
            await hub.async_refresh()
        # A concurrent cancellation during the refresh must be reflected.
        return {
            "boost_until": {
                sid: end.isoformat() if (end := coordinator.runtime_for(sid).boost_until) else None
                for coordinator, sid in loads
            },
            "updated_at": now.isoformat(),
        }

    async def async_adjust_boost(self, subentry_id: str, minutes: float) -> str | None:
        result = await self.async_adjust_boosts([(self, subentry_id)], minutes)
        return result["boost_until"][subentry_id]

    async def async_stop_boost(self, subentry_id: str) -> None:
        """Explicitly cancel an active boost and stop our current run.

        An expired boost is not an instruction to stop: it may have returned
        to the normal schedule, which must not be interrupted by a stale cancel.
        Clear the boost synchronously before the manual-stop await so an
        overlapping relative adjustment cannot extend a boost being cancelled.
        """
        rt = self.runtime_for(subentry_id)
        now = dt_util.utcnow()
        if rt.boost_until is None or rt.boost_until <= now:
            return
        rt.boost_until = None
        self._store.async_schedule_save(self._runtime_snapshot)
        if self.actuator is not None:
            await self.actuator.async_manual_stop(subentry_id)
        await self.async_refresh()

    def keep_on_price_slots(self) -> list[price_source.ForecastSlot]:
        """Confirmed buy intervals for live control, without predictor estimates.

        Cache against the HA State object so repeated actuator/sensor reads do
        not reparse the forecast. An unavailable feed must release this rule
        even if its old forecast attributes are still attached.
        """
        state = self.hass.states.get(self._buy_entity)
        cached = self._keep_on_price_cache
        if cached is not None and cached[0] is state:
            return cached[1]
        slots = []
        try:
            slots = price_source.slots_from_state(state)
        except price_source.PriceFormatError:
            pass
        self._keep_on_price_cache = (state, slots)
        return slots

    def current_buy_price(self, now: datetime) -> float | None:
        return price_source.buy_price_at(self.keep_on_price_slots(), now)

    def _price_slots(self) -> list[engine.Slot]:
        """Real price slots, optionally extended with the predictor's forecast.

        The optional forecast entity supplies slots *beyond* the real day-ahead
        horizon (e.g. a wind/temperature/solar-based estimate of the following
        day), with a confidence margin added to its buy price so the engine only
        defers to a forecast window when it is cheaper than the known prices by
        more than that margin. This is what lets a load bet "skip the next 24 h,
        the following 24 h will be cheaper" using 72 h weather forecasts.
        """
        buy_state = self.hass.states.get(self._buy_entity)
        real = price_source.slots_from_state(buy_state)
        if not real or real[-1].end <= dt_util.utcnow():
            raise price_source.PriceFormatError("no current or future published prices")
        if self._sell_entity:
            sell_state = self.hass.states.get(self._sell_entity)
            if sell_state is not None:
                # An optional sell feed going dead must not throw away a healthy
                # buy forecast (and with it every load's plan): keep buy-only
                # slots, whose embedded sell (if any) still stands.
                try:
                    sell = price_source.slots_from_state(sell_state)
                except price_source.PriceFormatError as err:
                    self._note_source_error("sell", err)
                else:
                    self._clear_source_error("sell")
                    real = price_source.merge_sell(real, sell)
        combined = list(real) + self._forecast_slots(real)
        return [
            engine.Slot(start=fs.start, end=fs.end, buy=fs.buy, sell=fs.sell) for fs in combined
        ]

    def _ride_out_price_dropout(
        self, slots: list[engine.Slot], now_utc: datetime
    ) -> list[engine.Slot]:
        """Fresh slots, or the last good ones during a brief price dropout.

        A price entity briefly unavailable (template reload, integration
        restart) left no slots, and every load fell straight to its failsafe
        start: a water heater whose failsafe window was open ran for the seconds
        until prices came back. Prices published minutes ago are still right, so
        they stand in for up to PRICE_DROPOUT_GRACE_S while they still cover
        *now*. The repair issue still reflects the live entity.
        """
        if slots:
            self._last_good_slots, self._last_good_at = slots, now_utc
            return slots
        cached, at = self._last_good_slots, self._last_good_at
        if (
            cached
            and at is not None
            and (now_utc - at).total_seconds() <= PRICE_DROPOUT_GRACE_S
            and any(s.start <= now_utc < s.end for s in cached)
        ):
            _LOGGER.debug("Price source unusable; planning on prices read at %s", at)
            return cached
        return slots

    def _awaiting_first_prices(self, now_utc: datetime) -> bool:
        """Freshly started and no prices read yet, within the grace."""
        return (
            self._last_good_at is None
            and (now_utc - self._started_at).total_seconds() <= PRICE_DROPOUT_GRACE_S
        )

    def _forecast_slots(
        self, real: list[price_source.ForecastSlot]
    ) -> list[price_source.ForecastSlot]:
        """Predictor forecast slots beyond the real-price horizon (+ margin)."""
        self.forecast_margins = {}
        if not self._forecast_entity:
            return []
        state = self.hass.states.get(self._forecast_entity)
        if state is None:
            return []
        try:
            forecast = price_source.slots_from_state(state)
        except price_source.PriceFormatError as err:
            self._note_source_error("forecast", err)
            return []
        self._clear_source_error("forecast")
        # Extend from the real feed's *end*, not its last start: with an hourly
        # real tail and a quarter-hourly forecast, the forecast's :15/:30/:45
        # slots would otherwise overlap the last real hour and count the same
        # wall time twice. A forecast slot straddling the seam is clipped.
        real_end = max((s.end for s in real), default=None)
        out: list[price_source.ForecastSlot] = []
        risk = self.config_entry.data.get(CONF_FORECAST_RISK_PCT)
        margins = []
        for f in forecast:
            start = f.start if real_end is None else max(f.start, real_end)
            if f.end <= start:
                continue
            margin = f.margin(self._forecast_margin, risk)
            margins.append(margin)
            out.append(
                price_source.ForecastSlot(start=start, end=f.end, buy=f.buy + margin, sell=f.sell)
            )
        if margins:
            self.forecast_margins = {
                "min": min(margins),
                "max": max(margins),
                "discounted_slots": sum(m < self._forecast_margin for m in margins),
            }
        return out

    @callback
    def _note_source_error(self, source: str, err: Exception) -> None:
        """Warn once when an optional source becomes unusable (then debug)."""
        if source in self._source_errors:
            _LOGGER.debug("%s source still unusable: %s", source, err)
            return
        self._source_errors.add(source)
        _LOGGER.warning("%s source unusable: %s", source, err)

    @callback
    def _clear_source_error(self, source: str) -> None:
        if source in self._source_errors:
            self._source_errors.discard(source)
            _LOGGER.info("%s source usable again", source)

    def _excess_by_slot(self, slots: list[engine.Slot]) -> list[solar_source.SolarPeriod]:
        """Build a disjoint surplus timeline on the remaining forecast and price edges."""
        if not slots:
            return []
        forecasts: list[list[solar_source.SolarPeriod]] = []
        for entity_id in self._solar_entities:
            state = self.hass.states.get(entity_id)
            if (
                state is None
                or state.state in ("unknown", "unavailable")
                or state.attributes.get("dataCorrect") is False
                or state.attributes.get("stale") is True
            ):
                continue
            try:
                forecasts.append(solar_source.parse_solar(dict(state.attributes)))
            except solar_source.SolarFormatError as err:
                self._note_source_error(f"Solar {entity_id}", err)
            else:
                self._clear_source_error(f"Solar {entity_id}")
        boundaries = sorted({t for slot in slots for t in (slot.start, slot.end)})
        surplus: list[solar_source.SolarPeriod] = []
        for pv in solar_source.merge_solar(*forecasts):
            for start, end in solar_source.interval_parts(
                max(pv.start, boundaries[0]), min(pv.end, boundaries[-1]), boundaries
            ):
                # If PV starts or ends inside a price slot, baseline consumption
                # outside that interval cannot offset exports inside it.
                power = pv.power_kw * self.solar_fit.factor - self._baseline_kw_for(
                    engine.Slot(start, end, buy=0.0)
                )
                if power > 0:
                    surplus.append(solar_source.SolarPeriod(start, end, power))
        return surplus

    def _baseline_kw_for(self, slot: engine.Slot) -> float:
        """Baseline consumption (kW) for a slot: hour profile, else the flat value."""
        if self._baseline_profile:
            hour = dt_util.as_local(slot.start).hour
            return self._baseline_profile.get(hour, self._baseline_kw)
        return self._baseline_kw

    async def _async_read_recorder[T](
        self, name: str, read: Callable[[], T], use: Callable[[T], None]
    ) -> None:
        """Run one history read and ``use`` its answer; wait RECORDER_TIMEOUT_S at most.

        After that the caller plans without it, but the answer is still used when it
        comes: a database that is merely slow would never be heard otherwise. A read
        that hangs can't be stopped. Until it returns, the next one of the same name
        isn't started either: a stalled database would collect threads.
        """
        from homeassistant.components.recorder import get_instance

        earlier = self._recorder_reads.get(name)
        if earlier is not None and not earlier.done():
            raise TimeoutError(f"the previous {name} read has not returned yet")
        job = get_instance(self.hass).async_add_executor_job(read)
        self._recorder_reads[name] = job
        try:
            await asyncio.wait({job}, timeout=RECORDER_TIMEOUT_S)  # doesn't cancel the job
            if not job.done():
                raise TimeoutError(f"no answer to the {name} read in {RECORDER_TIMEOUT_S} s")
        except BaseException:
            job.add_done_callback(partial(self._use_late_answer, use))
            raise
        use(job.result())

    @callback
    def _use_late_answer[T](self, use: Callable[[T], None], job: asyncio.Future[T]) -> None:
        """Nobody waits for this answer any more: replan with it, if there is one."""
        if job.cancelled() or job.exception() is not None or self._shutdown_requested:
            return
        use(job.result())
        self._handle_source_change(None)

    async def _async_fit_solar(self) -> None:
        """Read two daily sensors once at setup and on the daily baseline refresh."""
        data = self.config_entry.data
        reference = data.get(CONF_SOLAR_REFERENCE)
        production = data.get(CONF_SOLAR_PRODUCTION)
        if not reference or not production or reference == production or not self._solar_entities:
            return
        days = int(data.get(CONF_SOLAR_HISTORY_DAYS, DEFAULT_SOLAR_HISTORY_DAYS))
        end = dt_util.start_of_local_day()
        start = dt_util.as_utc(end - timedelta(days=days + 1))

        def fit():
            from homeassistant.components.recorder.history import state_changes_during_period

            def rows(entity):
                return state_changes_during_period(
                    self.hass,
                    start,
                    dt_util.as_utc(end),
                    entity,
                    no_attributes=False,
                    include_start_time_state=False,
                ).get(entity, [])

            return solar_source.fit_daily_production(
                rows(reference), rows(production), end.tzinfo, end.date(), days
            )

        def use(result: solar_source.SolarFit) -> None:
            self.solar_fit = result

        try:
            await self._async_read_recorder("solar", fit, use)
        except Exception:
            # Missing history must never prevent a price-based plan.
            _LOGGER.debug("Could not read solar production history", exc_info=True)

    async def async_refresh_baseline(self) -> None:
        """Rebuild what is learned from history: the solar factor and the baseline.

        At the same time, so a stalled database delays the start only once.
        """
        await asyncio.gather(self._async_fit_solar(), self._async_profile_consumption())

    async def _async_profile_consumption(self) -> None:
        """Rebuild the hour-of-day baseline from the consumption sensor's stats.

        Best-effort: silently keeps the flat baseline if the recorder isn't
        available or the sensor has no statistics yet.
        """
        if not self._baseline_entity:
            return
        try:
            from homeassistant.components.recorder.statistics import (
                statistics_during_period,
            )
        except ImportError:
            return
        end = dt_util.utcnow()
        start = end - timedelta(days=7)
        try:
            await self._async_read_recorder(
                "baseline",
                partial(
                    statistics_during_period,
                    self.hass,
                    start,
                    end,
                    {self._baseline_entity},
                    "hour",
                    None,
                    {"mean"},
                ),
                self._use_consumption,
            )
        except Exception as err:  # noqa: BLE001 - recorder may be unavailable
            _LOGGER.debug("Baseline statistics unavailable: %s", err)

    def _use_consumption(self, stats: dict) -> None:
        samples: list[tuple[int, float]] = []
        for row in stats.get(self._baseline_entity, []):
            mean = row.get("mean")
            if mean is None:
                continue
            ts = row["start"]
            when = (
                dt_util.utc_from_timestamp(ts)
                if isinstance(ts, int | float)
                else dt_util.as_utc(ts)
            )
            samples.append((dt_util.as_local(when).hour, float(mean)))
        if profile := baseline_mod.build_hourly_profile(samples):
            self._baseline_profile = profile

    async def _maybe_refresh_delivered(self, now_utc: datetime) -> None:
        """Refresh auto-measured delivered-today, throttled to ~2 min."""
        today = dt_util.as_local(now_utc).date()
        if self._delivered_day is not None and self._delivered_day != today:
            # A new local day: yesterday's on-time must not be planned against,
            # even for the one refresh until the query below lands (or if the
            # recorder is failing and it never does).
            self._delivered_today = {}
            self._delivery_status.clear()
            self._delivered_day = today
            self._delivered_at = None
        if (
            self._delivered_at is None
            or (now_utc - self._delivered_at).total_seconds() >= DELIVERED_REFRESH_S
        ):
            await self.async_refresh_delivered()

    def _delivered_targets(self) -> dict[str, DeliveryTarget]:
        """Always read the day's feedback, even if its live state hasn't restored."""
        return {
            sid: self._delivery_target(cfg)
            for sid in self.config_entry.subentries
            if not (cfg := self.load_config(sid)).delivered_entity
            and not cfg.is_informational
            and (cfg.feedback_entity or cfg.controlled_entity)
        }

    def _delivery_target(self, cfg: LoadConfig) -> DeliveryTarget:
        fb = self.hass.states.get(cfg.feedback_entity) if cfg.feedback_entity else None
        return DeliveryTarget(
            cfg.feedback_entity,
            cfg.controlled_entity,
            cfg.feedback_idle_w,
            fb.attributes.get("unit_of_measurement") if fb else None,
            _usable(fb.state if fb else None),
        )

    def _live_minutes(self, cfg: LoadConfig, start: datetime, end: datetime) -> float:
        """On-time between two instants, as far as the current states confirm it.

        A power sensor samples all the time, so its last change says nothing about
        how long the element has been drawing: it tells whether, the relay since when.
        """
        relay = self.hass.states.get(cfg.controlled_entity) if cfg.controlled_entity else None
        fb = self.hass.states.get(cfg.feedback_entity) if cfg.feedback_entity else None
        since = relay.last_changed if relay and relay.state == "on" else None
        if fb and _usable(fb.state):
            target = self._delivery_target(cfg)
            if not _state_on(fb.state, target.threshold_w / power_to_watts(1.0, target.unit)):
                return 0.0
            since = since or fb.last_changed
        if since is None:
            return 0.0
        return max(0.0, (end - max(start, since)).total_seconds() / 60)

    def _count_live(self, sid: str, cfg: LoadConfig) -> float:
        """Today's minutes since the last measurement, as far as the states show them.

        Counted on from pass to pass, so nothing is counted twice and a run that
        ended in between keeps what an earlier pass saw of it.
        """
        now = dt_util.utcnow()
        midnight = dt_util.as_utc(dt_util.start_of_local_day())
        minutes, since = self._delivered_live.get(sid, (0.0, midnight))
        if since < midnight:
            minutes, since = 0.0, midnight
        minutes += self._live_minutes(cfg, since, now)
        self._delivered_live[sid] = (minutes, now)
        return minutes

    async def async_refresh_delivered(self) -> None:
        """Measure local-day delivery, counting confirmed idle time as zero."""
        epoch = self._feedback_epoch
        targets = self._delivered_targets()
        if not targets:
            return
        try:
            from homeassistant.components.recorder.history import (
                state_changes_during_period,
            )
        except ImportError:
            return
        start = dt_util.as_utc(dt_util.start_of_local_day())
        end = dt_util.utcnow()
        # What was counted before this instant is in the answer, what comes after isn't.
        counted = {sid: self._count_live(sid, self.load_config(sid)) for sid in targets}

        # Reuse the same history query across midnight. A one-shot request
        # has a fixed origin independent of the daily target's reset.
        pending = {
            sid: r
            for sid in targets
            if (r := self.runtime_for(sid).scheduled) and r.minutes and not r.outcome
        }

        def _measure():
            def rows(entity_id, since, *, attributes=False):
                if not entity_id:
                    return []
                return state_changes_during_period(
                    self.hass,
                    since,
                    end,
                    entity_id,
                    no_attributes=not attributes,
                    include_start_time_state=True,
                ).get(entity_id, [])

            daily, delivered = {}, {}
            for sid, target in targets.items():
                request = pending.get(sid)
                since = min(start, request.created) if request else start
                feedback = rows(
                    target.feedback, since, attributes=target.unit is None and not target.live
                )
                relay = rows(target.relay, since)
                daily[sid] = _measure_delivery(feedback, relay, start, end, target)
                if request:
                    delivered[sid] = _measure_delivery(
                        feedback, relay, request.created, min(end, request.deadline), target
                    )[0]
            return daily, delivered

        def _use(answer) -> None:
            readings, measured = answer
            for sid, minutes in measured.items():
                rt = self.runtime.get(sid)
                request = pending[sid]
                if rt and rt.scheduled is request and minutes >= request.delivered:
                    rt.scheduled = replace(
                        request, delivered=minutes, measured_until=end.timestamp()
                    )
                    self.save_runtime()
            day = dt_util.as_local(end).date()
            if day != dt_util.now().date():
                return  # too late: the count has started from zero again
            self._delivered_today = {sid: value for sid, (value, _, _) in readings.items()}
            self._delivery_status.update(
                {sid: (source, provisional) for sid, (_, source, provisional) in readings.items()}
            )
            if epoch == self._feedback_epoch:
                self._delivered_at = end
            self._delivered_day = day
            for sid, before in counted.items():
                minutes, until = self._delivered_live[sid]
                self._delivered_live[sid] = (max(0.0, minutes - before), until)

        try:
            await self._async_read_recorder("delivery", _measure, _use)
            self._clear_source_error("Recorder")
        except Exception as err:  # noqa: BLE001 - recorder may be unavailable
            if isinstance(err, TimeoutError):
                self._note_source_error("Recorder", err)
            for sid in targets:
                self._delivery_status[sid] = (
                    "last_known" if sid in self._delivered_today else "unavailable",
                    True,
                )
                self._count_live(sid, self.load_config(sid))
            _LOGGER.debug("Delivered-today measurement unavailable: %s", err)

    def _scheduled_live_delivery(self, request, cfg, now):
        """During recorder outages credit only time confirmed by the current states.

        Advance the cursor so overlapping refreshes cannot credit the same
        segment twice. Recovered history measures from the original start.
        """
        end = min(now, request.deadline)
        start = max(request.created, datetime.fromtimestamp(request.measured_until, now.tzinfo))
        if end <= start:
            return request
        minutes = self._live_minutes(cfg, start, end)
        return replace(
            request, delivered=request.delivered + minutes, measured_until=end.timestamp()
        )

    def _solar_enabled(self, cfg: LoadConfig) -> bool:
        return cfg.allow_solar and bool(self._solar_entities)

    def _delivered_minutes(self, cfg: LoadConfig, subentry_id: str) -> float:
        """Runtime already delivered today (minutes).

        With an explicit ``delivered_entity`` the sensor's unit is interpreted
        (h/min/s, or kWh/Wh via ``draw_kw``). Otherwise the integration measures
        it itself — the on-time of the feedback element (or the controlled entity)
        since local midnight, from the recorder (see ``_measure_delivered``) — so
        no extra sensor is needed. Either way, a load that already ran enough this
        period shrinks/skips its planned run. While a measurement is missing, the
        on-time that the states show is counted on top of the last one.
        """
        if not cfg.delivered_entity:
            live, _until = self._delivered_live.get(subentry_id, (0.0, None))
            return self._delivered_today.get(subentry_id, 0.0) + live
        state = self.hass.states.get(cfg.delivered_entity)
        today = dt_util.as_local(dt_util.utcnow()).date()
        try:
            value = float(state.state) if state is not None else None
        except TypeError, ValueError:
            value = None
        if state is None or value is None or not math.isfinite(value):
            # A dropout (unavailable/unknown) must not read as "nothing delivered
            # yet" and re-plan the whole target: hold today's last good value.
            last = self._delivered_last.get(subentry_id)
            if last is not None and last[0] != today:
                last = None
            self._delivery_status[subentry_id] = ("last_known" if last else "unavailable", True)
            return (last[1] if last else 0.0) + self._count_live(subentry_id, cfg)
        self._delivery_status[subentry_id] = ("sensor", False)
        self._delivered_live[subentry_id] = (0.0, dt_util.utcnow())
        unit = str(state.attributes.get("unit_of_measurement", "")).lower()
        if unit in ("h", "hr", "hrs", "hour", "hours"):
            minutes = value * 60.0
        elif unit in ("s", "sec", "secs", "second", "seconds"):
            minutes = value / 60.0
        elif unit in ("kwh", "wh"):
            kwh = value / 1000.0 if unit == "wh" else value
            minutes = (kwh / cfg.draw_kw * 60.0) if cfg.draw_kw else 0.0
        else:
            minutes = value  # minutes (explicit or assumed)
        self._delivered_last[subentry_id] = (today, minutes)
        return minutes

    def _failsafe_periods(self, cfg: LoadConfig, rt: LoadRuntime, now: datetime) -> list[Period]:
        """A fixed-time fallback run used when no price forecast is available."""
        if cfg.failsafe_start is None:
            return []
        minutes = max(rt.target_minutes, cfg.min_service_minutes)
        if minutes <= 0:
            return []
        # One start per local date, including during a repeated hour. Keep
        # yesterday's occurrence if it is still running across midnight.
        instant = dt_util.as_utc(now)
        tz = now.tzinfo or dt_util.get_default_time_zone()
        starts = [
            dt_util.as_utc(
                occurrences(now.date() + timedelta(days=delta), cfg.failsafe_start, tz)[0]
            )
            for delta in (-1, 0, 1)
        ]
        duration = timedelta(minutes=minutes)
        start = next(s for s in starts if s + duration > instant)
        end = start + timedelta(minutes=minutes)
        return [Period(start, end, RunSource.GRID, None)]

    @staticmethod
    def _boost_periods(
        periods: list[Period],
        start: datetime,
        end: datetime,
        base_slots: list[engine.Slot],
        planned_slots: list[engine.Slot],
        draw_kw: float | None,
        solar: bool,
    ) -> list[Period]:
        """Price forced runtime at buy and any adjoining scheduled runtime as planned."""
        periods = engine.merge_periods([*periods, Period(start, end, RunSource.GRID, None)])
        boosted = next(p for p in periods if p.start <= start < p.end)
        weighted, covered = engine._interval_cost(
            base_slots, [s.buy for s in base_slots], start, end
        )
        scheduled = [(a, b) for a, b in ((boosted.start, start), (end, boosted.end)) if a < b]
        if scheduled:
            costs = [engine.effective_cost(s, draw_kw, solar) for s in planned_slots]
            for a, b in scheduled:
                amount, minutes = engine._interval_cost(planned_slots, costs, a, b)
                weighted += amount
                covered += minutes
        # A partial quote cannot price the entire merged period.
        if covered and abs(covered - boosted.minutes) <= engine._EPS:
            boosted.avg_cost = weighted / covered
        return periods

    @staticmethod
    def _display_solar_prices(
        base_slots: list[engine.Slot],
        quarters: list[engine.Slot],
        residual: list[solar_source.SolarPeriod],
        cfg: LoadConfig,
        now: datetime,
    ) -> list[engine.Slot]:
        """Price the current tariff when a load’s scheduling window excludes it."""
        # At most the current tariff and the ones the next normal refresh
        # may not have reached yet. Keep their true ends for solar averaging.
        until = now + timedelta(minutes=UPDATE_INTERVAL_MINUTES)
        nearby = [s for s in base_slots if now < s.end and s.start <= until]
        if not nearby:
            return []
        end = nearby[-1].end
        params = engine.LoadParams(
            cfg.mode,
            0.0,
            (now, end),
            min_off_minutes=cfg.min_off_minutes,
            min_run_minutes=cfg.min_run_minutes,
            draw_kw=cfg.draw_kw,
            solar_enabled=True,
        )
        return solar_source.slots_for_plan(nearby, quarters, residual, params)

    @staticmethod
    def _consume_excess(
        residual: list[solar_source.SolarPeriod], periods: list[Period], draw_kw: float | None
    ) -> None:
        """Deduct the load's draw only while it is scheduled to run."""
        if draw_kw is not None and draw_kw <= 0:
            return
        remaining: list[solar_source.SolarPeriod] = []
        for available in residual:
            cursor = available.start
            for run in periods:
                if run.start >= available.end:
                    break
                start = max(cursor, run.start)
                end = min(available.end, run.end)
                if start >= end:
                    continue
                if cursor < start:
                    remaining.append(solar_source.SolarPeriod(cursor, start, available.power_kw))
                # With no known draw, an overlapping run claims the whole surplus.
                power = available.power_kw - draw_kw if draw_kw is not None else 0.0
                if power > 0:
                    remaining.append(solar_source.SolarPeriod(start, end, power))
                cursor = end
            if cursor < available.end:
                remaining.append(
                    solar_source.SolarPeriod(cursor, available.end, available.power_kw)
                )
        residual[:] = remaining

    @staticmethod
    def _run_start(
        cfg: LoadConfig, plan: LoadPlan, previous: LoadPlan | None, now: datetime
    ) -> datetime | None:
        """When the run in progress began, carried from plan to plan."""
        active = plan.active_period(now)
        if active is None or cfg.is_informational:
            return None
        # A run that is extended at its very end is replanned moments after it.
        lately = now - timedelta(seconds=60)
        for run in previous.shown_periods if previous else ():
            if run.start <= now and run.end >= lately:
                return min(run.start, active.start)
        return active.start

    def _linked_forecast(self, sid, cfg, plan, now):
        """Check consent and the target link before selecting a planning input."""
        if not cfg.reserve_entity:
            return None
        plan.reserve = {"mode": "unified", "status": "unavailable"}
        if not plan.enabled or not cfg.reserve_active:
            plan.reserve["status"] = "disabled"
            return None
        # "problem" is set until the forecast proves usable (see _update_reserve_issue).
        if (
            not cfg.policy.valid()
            or not cfg.draw_kw
            or cfg.draw_kw <= 0
            or not math.isfinite(cfg.draw_kw)
            or not cfg.controlled_entity
            or cfg.coexist
            or cfg.mode is not engine.ScheduleMode.NON_SEQUENTIAL
            or cfg.min_run_minutes
            or cfg.min_off_minutes
            or cfg.earliest
            or cfg.deadline
        ):
            plan.reserve["status"] = "unsupported"
            plan.reserve["problem"] = (
                "the settings of this load do not fit (it needs a relay it controls alone, "
                "its power, valid tank limits, and no fixed times or minimum run or off time)"
            )
            return None
        state = self.hass.states.get(cfg.reserve_entity)
        if not state or not _usable(state.state) or state.attributes.get("restored"):
            plan.reserve["problem"] = "the sensor is unavailable"
            return None
        target = er.async_get(self.hass).async_get_entity_id("number", DOMAIN, f"{sid}_target")
        data = state.attributes.get("reserve_forecast")
        forecast = reserve.parse(data, target, now)
        if forecast is None:
            plan.reserve["problem"] = reserve.problem(data, target, now)
            return None
        if forecast.away and (
            forecast.occupied is None or forecast.occupied > forecast.losses[-1][0]
        ):
            plan.reserve["status"] = "away"
            return None
        return forecast

    async def _async_update_data(self) -> dict[str, LoadPlan]:
        """Recompute every load's plan, allocating solar excess by priority."""
        self._init_runtime()  # pick up newly-added subentries

        # One instant for clipping the reserve plan and recognising its active
        # quarter. A second clock read can put the period a few µs in the future.
        now = dt_util.now()
        now_utc = dt_util.as_utc(now)
        try:
            base_slots = self._price_slots()
        except price_source.PriceFormatError as err:
            if not self._awaiting_first_prices(now_utc):
                self._note_source_error("buy", err)
            base_slots = []
        else:
            self._clear_source_error("buy")

        awaiting = not base_slots and self._awaiting_first_prices(now_utc)
        if not awaiting:  # a feed still loading after a restart is no issue yet
            self._update_price_issue(has_slots=bool(base_slots))
        base_slots = self._ride_out_price_dropout(base_slots, now_utc)
        # Quarter the original tariff grid before clipping at now. Clipping
        # first would move the start of every quarter after a partially elapsed hour.
        quarters = (
            engine._window_slots(
                engine._quarter_slots(base_slots),
                (dt_util.as_utc(now), max(s.end for s in base_slots)),
            )
            if base_slots and self._solar_entities
            else []
        )
        residual = self._excess_by_slot(quarters)
        self._update_price_gap_issue(base_slots, now_utc)
        self._refresh_competing_issues()
        if any(
            (r := rt.scheduled) and r.minutes and not r.outcome and now_utc >= r.deadline
            for rt in self.runtime.values()
        ):
            self._delivered_at = None
        await self._maybe_refresh_delivered(now_utc)
        inputs = {}

        # Solar loads first, highest priority first: they claim excess before
        # lower-priority / non-solar loads, which then see only the residual.
        def order_key(item):
            cfg = LoadConfig.from_subentry(item[1].data)
            return (0 if self._solar_enabled(cfg) else 1, -cfg.priority)

        plans: dict[str, LoadPlan] = {}
        for subentry_id, subentry in sorted(self.config_entry.subentries.items(), key=order_key):
            if subentry_id not in self.config_entry.subentries:
                continue  # removed while a previous multi-cycle solve was running
            cfg = LoadConfig.from_subentry(subentry.data)
            rt = self.runtime_for(subentry_id)
            solar = self._solar_enabled(cfg)
            # Measure delivered-today once and reuse it for both the plan math
            # and the rationale (it's what shrinks the target / min-service floor).
            delivered = self._delivered_minutes(cfg, subentry_id)
            multi_run = cfg.mode is not engine.ScheduleMode.NON_SEQUENTIAL and cfg.runs_per_day > 1
            source, provisional = self._delivery_status.get(subentry_id, ("none", False))
            plan = LoadPlan(
                delivery_source=source,
                delivery_provisional=provisional,
                target_minutes=rt.target_minutes,
                enabled=rt.enabled,
                delivered_minutes=delivered,
                # Multi-run sequential loads plan against the day's total
                # (runs × target), so report what's left of that, not of one run.
                remaining_minutes=max(
                    0.0,
                    rt.target_minutes * (cfg.runs_per_day if multi_run else 1) - delivered,
                ),
                min_service_remaining=max(0.0, cfg.min_service_minutes - delivered),
                solar_enabled=solar,
            )
            periods: list[Period] = []
            slots = base_slots
            params = None
            forecast = self._linked_forecast(subentry_id, cfg, plan, now_utc)
            self._update_reserve_issue(subentry_id, cfg, plan, now_utc)
            rat: PlanRationale | None = None
            previous = (self.data or {}).get(subentry_id)
            # The tank planner has a boost in its plan. Holding on to that would go
            # on heating after the boost was cancelled, even during this very pass.
            boosting = rt.boost_until is not None and now_utc < rt.boost_until
            current = previous.ordinary if previous and not boosting else []
            request = rt.scheduled
            committed = None
            if (
                previous
                and previous.scheduled_boost
                and request
                and not request.outcome
                and not previous.boost_until
            ):
                committed = engine.active_quarter_end(base_slots, previous.periods, now_utc)
            if request and not request.outcome:
                if (
                    request.minutes
                    and not cfg.delivered_entity
                    and source in ("unavailable", "last_known", "none")
                ):
                    request = self._scheduled_live_delivery(request, cfg, now_utc)
                if cfg.delivered_entity and source == "sensor" and request.minutes:
                    request = request.record_counter(now.date().isoformat(), delivered)
                if request.deadline <= now_utc:
                    pct = (
                        forecast.charge
                        if forecast and now_utc - request.deadline < timedelta(minutes=5)
                        else None
                    )
                    met = (
                        (pct is not None and pct >= request.charge_pct)
                        if request.charge_pct
                        else (request.owed < engine.TAIL_DEADBAND_MINUTES)
                    )
                    request = replace(
                        request, outcome="complete" if met else "expired", final_pct=pct
                    )
                elif (
                    request.minutes
                    and not committed
                    and request.owed < engine.TAIL_DEADBAND_MINUTES
                ):
                    request = replace(request, outcome="complete")
                if request != rt.scheduled:
                    rt.scheduled = request
                    self.save_runtime()
            if not rt.enabled:
                rat = rationale.state_only(cfg.mode, rationale.SKIP_DISABLED, solar_enabled=solar)
            elif base_slots:
                # How long the current on-run has lasted, so a replan mid-run
                # continues it instead of cutting it short of min_run (the engine
                # pins it). Informational loads are never driven: an always-on
                # plug would otherwise pin their display block to "now".
                # And how long ago it last stopped, so the stateless replan keeps
                # min_off / min_separation from that stop.
                finish_until = committed or (previous.quarter_end if previous else None)
                if (
                    forecast
                    and previous
                    and previous.reserve
                    and previous.reserve.get("projection")
                    and not previous.boost_until
                    and (finish_until is None or finish_until <= now_utc)
                ):
                    # A future period can start on the actuator timer between
                    # two plans. Only a confirmed run can consume this pin.
                    finish_until = engine.active_quarter_end(base_slots, previous.periods, now_utc)
                on_since = off_since = None
                if cfg.controlled_entity and not cfg.is_informational:
                    st = self.hass.states.get(cfg.controlled_entity)
                    run_on_since = getattr(self.actuator, "_run_on_since", None)
                    if run_on_since is not None:
                        on_since = run_on_since(subentry_id, cfg.controlled_entity)
                    elif st is not None and st.state == "on":
                        on_since = st.last_changed
                    if (
                        finish_until
                        and now_utc < finish_until
                        and (st is None or st.state not in ("on", "off"))
                    ):
                        # A feedback outage can trigger a refresh seconds before
                        # the relay reconnects. Keep just the purchased quarter.
                        on_since = getattr(self.actuator, "_on_since", {}).get(subentry_id)
                        plan.awaiting_relay = on_since is not None
                    # Only a stop the actuator actually *observed* counts: HA
                    # re-stamps `last_changed` on restart, so a load that had been
                    # off for hours would look freshly stopped and its first run
                    # would be held back by min_off/separation for no reason.
                    if st is not None and st.state == "off" and self.actuator is not None:
                        off_since = getattr(self.actuator, "_off_since", {}).get(subentry_id)
                params = build_load_params(
                    cfg,
                    now,
                    rt.target_minutes,
                    delivered_minutes=delivered,
                    solar_enabled=solar,
                    draw_kw=cfg.draw_kw,
                    finish_quarter_until=finish_until,
                    running_minutes=(
                        max(0.0, (now_utc - on_since).total_seconds() / 60.0) if on_since else 0.0
                    ),
                    stopped_minutes=(
                        max(0.0, (now_utc - off_since).total_seconds() / 60.0)
                        if off_since
                        else None
                    ),
                )
                if forecast or committed:
                    # Stored heat and one-shot requests can buy a quarter at a zero target.
                    params.finish_quarter_until = finish_until
                if solar and residual and cfg.mode is not engine.ScheduleMode.NON_SEQUENTIAL:
                    # Split for accurate partial-cycle pricing without turning
                    # the edge of a previous solar claim into a legal start.
                    params.allowed_starts = frozenset(slot.start for slot in base_slots)
                slots = (
                    solar_source.slots_for_plan(base_slots, quarters, residual, params)
                    if solar and residual
                    else base_slots
                )
                if multi_run or forecast or params.split_cost > 0:
                    # Keep time-expanded searches off the event loop.
                    if forecast:
                        periods, info = await self.hass.async_add_executor_job(
                            partial(
                                reserve.evaluate,
                                forecast,
                                slots,
                                params,
                                cfg.policy,
                                now_utc,
                                rt.boost_until,
                                previous=current,
                            )
                        )
                        plan.reserve = {**(plan.reserve or {}), **info}
                    else:
                        periods = await self.hass.async_add_executor_job(
                            engine.replan, current, slots, params
                        )
                    if subentry_id not in self.config_entry.subentries:
                        continue
                    if not rt.enabled:
                        periods = []
                        plan.enabled = False
                else:
                    periods = engine.replan(current, slots, params)
                plan.ordinary = [] if boosting else periods
                if (
                    cfg.mode is engine.ScheduleMode.NON_SEQUENTIAL
                    and (
                        forecast
                        or committed
                        or rt.target_minutes > 0
                        or cfg.min_service_minutes > 0
                    )
                    and not cfg.min_run_minutes
                    and not cfg.min_off_minutes
                ):
                    plan.quarter_end = engine.active_quarter_end(base_slots, periods, now)
                rat = rationale.explain(slots, params, periods, now=now)
            elif awaiting:
                plan.error = ERROR_AWAITING_PRICES
            else:
                periods = self._failsafe_periods(cfg, rt, now)
                plan.failsafe = bool(periods)
                if not periods:
                    plan.error = "no_price_data"
                rat = rationale.state_only(
                    cfg.mode, rationale.SKIP_NO_PRICE_DATA, solar_enabled=solar
                )
            if (
                forecast
                and not slots
                and forecast.occupied_at(now_utc)
                and forecast.charge <= cfg.policy.emergency_pct
            ):
                # The fixed outage failsafe stays intact. Only emergency heat
                # can start without a quote, including during startup grace.
                params = build_load_params(
                    cfg, now, rt.target_minutes, delivered_minutes=delivered, draw_kw=cfg.draw_kw
                )
                emergency, info = reserve.evaluate(forecast, [], params, cfg.policy, now_utc)
                plan.reserve = {**(plan.reserve or {}), **info}
                periods = engine.merge_periods([*periods, *emergency])
                plan.error = None
            # A manual boost overrides both the price plan and the enable switch.
            if rt.boost_until and now_utc < rt.boost_until:
                periods = self._boost_periods(
                    periods, now_utc, rt.boost_until, base_slots, slots, cfg.draw_kw, solar
                )
                plan.error = None
                plan.boost_until = rt.boost_until
                if rat is not None:
                    rat.boost = True
            # Snapshot before applying the one-shot goal so previews, replacements
            # and replans never take the previous extras as a new baseline.
            plan.charge_supported = bool(forecast)
            ctx = scheduled.Inputs(
                cfg,
                now_utc,
                slots,
                params,
                periods,
                forecast,
                plan.boost_until,
                plan.enabled,
                committed,
            )
            inputs[subentry_id] = ctx
            if request:
                if request.outcome:
                    revised, summary, info = scheduled.solve(ctx, request)
                else:
                    revised, summary, info = await self.hass.async_add_executor_job(
                        scheduled.solve, ctx, request
                    )
                if subentry_id not in self.config_entry.subentries:
                    continue
                if rt.scheduled == request and rt.enabled == plan.enabled:
                    plan.scheduled_boost = summary
                    if info:
                        plan.reserve = {**(plan.reserve or {}), **info}
                    if params is not None and revised is not periods:
                        periods = revised
                        if info and plan.boost_until:
                            periods = self._boost_periods(
                                periods,
                                now_utc,
                                plan.boost_until,
                                base_slots,
                                slots,
                                cfg.draw_kw,
                                solar,
                            )
                        plan.quarter_end = engine.active_quarter_end(base_slots, periods, now_utc)
                        rat = rationale.explain(slots, params, periods, now=now)
                        rat.boost = bool(plan.boost_until)
            # Claim solar only once the boost is folded in: a boosted run through
            # a solar slot uses that excess too, and deducting before the merge
            # let a lower-priority load plan on the same forecast surplus.
            if solar and residual:
                # Read the same surplus left by higher-priority loads as the
                # planner did, before this load consumes its own reservation.
                plan.solar_prices = (
                    slots
                    if slots is not base_slots and any(s.start <= now_utc < s.end for s in slots)
                    else self._display_solar_prices(base_slots, quarters, residual, cfg, now_utc)
                )
                if periods:
                    self._consume_excess(residual, periods, cfg.draw_kw)
            plan.periods = periods
            plan.run_start = self._run_start(cfg, plan, previous, now_utc)
            measured_at = None
            if (
                rt.enabled
                and not cfg.is_informational
                and source not in ("unavailable", "last_known", "none")
            ):
                measured_at = now_utc if cfg.delivered_entity else self._delivered_at
            plan.daily_progress = rationale.daily_progress(
                periods,
                # A suggestion for "now" began with this quarter and counts in full.
                min(now, periods[0].start.astimezone(now.tzinfo))
                if cfg.is_informational and periods
                else now,
                measured_at,
                plan.remaining_minutes,
                plan.min_service_remaining,
            )
            plan.scheduled_minutes = sum(p.minutes for p in periods)
            total = 0.0
            for period in periods:
                amount = period.estimated_cost(cfg.draw_kw)
                if amount is None:
                    plan.est_cost = None
                    break
                total += amount
            else:
                plan.est_cost = total
            plan.rationale = rat
            self._update_unowned_run_issue(subentry_id, cfg, plan, now_utc)
            plans[subentry_id] = plan
        self.schedule_inputs = inputs
        return plans


type LoadSchedulerConfigEntry = ConfigEntry[LoadSchedulerCoordinator]
