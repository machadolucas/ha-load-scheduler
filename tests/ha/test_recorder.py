"""The recorder reads, against a real recorder database.

Elsewhere the recorder is mocked, which can't show what Core really returns for
a day's history or for hourly statistics.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD
from custom_components.load_scheduler.coordinator import LoadSchedulerCoordinator


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Shadow the package fixture: the recorder has to exist before ``hass``."""
    yield


def _coordinator(hass: HomeAssistant, hub: dict, **load) -> tuple[LoadSchedulerCoordinator, str]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices", **hub},
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={"name": "Heater", "target_minutes": 120, **load},
            )
        ],
    )
    entry.add_to_hass(hass)
    return LoadSchedulerCoordinator(hass, entry), next(iter(entry.subentries))


async def _record(hass, freezer, when, entity_id, value, attributes=None) -> None:
    freezer.move_to(when)
    hass.states.async_set(entity_id, value, attributes)
    await async_wait_recording_done(hass)


async def test_delivered_today_from_the_day_s_history(hass: HomeAssistant, freezer) -> None:
    """Only heat since local midnight counts, and only while power really flows."""
    freezer.move_to("2026-01-10T20:00:00Z")
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    coordinator, sid = _coordinator(
        hass,
        {},
        controlled_entity="switch.heater",
        feedback_entity="sensor.heater_power",
        feedback_idle_w=50,
    )
    watts = {"unit_of_measurement": "W"}
    # Heating across midnight (30 min of it today), then a relay left on with a
    # satisfied thermostat, then 45 more minutes.
    for minutes, power in ((-60, "3000"), (30, "0"), (120, "2900"), (165, "1")):
        await _record(
            hass,
            freezer,
            midnight + timedelta(minutes=minutes),
            "sensor.heater_power",
            power,
            watts,
        )
    await _record(hass, freezer, midnight + timedelta(minutes=170), "switch.heater", "on")
    freezer.move_to(midnight + timedelta(hours=4))
    await coordinator.async_refresh_delivered()
    assert coordinator._delivered_today[sid] == pytest.approx(75, abs=0.1)


async def test_delivered_today_without_feedback_follows_the_relay(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-01-10T20:00:00Z")
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    coordinator, sid = _coordinator(hass, {}, controlled_entity="switch.heater")
    for minutes, value in ((-20, "off"), (60, "on"), (100, "off")):
        await _record(hass, freezer, midnight + timedelta(minutes=minutes), "switch.heater", value)
    freezer.move_to(midnight + timedelta(hours=3))
    await coordinator.async_refresh_delivered()
    assert coordinator._delivered_today[sid] == pytest.approx(40, abs=0.1)


async def test_baseline_profile_from_hourly_statistics(hass: HomeAssistant) -> None:
    """300 W at night and 900 W by day, in local hours."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(days=5)
    hours = [start + timedelta(hours=h) for h in range(5 * 24)]
    async_import_statistics(
        hass,
        {
            "statistic_id": "sensor.house_power",
            "source": "recorder",
            "name": None,
            "unit_of_measurement": "W",
            "unit_class": "power",
            "has_sum": False,
            "mean_type": StatisticMeanType.ARITHMETIC,
        },
        [
            {"start": when, "mean": 900.0 if 7 <= dt_util.as_local(when).hour < 22 else 300.0}
            for when in hours
        ],
    )
    await async_wait_recording_done(hass)
    coordinator, _ = _coordinator(hass, {"baseline_entity": "sensor.house_power"})
    await coordinator.async_refresh_baseline()
    assert coordinator._baseline_profile is not None
    assert coordinator._baseline_profile[3] == pytest.approx(0.3)
    assert coordinator._baseline_profile[12] == pytest.approx(0.9)
    assert len(coordinator._baseline_profile) == 24


async def test_solar_fit_pairs_forecast_and_production(hass: HomeAssistant, freezer) -> None:
    """Yesterday evening's forecast for today against today's production."""
    freezer.move_to("2026-05-10T12:00:00Z")
    first = dt_util.start_of_local_day()
    kwh = {"unit_of_measurement": "kWh"}
    for day in range(4):
        evening = first + timedelta(days=day, hours=20)
        await _record(hass, freezer, evening, "sensor.forecast_tomorrow", str(20 + day), kwh)
        produced = evening + timedelta(minutes=30)
        await _record(hass, freezer, produced, "sensor.produced_today", str(8 + day), kwh)
    freezer.move_to(first + timedelta(days=4, hours=1))
    coordinator, _ = _coordinator(
        hass,
        {
            "solar_forecast_entity": ["sensor.solar"],
            "solar_reference_entity": "sensor.forecast_tomorrow",
            "solar_production_entity": "sensor.produced_today",
        },
    )
    await coordinator.async_refresh_baseline()
    # Days 2–4 have both: 9 + 10 + 11 kWh produced of 20 + 21 + 22 forecast.
    fit = coordinator.solar_fit
    assert (fit.days, fit.predicted, fit.actual) == (3, 63, 30)
