"""Coordinator robustness: dead optional sources, seams, midnight, failsafe."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.load_scheduler.const import (
    DOMAIN,
    ERROR_AWAITING_PRICES,
    ISSUE_PRICE_UNAVAILABLE,
    PRICE_DROPOUT_GRACE_S,
    SUBENTRY_TYPE_LOAD,
)
from custom_components.load_scheduler.models import LoadConfig


def _slots(start, count: int, price: float, minutes: int = 60) -> list[dict]:
    step = timedelta(minutes=minutes)
    return [
        {
            "start": (start + i * step).isoformat(),
            "end": (start + (i + 1) * step).isoformat(),
            "buy": price,
        }
        for i in range(count)
    ]


async def _setup(hass: HomeAssistant, hub: dict, load: dict) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices", **hub},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD, title="Load", unique_id=None, data=load
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


LOAD = {"name": "Heater", "mode": "non_sequential", "target_minutes": 60}


_GROUP = {"entity_id": ["sensor.first", "sensor.second"]}
_HEAT = {
    **LOAD,
    "target_minutes": 0,
    "temp_entity": "sensor.indoor",
    "temp_min": 18,
    "controlled_entity": "switch.heater",
}


async def test_partial_cold_average_during_boot_never_pulses_or_latches(hass, freezer):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("switch.heater", "off")
    entry = await _setup(hass, {}, _HEAT)
    sid = next(iter(entry.subentries))
    assert entry.runtime_data.data[sid].error == ERROR_AWAITING_PRICES
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    await hass.async_block_till_done()
    assert not on
    # Second room reports while the first measurement is still below the
    # usual hysteresis release point. No phantom latch or delayed command.
    hass.states.async_set("sensor.second", "18.3")
    hass.states.async_set("sensor.indoor", "18.1", _GROUP)
    await hass.async_block_till_done()
    assert not entry.runtime_data.actuator.diagnostics(sid)["floor_active"]
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not on and not off


async def test_complete_cold_average_heats_immediately_without_prices(hass):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    await _setup(hass, {}, _HEAT)
    assert not on
    hass.states.async_set("sensor.second", "17.5")
    hass.states.async_set("sensor.indoor", "17.7", _GROUP)
    await hass.async_block_till_done()
    assert len(on) == 1


async def test_partial_cold_average_rechecks_even_if_prices_and_a_room_never_load(hass, freezer):
    freezer.move_to("2026-01-02 10:01:00")
    on = async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.second", "unavailable")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    await _setup(hass, {}, _HEAT)
    freezer.tick(timedelta(seconds=8))
    hass.states.async_set("sensor.indoor", "17.8", _GROUP)
    await hass.async_block_till_done()
    assert not on
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(on) == 1


async def test_partial_cold_average_keeps_an_existing_run(hass):
    off = async_mock_service(hass, "homeassistant", "turn_off")
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.3)})
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    await _setup(hass, {}, _HEAT)
    assert not off


async def test_partial_average_does_not_block_scheduled_heat(hass):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    now = dt_util.now().replace(second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.05)})
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    entry = await _setup(hass, {}, {**_HEAT, "target_minutes": 60})
    sid = next(iter(entry.subentries))
    assert len(on) == 1
    assert not entry.runtime_data.actuator.diagnostics(sid)["floor_active"]


async def test_unloading_during_confirmation_cancels_the_recheck(hass, freezer):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    entry = await _setup(hass, {}, _HEAT)
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not on


async def test_partial_cold_average_outside_startup_is_immediate(hass, freezer):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("switch.heater", "off")
    await _setup(hass, {}, _HEAT)
    freezer.tick(timedelta(minutes=3))
    hass.states.async_set("sensor.first", "17.9")
    hass.states.async_set("sensor.indoor", "17.9", _GROUP)
    await hass.async_block_till_done()
    assert len(on) == 1


async def test_dead_sell_entity_keeps_the_buy_forecast(hass: HomeAssistant) -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    # Unavailable with no forecast attributes at all: unparseable.
    hass.states.async_set("sensor.sell", "unavailable", {})
    entry = await _setup(hass, {"sell_price_entity": "sensor.sell"}, LOAD)

    plan = next(iter(entry.runtime_data.data.values()))
    assert plan.error is None
    assert plan.periods, "a dead sell feed must not discard the buy forecast"


async def test_forecast_extension_does_not_overlap_an_hourly_real_tail(
    hass: HomeAssistant,
) -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 4, 0.2)})
    # Quarter-hourly forecast starting inside the last real hour.
    fc_start = now + timedelta(hours=3)
    hass.states.async_set(
        "sensor.forecast", "ok", {"data_today": _slots(fc_start, 12, 0.05, minutes=15)}
    )
    entry = await _setup(hass, {"forecast_price_entity": "sensor.forecast"}, LOAD)

    slots = entry.runtime_data._price_slots()
    for a, b in zip(slots, slots[1:], strict=False):
        assert b.start >= a.end, f"overlap: {a.start}-{a.end} vs {b.start}-{b.end}"
    assert slots[-1].end == fc_start + timedelta(minutes=15 * 12)


async def test_failsafe_keeps_todays_run_once_it_has_started(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {}, {**LOAD, "failsafe_start": "23:00:00"})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    cfg = coord.load_config(sid)
    rt = coord.runtime_for(sid)

    local_today = dt_util.now().date()
    start = datetime.combine(local_today, time(23, 0), dt_util.get_default_time_zone())
    mid_run = start + timedelta(seconds=30)
    periods = coord._failsafe_periods(cfg, rt, mid_run)
    assert periods[0].start == dt_util.as_utc(start)
    assert periods[0].start <= dt_util.as_utc(mid_run) < periods[0].end

    after = start + timedelta(minutes=61)
    assert coord._failsafe_periods(cfg, rt, after)[0].start == dt_util.as_utc(
        start + timedelta(days=1)
    )


async def test_delivered_measurement_does_not_survive_midnight(hass: HomeAssistant) -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    hass.states.async_set("switch.heater", "off")
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, {}, {**LOAD, "controlled_entity": "switch.heater"})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))

    now_utc = dt_util.utcnow()
    coord._delivered_today = {sid: 120.0}
    coord._delivered_day = dt_util.as_local(now_utc).date() - timedelta(days=1)
    coord._delivered_at = now_utc  # fresh enough that the throttle would skip
    await coord._maybe_refresh_delivered(now_utc)
    assert coord._delivered_today.get(sid, 0.0) == 0.0


async def test_explicit_delivered_sensor_dropout_holds_last_value(hass: HomeAssistant) -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    hass.states.async_set("sensor.runtime", "30", {"unit_of_measurement": "min"})
    entry = await _setup(hass, {}, {**LOAD, "delivered_entity": "sensor.runtime"})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    cfg: LoadConfig = coord.load_config(sid)

    assert coord._delivered_minutes(cfg, sid) == 30.0
    hass.states.async_set("sensor.runtime", "unavailable", {})
    assert coord._delivered_minutes(cfg, sid) == 30.0


async def test_load_config_is_cached_per_subentry(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {}, LOAD)
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    assert coord.load_config(sid) is coord.load_config(sid)


async def test_unavailable_prices_cannot_start_load_from_retained_attributes(hass):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    now = dt_util.utcnow().replace(second=0, microsecond=0)
    attrs = {"data_today": _slots(now, 24, 0.05)}
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.prices", "unavailable", attrs)
    entry = await _setup(hass, {}, {**LOAD, "controlled_entity": "switch.heater"})
    coord = entry.runtime_data
    assert not on and coord.current_buy_price(now) is None
    assert coord._last_good_at is None
    assert next(iter(coord.data.values())).error == ERROR_AWAITING_PRICES
    hass.states.async_set("sensor.prices", "ok", attrs)
    await coord.async_refresh()
    last = coord._last_good_at
    assert coord.current_buy_price(now) == 0.05
    hass.states.async_set("sensor.prices", "unavailable", attrs)
    await coord.async_refresh()
    assert coord.current_buy_price(now) is None
    assert coord._last_good_at == last and next(iter(coord.data.values())).periods
    coord._last_good_at -= timedelta(seconds=PRICE_DROPOUT_GRACE_S + 1)
    await coord.async_refresh()
    assert not next(iter(coord.data.values())).periods


async def test_sequential_cap_and_separation_with_multiple_cycles(hass, freezer):
    freezer.move_to("2026-06-05 12:00:00+00:00")
    now = dt_util.utcnow()
    prices = [
        _slots(now + timedelta(minutes=15 * i), 1, cost, minutes=15)[0]
        for i, cost in enumerate([0.40, 0, 0, 0.20, 0.20])
    ]
    hass.states.async_set("sensor.prices", "ok", {"data_today": prices})
    entry = await _setup(
        hass,
        {},
        {
            **LOAD,
            "mode": "sequential",
            "target_minutes": 30,
            "min_separation_minutes": 15,
            "price_cap": 0.30,
            "runs_per_day": 2,
        },
    )
    periods = next(iter(entry.runtime_data.data.values())).periods
    assert [(p.start, p.minutes) for p in periods] == [(now, 30), (now + timedelta(minutes=45), 30)]


async def test_stale_extension_does_not_replace_published_prices(hass):
    now = dt_util.utcnow()
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 2, 0.3)})
    hass.states.async_set(
        "sensor.forecast", "ok", {"stale": True, "data_today": _slots(now, 4, 0.01)}
    )
    entry = await _setup(hass, {"forecast_price_entity": "sensor.forecast"}, LOAD)
    assert [s.buy for s in entry.runtime_data._price_slots()] == [0.3, 0.3]


async def test_brief_price_dropout_keeps_the_plan_not_the_failsafe(hass: HomeAssistant) -> None:
    # 2026-11-17 00:08: the price entity was unavailable for ~10 s; the failsafe
    # window (00:00) was open, so the heater ran 8 s. The last good prices must
    # stand in for a short dropout.
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    entry = await _setup(hass, {}, {**LOAD, "failsafe_start": "00:00:00"})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    # Ends only: the first start is "now", which moves between the two plans.
    before = [p.end for p in coord.data[sid].periods]
    assert before

    hass.states.async_set("sensor.prices", "unavailable", {})
    await coord.async_refresh()
    plan = coord.data[sid]
    assert plan.error is None
    assert [p.end for p in plan.periods] == before


async def test_long_price_dropout_falls_back_to_the_failsafe(hass: HomeAssistant) -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    entry = await _setup(hass, {}, {**LOAD, "failsafe_start": "00:00:00", "draw_kw": 2})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))

    hass.states.async_set("sensor.prices", "unavailable", {})
    coord._last_good_at = dt_util.utcnow() - timedelta(seconds=PRICE_DROPOUT_GRACE_S + 1)
    await coord.async_refresh()
    plan = coord.data[sid]
    # The failsafe: one block of the target from its fixed start.
    assert len(plan.periods) == 1
    assert plan.periods[0].minutes == 60
    assert dt_util.as_local(plan.periods[0].start).time() == time(0, 0)
    assert plan.periods[0].avg_cost is None
    assert plan.est_cost is None


@pytest.mark.parametrize(
    ("buy", "minutes", "expected"), [(0, 15, 0), (-0.08, 15, -0.04), (0, 30, None)]
)
async def test_boost_cost_requires_full_coverage_and_keeps_real_zero_and_negative_prices(
    hass, freezer, buy, minutes, expected
):
    now = datetime(2026, 6, 17, 9, tzinfo=UTC)
    freezer.move_to(now)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 1, buy, minutes=15)})
    entry = await _setup(hass, {}, {**LOAD, "target_minutes": 0, "draw_kw": 2})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    await coord.async_boost(sid, minutes)

    sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")
    attrs = hass.states.get(sensor).attributes
    (period,) = attrs["periods"]
    assert attrs["scheduled_minutes"] == minutes
    assert period["avg_cost"] == (buy if expected is not None else None)
    assert period["est_cost"] == attrs["est_cost"] == expected


async def test_safety_net_tick_is_pinned_to_the_clock(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {}, LOAD)
    coord = entry.runtime_data
    assert coord.update_interval is None


async def test_restart_without_prices_waits_instead_of_running_the_failsafe(
    hass: HomeAssistant,
) -> None:
    # A restart inside the failsafe window used to switch the load on for the
    # seconds until the price entity loaded. Until prices are first read (or the
    # grace runs out) the load is left as it is, and no repair is raised.
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("switch.heater", "off")
    start = dt_util.now().replace(second=0, microsecond=0).time()
    entry = await _setup(
        hass,
        {},
        {**LOAD, "controlled_entity": "switch.heater", "failsafe_start": start.isoformat()},
    )
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    assert coord.data[sid].error == ERROR_AWAITING_PRICES
    assert coord.data[sid].periods == []
    assert not on and not off
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PRICE_UNAVAILABLE) is None

    # Prices arrive: an ordinary plan, and the wait is over for good.
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", {"data_today": _slots(now, 24, 0.1)})
    await hass.async_block_till_done()
    assert coord.data[sid].error is None
    assert not coord._awaiting_first_prices(dt_util.utcnow())


async def test_startup_wait_ends_with_the_grace(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {}, {**LOAD, "failsafe_start": "00:00:00"})
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    assert coord.data[sid].error == ERROR_AWAITING_PRICES
    coord._started_at -= timedelta(seconds=PRICE_DROPOUT_GRACE_S + 1)
    await coord.async_refresh()
    assert coord.data[sid].error is None  # the failsafe plan
    assert len(coord.data[sid].periods) == 1
