"""Config flow for Load Scheduler.

The hub flow selects the shared price (and optional solar) sources and supports
reconfigure. Each load is added/edited as a ``ConfigSubentry`` via the per-load
wizard (``async_get_supported_subentry_types``), which shares one ``init`` step
between add and reconfigure.
"""

from __future__ import annotations

from math import isfinite
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from . import price_source, reserve
from .const import (
    CONF_ALLOW_MID_SLOT_START,
    CONF_ALLOW_SOLAR,
    CONF_BASELINE_ENTITY,
    CONF_BUY_PRICE_ENTITY,
    CONF_COEXIST,
    CONF_CONSUMPTION_BASELINE_W,
    CONF_CONTROLLED_ENTITY,
    CONF_DEADLINE,
    CONF_DECISION_HISTORY,
    CONF_DELIVERED_ENTITY,
    CONF_DRAW_KW,
    CONF_EARLIEST,
    CONF_FAILSAFE_START,
    CONF_FEEDBACK_ENTITY,
    CONF_FEEDBACK_IDLE_W,
    CONF_FORECAST_PRICE_ENTITY,
    CONF_FORECAST_PRICE_MARGIN,
    CONF_FORECAST_RISK_PCT,
    CONF_HORIZON_HOURS,
    CONF_KEEP_ON_PRICE,
    CONF_LIVE_SELL_ENTITY,
    CONF_MIN_OFF,
    CONF_MIN_RUN,
    CONF_MIN_SEPARATION,
    CONF_MIN_SERVICE,
    CONF_MODE,
    CONF_NAME,
    CONF_NET_ENERGY_ENTITY,
    CONF_NET_EXPORT_THRESHOLD,
    CONF_PREDICTED_NET_ENERGY_ENTITY,
    CONF_PRICE_CAP,
    CONF_PRIORITY,
    CONF_RESERVE_ACTIVE,
    CONF_RESERVE_ENTITY,
    CONF_RUNS_PER_DAY,
    CONF_SELL_PRICE_ENTITY,
    CONF_SELL_THRESHOLD,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_SOLAR_HISTORY_DAYS,
    CONF_SOLAR_PRODUCTION,
    CONF_SOLAR_REFERENCE,
    CONF_TARGET_MINUTES,
    CONF_TARGET_REVISION,
    CONF_TARGET_TYPE,
    CONF_TEMP_ENTITY,
    CONF_TEMP_MIN,
    DEFAULT_BASELINE_W,
    DEFAULT_COEXIST,
    DEFAULT_FEEDBACK_IDLE_W,
    DEFAULT_FORECAST_PRICE_MARGIN,
    DEFAULT_NAME,
    DEFAULT_NET_EXPORT_THRESHOLD,
    DEFAULT_PRIORITY,
    DEFAULT_RUNS_PER_DAY,
    DEFAULT_SELL_THRESHOLD,
    DEFAULT_SOLAR_HISTORY_DAYS,
    DEFAULT_TARGET_MINUTES,
    DEFAULT_TARGET_TYPE,
    DEFAULT_TEMP_MIN,
    DOMAIN,
    MODE_INFORMATIONAL,
    MODE_NON_SEQUENTIAL,
    MODE_SEQUENTIAL,
    SUBENTRY_TYPE_LOAD,
    TARGET_MAX,
    TARGET_MAX_KWH,
    TARGET_MIN,
    TARGET_STEP,
    TARGET_TYPE_KWH,
    TARGET_TYPE_RUNTIME,
)
from .persistence import RuntimeStore
from .relay_binding import actuating_relay, async_relay_is_assigned

_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))


def _minutes_selector(maximum: int = TARGET_MAX) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=TARGET_MIN,
            max=maximum,
            step=TARGET_STEP,
            unit_of_measurement="min",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _validate_price(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return an error key if the price entity exists but isn't parseable.

    A not-yet-available entity is allowed (the coordinator + a repair issue
    handle that), so setup isn't blocked when the price integration loads later.
    """
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        price_source.detect_format(dict(state.attributes))
    except price_source.PriceFormatError:
        return "invalid_price_entity"
    return None


def _hub_schema(defaults: dict) -> vol.Schema:
    def suggest(key):
        return {"suggested_value": defaults.get(key)}

    return vol.Schema(
        {
            vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, DEFAULT_NAME)): str,
            vol.Optional(
                CONF_DECISION_HISTORY, default=defaults.get(CONF_DECISION_HISTORY, False)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_BUY_PRICE_ENTITY, description=suggest(CONF_BUY_PRICE_ENTITY)
            ): _SENSOR,
            vol.Optional(
                CONF_SELL_PRICE_ENTITY, description=suggest(CONF_SELL_PRICE_ENTITY)
            ): _SENSOR,
            vol.Optional(
                CONF_SOLAR_FORECAST_ENTITY,
                description=suggest(CONF_SOLAR_FORECAST_ENTITY),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", multiple=True)
            ),
            vol.Optional(
                CONF_CONSUMPTION_BASELINE_W,
                default=defaults.get(CONF_CONSUMPTION_BASELINE_W, DEFAULT_BASELINE_W),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=5000,
                    step=50,
                    unit_of_measurement="W",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_SOLAR_REFERENCE, description=suggest(CONF_SOLAR_REFERENCE)): _SENSOR,
            vol.Optional(
                CONF_SOLAR_PRODUCTION, description=suggest(CONF_SOLAR_PRODUCTION)
            ): _SENSOR,
            vol.Optional(
                CONF_SOLAR_HISTORY_DAYS,
                default=defaults.get(CONF_SOLAR_HISTORY_DAYS, DEFAULT_SOLAR_HISTORY_DAYS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=2,
                    max=14,
                    step=1,
                    unit_of_measurement="d",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_FORECAST_RISK_PCT, description=suggest(CONF_FORECAST_RISK_PCT)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_BASELINE_ENTITY, description=suggest(CONF_BASELINE_ENTITY)): _SENSOR,
            vol.Optional(
                CONF_FORECAST_PRICE_ENTITY,
                description=suggest(CONF_FORECAST_PRICE_ENTITY),
            ): _SENSOR,
            vol.Optional(
                CONF_FORECAST_PRICE_MARGIN,
                default=defaults.get(CONF_FORECAST_PRICE_MARGIN, DEFAULT_FORECAST_PRICE_MARGIN),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=1, step=0.001, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_NET_ENERGY_ENTITY, description=suggest(CONF_NET_ENERGY_ENTITY)
            ): _SENSOR,
            vol.Optional(
                CONF_PREDICTED_NET_ENERGY_ENTITY,
                description=suggest(CONF_PREDICTED_NET_ENERGY_ENTITY),
            ): _SENSOR,
            vol.Optional(
                CONF_NET_EXPORT_THRESHOLD,
                default=defaults.get(CONF_NET_EXPORT_THRESHOLD, DEFAULT_NET_EXPORT_THRESHOLD),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=5, step=0.05, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_LIVE_SELL_ENTITY, description=suggest(CONF_LIVE_SELL_ENTITY)
            ): _SENSOR,
            vol.Optional(
                CONF_SELL_THRESHOLD,
                default=defaults.get(CONF_SELL_THRESHOLD, DEFAULT_SELL_THRESHOLD),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=5, step=0.001, mode=selector.NumberSelectorMode.BOX
                )
            ),
        }
    )


def _load_schema(defaults: dict) -> vol.Schema:
    def suggest(key):
        return {"suggested_value": defaults.get(key)}

    return vol.Schema(
        {
            vol.Required(CONF_NAME, description=suggest(CONF_NAME)): str,
            vol.Required(
                CONF_MODE, default=defaults.get(CONF_MODE, MODE_NON_SEQUENTIAL)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        MODE_NON_SEQUENTIAL,
                        MODE_SEQUENTIAL,
                        MODE_INFORMATIONAL,
                    ],
                    translation_key="mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_TARGET_TYPE,
                default=defaults.get(CONF_TARGET_TYPE, DEFAULT_TARGET_TYPE),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[TARGET_TYPE_RUNTIME, TARGET_TYPE_KWH],
                    translation_key="target_type",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_TARGET_MINUTES,
                default=defaults.get(CONF_TARGET_MINUTES, DEFAULT_TARGET_MINUTES),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=TARGET_MIN, max=TARGET_MAX, step="any", mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_EARLIEST, description=suggest(CONF_EARLIEST)
            ): selector.TimeSelector(),
            vol.Optional(
                CONF_DEADLINE, description=suggest(CONF_DEADLINE)
            ): selector.TimeSelector(),
            vol.Optional(
                CONF_HORIZON_HOURS, description=suggest(CONF_HORIZON_HOURS)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=72,
                    step=1,
                    unit_of_measurement="h",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_RUNS_PER_DAY,
                default=defaults.get(CONF_RUNS_PER_DAY, DEFAULT_RUNS_PER_DAY),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=10, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_ALLOW_MID_SLOT_START, default=defaults.get(CONF_ALLOW_MID_SLOT_START, False)
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_MIN_SEPARATION, description=suggest(CONF_MIN_SEPARATION)
            ): _minutes_selector(maximum=720),
            vol.Optional(CONF_MIN_RUN, description=suggest(CONF_MIN_RUN)): _minutes_selector(
                maximum=720
            ),
            vol.Optional(CONF_MIN_OFF, description=suggest(CONF_MIN_OFF)): _minutes_selector(
                maximum=720
            ),
            vol.Optional(
                CONF_MIN_SERVICE, description=suggest(CONF_MIN_SERVICE)
            ): _minutes_selector(),
            vol.Optional(
                CONF_PRICE_CAP, description=suggest(CONF_PRICE_CAP)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=5, step=0.001, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_KEEP_ON_PRICE, description=suggest(CONF_KEEP_ON_PRICE)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=-5,
                    max=5,
                    step=0.001,
                    unit_of_measurement="€/kWh",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_CONTROLLED_ENTITY, description=suggest(CONF_CONTROLLED_ENTITY)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["switch", "input_boolean"])
            ),
            vol.Optional("split_cost", description=suggest("split_cost")): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=5,
                    step=0.001,
                    unit_of_measurement="€",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_RESERVE_ENTITY, description=suggest(CONF_RESERVE_ENTITY)): _SENSOR,
            vol.Optional(
                CONF_RESERVE_ACTIVE, default=defaults.get(CONF_RESERVE_ACTIVE, False)
            ): selector.BooleanSelector(),
            **{
                vol.Optional(
                    key, default=defaults.get(key, getattr(reserve.Policy, key))
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=minimum,
                        max=maximum,
                        step=step,
                        unit_of_measurement=unit,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                )
                for key, minimum, maximum, step, unit in (
                    ("emergency_pct", 1, 99, 1, "%"),
                    ("comfort_pct", 2, 100, 1, "%"),
                    ("full_pct", 2, 100, 1, "%"),
                    ("calibration_days", 1, 30, 1, "d"),
                    ("tank_steps_per_quarter", 2, 16, 1, "steps"),
                )
            },
            vol.Optional(
                CONF_FAILSAFE_START, description=suggest(CONF_FAILSAFE_START)
            ): selector.TimeSelector(),
            vol.Optional(
                CONF_DELIVERED_ENTITY, description=suggest(CONF_DELIVERED_ENTITY)
            ): _SENSOR,
            vol.Optional(
                CONF_ALLOW_SOLAR, default=defaults.get(CONF_ALLOW_SOLAR, True)
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_COEXIST, default=defaults.get(CONF_COEXIST, DEFAULT_COEXIST)
            ): selector.BooleanSelector(),
            vol.Optional(CONF_DRAW_KW, description=suggest(CONF_DRAW_KW)): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=50,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_PRIORITY, default=defaults.get(CONF_PRIORITY, DEFAULT_PRIORITY)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=100, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_TEMP_ENTITY, description=suggest(CONF_TEMP_ENTITY)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
            ),
            vol.Optional(
                CONF_TEMP_MIN, default=defaults.get(CONF_TEMP_MIN, DEFAULT_TEMP_MIN)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=30,
                    step=0.5,
                    unit_of_measurement="°C",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_FEEDBACK_ENTITY, description=suggest(CONF_FEEDBACK_ENTITY)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "binary_sensor"])
            ),
            vol.Optional(
                CONF_FEEDBACK_IDLE_W,
                default=defaults.get(CONF_FEEDBACK_IDLE_W, DEFAULT_FEEDBACK_IDLE_W),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=2000,
                    step=10,
                    unit_of_measurement="W",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
    )


def _clean(user_input: dict) -> dict:
    """Drop unset optionals so model defaults apply cleanly."""
    return {k: v for k, v in user_input.items() if v not in (None, "")}


class LoadSchedulerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the hub config flow."""

    VERSION = 1
    MINOR_VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create the hub: pick the price (and optional solar) sources."""
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _validate_price(self.hass, user_input[CONF_BUY_PRICE_ENTITY])
            if error:
                errors["base"] = error
            else:
                await self.async_set_unique_id(user_input[CONF_BUY_PRICE_ENTITY])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME, DEFAULT_NAME), data=user_input
                )
        return self.async_show_form(
            step_id="user", data_schema=_hub_schema(user_input or {}), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the hub's price/solar sources."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            buy = user_input[CONF_BUY_PRICE_ENTITY]
            error = _validate_price(self.hass, buy)
            other = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, buy)
            if error:
                errors["base"] = error
            elif other is not None and other.entry_id != entry.entry_id:
                errors["base"] = "already_configured"
            else:
                # Full replacement, not `data_updates`: a merge keeps the old
                # value of every optional field the user just cleared (the form
                # simply omits it), so e.g. a removed sell sensor stayed wired.
                # Keys the form doesn't show are carried over untouched.
                form_keys = {str(key) for key in _hub_schema({}).schema}
                data = {
                    **{k: v for k, v in entry.data.items() if k not in form_keys or k == CONF_NAME},
                    **_clean(user_input),
                }
                # The hub is keyed by its buy-price sensor (see `async_step_user`),
                # so the unique id follows it — otherwise the old sensor could
                # be added as a second hub and the new one could not.
                return self.async_update_reload_and_abort(entry, unique_id=buy, data=data)
        defaults = {**entry.data, **(user_input or {})}
        return self.async_show_form(
            step_id="reconfigure", data_schema=_hub_schema(defaults), errors=errors
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Loads are added as subentries of the hub."""
        return {SUBENTRY_TYPE_LOAD: LoadSubentryFlowHandler}


class LoadSubentryFlowHandler(ConfigSubentryFlow):
    """Add or reconfigure a load (one shared ``init`` step)."""

    _defaults: dict

    @property
    def _is_new(self) -> bool:
        return self.source == SOURCE_USER

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self._defaults = {}
        return await self.async_step_init(user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        sub = self._get_reconfigure_subentry()
        self._defaults = dict(sub.data)
        minutes = sub.data.get(CONF_TARGET_MINUTES, DEFAULT_TARGET_MINUTES)
        if (coordinator := getattr(entry, "runtime_data", None)) is not None:
            minutes = coordinator.runtime_for(sub.subentry_id).target_minutes
        else:
            saved = (await RuntimeStore(self.hass, entry.entry_id).async_load()).get(
                sub.subentry_id, {}
            )
            if saved.get(CONF_TARGET_REVISION, 0) == sub.data.get(CONF_TARGET_REVISION, 0):
                minutes = saved.get("target_minutes", minutes)
        if sub.data.get(CONF_TARGET_TYPE) == TARGET_TYPE_KWH and sub.data.get(CONF_DRAW_KW):
            minutes = round(minutes / 60 * sub.data[CONF_DRAW_KW], 6)
        self._defaults[CONF_TARGET_MINUTES] = minutes
        return await self.async_step_init(user_input)

    def _store_target(self, data: dict) -> None:
        """Convert once on submit. A name-only edit must not reset a live override."""
        energy = data.get(CONF_TARGET_TYPE) == TARGET_TYPE_KWH
        if not self._is_new:
            previous = self._get_reconfigure_subentry().data
            revision = previous.get(CONF_TARGET_REVISION, 0)
            same = (
                data[CONF_TARGET_MINUTES] == self._defaults[CONF_TARGET_MINUTES]
                and data.get(CONF_TARGET_TYPE, DEFAULT_TARGET_TYPE)
                == previous.get(CONF_TARGET_TYPE, DEFAULT_TARGET_TYPE)
                and (not energy or data.get(CONF_DRAW_KW) == previous.get(CONF_DRAW_KW))
            )
            if same:
                data[CONF_TARGET_MINUTES] = previous.get(
                    CONF_TARGET_MINUTES, DEFAULT_TARGET_MINUTES
                )
                if revision:
                    data[CONF_TARGET_REVISION] = revision
                return
            data[CONF_TARGET_REVISION] = revision + 1
        if energy:
            data[CONF_TARGET_MINUTES] = data[CONF_TARGET_MINUTES] / data[CONF_DRAW_KW] * 60

    def _validate(self, data: dict) -> dict[str, str]:
        """Field errors for a load's settings (empty when valid)."""
        errors: dict[str, str] = {}
        if data.get("split_cost") and (
            not 0 < data["split_cost"] <= 5
            or not data.get(CONF_DRAW_KW)
            or not isfinite(data[CONF_DRAW_KW])
            or data[CONF_DRAW_KW] <= 0
            or data.get(CONF_MODE, MODE_NON_SEQUENTIAL) != MODE_NON_SEQUENTIAL
            or data.get(CONF_MIN_RUN)
            or data.get(CONF_MIN_OFF)
        ):
            errors["split_cost"] = "invalid_split_cost"
        if not reserve.Policy.from_config(data).valid():
            errors["comfort_pct"] = "invalid_policy"
        if data.get(CONF_RESERVE_ACTIVE) or data.get(CONF_RESERVE_ENTITY):
            if (
                not data.get(CONF_RESERVE_ENTITY)
                or data.get(CONF_MODE, MODE_NON_SEQUENTIAL) != MODE_NON_SEQUENTIAL
                or not data.get(CONF_CONTROLLED_ENTITY)
                or (data.get(CONF_DRAW_KW) or 0) < 0.001
                or not isfinite(data[CONF_DRAW_KW])
                or any(
                    data.get(k)
                    for k in (
                        CONF_MIN_RUN,
                        CONF_MIN_OFF,
                        CONF_EARLIEST,
                        CONF_DEADLINE,
                        CONF_COEXIST,
                    )
                )
            ):
                errors[CONF_RESERVE_ENTITY] = "invalid_reserve"
        keep_on_price = data.get(CONF_KEEP_ON_PRICE)
        if keep_on_price is not None and not isfinite(keep_on_price):
            errors[CONF_KEEP_ON_PRICE] = "invalid_keep_on_price"
        if controlled := actuating_relay(data):
            except_load = None
            if not self._is_new:
                except_load = (
                    self._get_entry().entry_id,
                    self._get_reconfigure_subentry().subentry_id,
                )
            if async_relay_is_assigned(self.hass, controlled, except_load=except_load):
                errors[CONF_CONTROLLED_ENTITY] = "controlled_entity_in_use"
        energy = data.get(CONF_TARGET_TYPE) == TARGET_TYPE_KWH
        target = data[CONF_TARGET_MINUTES]
        if not isfinite(target) or (
            energy and target > TARGET_MAX_KWH and target != self._defaults.get(CONF_TARGET_MINUTES)
        ):
            errors[CONF_TARGET_MINUTES] = "invalid_target"
        if energy and (not data.get(CONF_DRAW_KW) or not isfinite(data[CONF_DRAW_KW])):
            # kWh is converted to run time at the load's draw; without one the
            # target silently degrades to minutes.
            errors[CONF_DRAW_KW] = "draw_required_for_kwh"
        return errors

    async def _async_relay_handover_blocked(self, data: dict) -> bool:
        if self._is_new:
            return False
        subentry = self._get_reconfigure_subentry()
        previous = actuating_relay(subentry.data)
        if previous is None or previous == actuating_relay(data):
            return False

        entry = self._get_entry()
        sid = subentry.subentry_id
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None:
            # Even an unloaded hub can still own a run. Recheck live runtime
            # after loading the snapshot, in case the hub started meanwhile.
            saved = (await RuntimeStore(self.hass, entry.entry_id).async_load()).get(sid, {})
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                return bool(saved.get("driven") or saved.get("control", {}).get("stop"))
        if coordinator.actuator is not None:
            return coordinator.actuator.blocks_relay_handover(sid)
        runtime = coordinator.runtime.get(sid)
        return runtime is not None and runtime.driven

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean(user_input)
            handover_blocked = await self._async_relay_handover_blocked(data)
            errors = self._validate(data)
            if handover_blocked:
                errors["base"] = "controlled_entity_active"
            if not errors:
                self._store_target(data)
                if self._is_new:
                    return self.async_create_entry(title=data[CONF_NAME], data=data)
                return self.async_update_and_abort(
                    self._get_entry(),
                    self._get_reconfigure_subentry(),
                    title=data[CONF_NAME],
                    data=data,
                )
        defaults = {**self._defaults, **(user_input or {})}
        return self.async_show_form(
            step_id="init", data_schema=_load_schema(defaults), errors=errors
        )
