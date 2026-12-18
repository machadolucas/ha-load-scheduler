"""Calibration of grid price risk and forecast solar production."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.load_scheduler import engine, price_source, solar_source
from custom_components.load_scheduler.const import DOMAIN
from custom_components.load_scheduler.coordinator import LoadSchedulerCoordinator


def reading(when, value, unit="kWh", **attrs):
    return SimpleNamespace(
        last_updated=when.astimezone(UTC),
        state=str(value),
        attributes={"unit_of_measurement": unit, **attrs},
    )


def test_valid_price_bands_are_scaled_and_bounded():
    row = {"start": "2026-03-01T10:00:00+00:00", "price_ct_per_kwh": 10, "p10": 6, "p90": 14}

    def margin(risk, **attrs):
        slot = price_source.normalize({"prices": [{**row, **attrs}]})[0]
        return slot.margin(0.03, risk)

    assert margin(50) == pytest.approx(0.02)
    assert margin(0) == 0
    assert margin(100) == margin(None) == 0.03
    assert margin(50, p10=None) == margin(50, p90=float("nan")) == 0.03
    assert margin(50, p10=11) == margin(50, p90=8) == 0.03


def test_solar_matches_completed_local_days_only():
    tz = ZoneInfo("Europe/Helsinki")
    # Include the 23-hour spring transition. The final reference supersedes the first.
    end = datetime(2026, 3, 31, tzinfo=tz)

    def at(days, hour):
        return (end - timedelta(days=days)).replace(hour=hour)

    forecast = [reading(at(n, 20), 2) for n in (5, 4, 3, 2, 1)]
    forecast.insert(2, reading(at(3, 14), 50))
    actual = [
        reading(at(4, 17), 30),
        reading(at(3, 17), 10),
        reading(at(3, 20), "unavailable"),
        reading(at(2, 4), 0),
        reading(at(2, 17), 200, "Wh"),
        reading(at(1, 5), 0),
        reading(at(0, 12), 2),
    ]
    fit = solar_source.fit_daily_production(forecast, actual, tz, end.date(), 3)
    assert fit.days == 2 and fit.predicted == 4 and fit.factor == pytest.approx(0.05)
    assert solar_source.fit_daily_production(forecast, actual[:4], tz, end.date(), 3).factor == 1
    assert solar_source.SolarFit(2, 0.1, 0).factor == solar_source.SolarFit(2, 1, 3).factor == 1
    assert solar_source.SolarFit(2, 1, 0).factor == 0


async def test_planning_discounts_before_baseline_and_only_after_published_prices(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "Test",
            "buy_price_entity": "sensor.real",
            "solar_forecast_entity": ["sensor.pv"],
            "solar_reference_entity": "sensor.reference",
            "solar_production_entity": "sensor.actual",
            "consumption_baseline_w": 400,
            "forecast_price_entity": "sensor.future",
            "forecast_price_margin": 0.03,
            "forecast_risk_pct": 50,
            "solar_history_days": 3,
        },
    )
    entry.add_to_hass(hass)
    coord = LoadSchedulerCoordinator(hass, entry)
    end = dt_util.start_of_local_day()
    start = dt_util.as_utc(end)
    hour = timedelta(hours=1)

    def history(hass, first, last, sensor, **kwargs):
        assert first < last == start and not kwargs["include_start_time_state"]
        reference = sensor == "sensor.reference"
        return {
            sensor: [
                reading(
                    (end - timedelta(days=n + int(reference))).replace(hour=17),
                    4 if reference else 1,
                )
                for n in [2, 1]
            ]
        }

    with (
        patch("homeassistant.components.recorder.history.state_changes_during_period", history),
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
    ):
        await coord.async_refresh_baseline()
    assert coord.solar_fit.factor == 0.25
    hass.states.async_set(
        "sensor.pv",
        "4",
        {
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 2},
                {"period_start": (start + hour / 2).isoformat(), "pv_estimate": 1},
            ]
        },
    )
    surplus = coord._excess_by_slot([engine.Slot(start, start + hour, 0.2)])
    assert len(surplus) == 1 and surplus[0].power_kw == pytest.approx(0.1)
    real = [price_source.ForecastSlot(start, start + hour, 0.2)]
    row = {
        "start": start.isoformat(),
        "end": (start + 2 * hour).isoformat(),
        "buy": 0.10,
        "p10": 0.06,
        "p90": 0.14,
    }
    for upper, price in [(0.14, 0.12), (None, 0.13)]:
        hass.states.async_set("sensor.future", "ok", {"prices": [{**row, "p90": upper}]})
        (slot,) = coord._forecast_slots(real)
        assert slot.start == start + hour and slot.buy == pytest.approx(price)
        assert real[0].buy == 0.2
    hass.states.async_set("sensor.future", "ok", {"prices": [row], "stale": True})
    assert coord._forecast_slots(real) == []
