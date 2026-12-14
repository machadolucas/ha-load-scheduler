"""Solar forecast-only effective cost (M4): excess re-prices slots at sell."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD
from custom_components.load_scheduler.coordinator import LoadSchedulerCoordinator
from custom_components.load_scheduler.engine import Period, RunSource, Slot
from custom_components.load_scheduler.solar_source import SolarPeriod, available_kwh_by_slot


def _price_attrs(base) -> dict:
    # Uniform expensive buy (0.20), low sell (0.01) over 6 hours of 15-min slots.
    today = [
        {
            "start": (base + timedelta(minutes=15 * i)).isoformat(),
            "end": (base + timedelta(minutes=15 * (i + 1))).isoformat(),
            "buy": 0.20,
            "sell": 0.01,
        }
        for i in range(24)
    ]
    return {"data_today": today, "data_tomorrow": []}


def _solar_attrs(base, hot_halfhours: set[int]) -> dict:
    # 30-min periods; pv_estimate is average kW.
    return {
        "detailedForecast": [
            {
                "period_start": (base + timedelta(minutes=30 * i)).isoformat(),
                "pv_estimate": 5.0 if i in hot_halfhours else 0.0,
            }
            for i in range(12)
        ]
    }


async def _setup(hass: HomeAssistant, load_data: dict) -> MockConfigEntry:
    base = dt_util.now().replace(second=0, microsecond=0)
    # Solar excess only during half-hour #2 = base+60..+90 min (price slots 4 & 5).
    return await _setup_with_prices(hass, _price_attrs(base), _solar_attrs(base, {2}), load_data)


async def _setup_with_prices(
    hass: HomeAssistant, prices: dict, pv: dict, *loads: dict
) -> MockConfigEntry:
    hass.states.async_set("sensor.prices", "ok", prices)
    hass.states.async_set("sensor.solar", "ok", pv)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "Hub",
            "buy_price_entity": "sensor.prices",
            "solar_forecast_entity": ["sensor.solar"],
            "consumption_baseline_w": 0,
        },
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD, title=load["name"], unique_id=None, data=load
            )
            for load in loads
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _schedule(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    sid = next(iter(entry.subentries))
    sensor_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")
    return hass.states.get(sensor_id).attributes


async def test_solar_excess_makes_slot_cheapest_and_sourced(hass: HomeAssistant) -> None:
    entry = await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 15,
            "allow_solar": True,
            "draw_kw": 1.0,
        },
    )
    attrs = _schedule(hass, entry)
    # The single cheapest slot (by effective cost) is the solar one, priced at
    # the sell price (0.01) vs every grid slot at 0.20.
    assert len(attrs["periods"]) == 1
    assert attrs["periods"][0]["source"] == "solar"


async def test_allow_solar_false_ignores_excess(hass: HomeAssistant) -> None:
    entry = await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 15,
            "allow_solar": False,
            "draw_kw": 1.0,
        },
    )
    attrs = _schedule(hass, entry)
    # With solar valuation off, every slot costs the same (buy); the earliest is
    # chosen and it is grid-sourced.
    assert attrs["periods"][0]["source"] == "grid"


async def test_solar_allocation_by_priority(hass: HomeAssistant) -> None:
    # Two solar loads compete for the same surplus (two slots). The higher
    # priority load (target 30 min) claims both solar slots; the lower-priority
    # load then sees no excess and falls back to a grid slot.
    base = dt_util.now().replace(second=0, microsecond=0)
    hass.states.async_set("sensor.prices", "ok", _price_attrs(base))
    hass.states.async_set("sensor.solar", "ok", _solar_attrs(base, {2}))
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "Hub",
            "buy_price_entity": "sensor.prices",
            "solar_forecast_entity": ["sensor.solar"],
            "consumption_baseline_w": 0,
        },
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="High",
                unique_id=None,
                data={
                    "name": "High",
                    "mode": "non_sequential",
                    "target_minutes": 30,
                    "allow_solar": True,
                    "draw_kw": 5.0,
                    "priority": 10,
                },
            ),
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Low",
                unique_id=None,
                data={
                    "name": "Low",
                    "mode": "non_sequential",
                    "target_minutes": 15,
                    "allow_solar": True,
                    "draw_kw": 5.0,
                    "priority": 1,
                },
            ),
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reg = er.async_get(hass)
    by_title = {sub.title: sid for sid, sub in entry.subentries.items()}

    def source_of(title: str) -> str:
        sid = by_title[title]
        sensor_id = reg.async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")
        return hass.states.get(sensor_id).attributes["periods"][0]["source"]

    assert source_of("High") == "solar"
    assert source_of("Low") == "grid"


def _solar_slot() -> Slot:
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    return Slot(start=t0, end=t0 + timedelta(hours=1), buy=0.2, sell=0.05, excess_kwh=4.0)


def test_consume_excess_charges_a_run_already_under_way() -> None:
    # The engine clips the in-progress slot to `now`, so the period starts
    # mid-slot. Matching on the slot boundary would leave that slot's excess
    # untouched and let a lower-priority load claim the same kWh twice.
    slot = _solar_slot()
    residual = [SolarPeriod(slot.start, slot.end, 4.0)]
    # A 4 kW load running the last half-hour uses only that half's solar.
    halfway = slot.start + timedelta(minutes=30)
    running = [Period(halfway, slot.end, RunSource.SOLAR, 0.05)]
    LoadSchedulerCoordinator._consume_excess(residual, running, 4.0)
    assert residual == [SolarPeriod(slot.start, halfway, 4.0)]
    assert available_kwh_by_slot(residual, [slot])[slot.start] == pytest.approx(2.0)


def test_consume_excess_ignores_a_period_that_misses_the_slot() -> None:
    slot = _solar_slot()
    residual = [SolarPeriod(slot.start, slot.end, 4.0)]
    elsewhere = [Period(slot.end, slot.end + timedelta(minutes=30), RunSource.GRID, 0.2)]
    LoadSchedulerCoordinator._consume_excess(residual, elsewhere, 4.0)
    assert residual == [SolarPeriod(slot.start, slot.end, 4.0)]


def test_overlapping_claims_use_only_the_solar_remaining_during_each_run() -> None:
    slot = _solar_slot()
    t0 = slot.start
    residual = [SolarPeriod(t0, slot.end, 1.0)]
    first = Period(t0 + timedelta(minutes=10), t0 + timedelta(minutes=40))
    second = Period(t0 + timedelta(minutes=20), t0 + timedelta(minutes=50))
    LoadSchedulerCoordinator._consume_excess(residual, [first], 0.75)
    LoadSchedulerCoordinator._consume_excess(residual, [second], 0.5)

    assert residual == [
        SolarPeriod(t0, t0 + timedelta(minutes=10), 1.0),
        SolarPeriod(t0 + timedelta(minutes=10), t0 + timedelta(minutes=20), 0.25),
        SolarPeriod(t0 + timedelta(minutes=40), t0 + timedelta(minutes=50), 0.5),
        SolarPeriod(t0 + timedelta(minutes=50), slot.end, 1.0),
    ]
    used_first = 0.75 * 30 / 60
    used_second = (0.25 * 20 + 0.5 * 10) / 60
    unused = available_kwh_by_slot(residual, [slot])[t0]
    assert used_first + used_second + unused == pytest.approx(1.0)


def _tariff(base: datetime, minutes: int) -> dict:
    return {
        "data_today": [
            {
                "start": base.isoformat(),
                "end": (base + timedelta(minutes=minutes)).isoformat(),
                "buy": 0.30,
                "sell": 0.01,
            }
        ]
    }


def _forecast(base: datetime, *estimates: tuple[int, float]) -> dict:
    return {
        "detailedForecast": [
            {
                "period_start": (base + timedelta(minutes=minute)).isoformat(),
                "pv_estimate": power,
            }
            for minute, power in estimates
        ]
    }


async def test_elapsed_surplus_is_not_reallocated_after_priority_claim(hass, freezer) -> None:
    base = datetime(2026, 6, 17, 9, tzinfo=UTC)
    now = base + timedelta(minutes=4)
    freezer.move_to(now)
    entry = await _setup_with_prices(
        hass,
        _tariff(base, 15),
        _forecast(base, (0, 0.5), (15, 0.0)),
        {
            "name": "High",
            "mode": "non_sequential",
            "target_minutes": 15,
            "draw_kw": 0.5,
            "price_cap": 0.22,
            "priority": 10,
        },
        {
            "name": "Low",
            "mode": "non_sequential",
            "target_minutes": 15,
            "draw_kw": 0.43,
            "price_cap": 0.22,
            "priority": 1,
        },
    )
    plans = {sub.title: entry.runtime_data.data[sid] for sid, sub in entry.subentries.items()}
    assert [(p.start, p.end) for p in plans["High"].periods] == [
        (now, base + timedelta(minutes=15))
    ]
    assert plans["High"].quarter_end == base + timedelta(minutes=15)
    assert plans["Low"].periods == []
    assert plans["Low"].rationale.cheapest_cost == pytest.approx(0.30)

    registry = er.async_get(hass)
    attributes = {
        sub.title: hass.states.get(
            registry.async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")
        ).attributes
        for sid, sub in entry.subentries.items()
    }
    assert attributes["High"]["current_buy_price"] == 0.30
    assert attributes["High"]["current_effective_price"] == 0.01
    assert attributes["Low"]["current_effective_price"] == 0.30


async def test_boost_overlap_counts_each_minute_once(hass, freezer) -> None:
    base = datetime(2026, 6, 17, 9, tzinfo=UTC)
    freezer.move_to(base)
    entry = await _setup_with_prices(
        hass,
        _tariff(base, 60),
        _forecast(base, (0, 5.0), (60, 0.0)),
        {"name": "Heater", "target_minutes": 15, "draw_kw": 3.0},
    )
    await entry.runtime_data.async_boost(next(iter(entry.subentries)), 5)
    await hass.async_block_till_done()

    attrs = _schedule(hass, entry)
    (period,) = attrs["periods"]
    assert attrs["scheduled_minutes"] == 15
    assert period["avg_cost"] == pytest.approx((5 * 0.30 + 10 * 0.01) / 15, abs=1e-5)
    assert period["est_cost"] == attrs["est_cost"] == 0.08


async def test_hourly_price_does_not_spread_second_half_pv_into_first(hass, freezer) -> None:
    base = datetime(2026, 6, 17, 9, tzinfo=UTC)
    freezer.move_to(base + timedelta(minutes=4))
    entry = await _setup_with_prices(
        hass,
        _tariff(base, 60),
        _forecast(base, (0, 0.0), (30, 2.0), (60, 0.0)),
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 15,
            "draw_kw": 1.0,
            "price_cap": 0.10,
        },
    )
    plan = next(iter(entry.runtime_data.data.values()))
    assert [(p.start, p.end, p.source) for p in plan.periods] == [
        (base + timedelta(minutes=30), base + timedelta(minutes=45), RunSource.SOLAR)
    ]


async def test_sequential_solar_keeps_tariff_start_boundaries_by_default(hass, freezer) -> None:
    base = datetime(2026, 6, 17, 9, tzinfo=UTC)
    freezer.move_to(base)
    entry = await _setup_with_prices(
        hass,
        _tariff(base, 60),
        _forecast(base, (0, 0.0), (17, 2.0), (60, 0.0)),
        {
            "name": "Heater",
            "mode": "sequential",
            "target_minutes": 15,
            "draw_kw": 1.0,
        },
    )
    plan = next(iter(entry.runtime_data.data.values()))
    assert [(p.start, p.end) for p in plan.periods] == [(base, base + timedelta(minutes=15))]
    assert plan.periods[0].avg_cost == pytest.approx(0.30)  # all PV comes after the cycle


@pytest.mark.parametrize(("cap", "scheduled"), [(0.19, False), (0.21, True)])
async def test_brief_pv_pulse_cannot_pay_for_imports_or_split_a_quarter(
    hass, freezer, cap, scheduled
) -> None:
    base = datetime(2026, 6, 17, 9, tzinfo=UTC)
    freezer.move_to(base)
    entry = await _setup_with_prices(
        hass,
        _tariff(base, 15),
        _forecast(base, (0, 0.0), (10, 5.0), (15, 0.0)),
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 15,
            "draw_kw": 1.0,
            "price_cap": cap,
        },
    )
    plan = next(iter(entry.runtime_data.data.values()))
    assert plan.rationale.cheapest_cost == pytest.approx((10 * 0.30 + 5 * 0.01) / 15)
    assert [(p.start, p.end) for p in plan.periods] == (
        [(base, base + timedelta(minutes=15))] if scheduled else []
    )
