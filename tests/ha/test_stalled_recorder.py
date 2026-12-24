"""A database that accepts a query and never answers.

Core sets no read timeout for MariaDB, so every replan, and with it every boost,
used to wait for as long as the database was stuck.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from hub import Hub, set_prices, set_up

from custom_components.load_scheduler.solar_source import SolarFit

# No frozen clock in this file: it would stop the very timeout that is tested.

HISTORY = {
    "baseline_entity": "sensor.house_power",
    "solar_forecast_entity": ["sensor.pv"],
    "solar_reference_entity": "sensor.pv",
    "solar_production_entity": "sensor.produced",
}


class Database:
    """Stands in for the recorder: ``answer`` is a value, or ``None`` for no answer."""

    def __init__(self) -> None:
        self.answer = None
        self.waiting: list[asyncio.Future] = []

    def async_add_executor_job(self, _read, *_args) -> asyncio.Future:
        job = asyncio.get_running_loop().create_future()
        if self.answer is None:
            self.waiting.append(job)
        else:
            job.set_result(self.answer)
        return job


@pytest.fixture
def database(monkeypatch) -> Database:
    fake = Database()
    monkeypatch.setattr("homeassistant.components.recorder.get_instance", lambda _hass: fake)
    monkeypatch.setattr("custom_components.load_scheduler.coordinator.RECORDER_TIMEOUT_S", 0.05)
    return fake


@pytest.fixture
def cheap(hass: HomeAssistant) -> datetime:
    """Prices with one cheap hour; its start."""
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    set_prices(hass, hour, [0.2] * 3 + [0.1] + [0.2] * 20)
    return hour + timedelta(hours=3)


async def _measure_again(hub: Hub) -> None:
    hub.coordinator._delivered_at = None  # as after two minutes
    await hub.replan()


async def test_the_hub_starts_and_plans_without_an_answer(
    hass: HomeAssistant, database, cheap
) -> None:
    async with asyncio.timeout(5):
        hub = await set_up(
            hass,
            hub=HISTORY,
        )

    assert hub.next_start == cheap
    assert hub.schedule.attributes["delivery_source"] == "unavailable"


async def test_a_boost_works_while_the_database_is_stuck(
    hass: HomeAssistant, database, cheap
) -> None:
    hub = await set_up(hass)

    async with asyncio.timeout(2):
        await hub.coordinator.async_boost(hub.sid, 60)
        await hass.async_block_till_done()

    assert len(hub.on) == 1


async def test_a_stuck_read_is_not_asked_again_and_the_last_value_stays(
    hass: HomeAssistant, database, cheap, caplog
) -> None:
    database.answer = {}, {}
    hub = await set_up(hass)
    database.answer = {hub.sid: (30.0, "relay", False)}, {}
    await _measure_again(hub)
    assert hub.schedule.attributes["delivered_minutes"] == 30.0

    database.answer = None
    for _ in range(4):
        await _measure_again(hub)
    (late,) = database.waiting
    attributes = hub.schedule.attributes
    assert attributes["delivered_minutes"] == 30.0
    assert attributes["remaining_minutes"] == 30.0
    assert attributes["delivery_source"] == "last_known"
    assert caplog.text.count("Recorder source unusable: no answer to the delivery read") == 1

    # It comes back: the late answer counts, and then the next one.
    late.set_result(({hub.sid: (35.0, "relay", False)}, {}))
    await hass.async_block_till_done()
    assert hub.schedule.attributes["delivered_minutes"] == 35.0
    assert hub.schedule.attributes["delivery_source"] == "relay"
    database.answer = {hub.sid: (45.0, "relay", False)}, {}
    await _measure_again(hub)
    assert hub.schedule.attributes["delivered_minutes"] == 45.0


async def test_what_is_learned_from_history_may_come_late(
    hass: HomeAssistant, database, cheap
) -> None:
    """It is only read at the start and once a night: a slow start cost a whole day."""
    hub = await set_up(hass, hub=HISTORY)
    solar, baseline, _delivery = database.waiting
    plans = []
    hub.coordinator.async_add_listener(lambda: plans.append(hub.coordinator.solar_fit.factor))

    solar.set_result(SolarFit(4, 10.0, 6.0))
    midnight = dt_util.start_of_local_day() - timedelta(days=1)
    rows = [
        {"start": (midnight + timedelta(hours=h)).timestamp(), "mean": 2500.0} for h in range(24)
    ]
    baseline.set_result({"sensor.house_power": rows})
    await hass.async_block_till_done()

    assert plans[-1] == 0.6
    assert set(hub.coordinator._baseline_profile.values()) == {2.5}


async def test_a_late_answer_for_an_unloaded_hub_is_ignored(
    hass: HomeAssistant, database, cheap, caplog
) -> None:
    hub = await set_up(hass, hub=HISTORY)
    solar, _baseline, delivery = database.waiting
    assert await hass.config_entries.async_unload(hub.entry.entry_id)

    solar.set_result(SolarFit(4, 10.0, 6.0))
    delivery.set_result(({hub.sid: (35.0, "relay", False)}, {}))
    await hass.async_block_till_done()

    assert hub.coordinator.solar_fit.factor == 1.0
    assert "ERROR" not in caplog.text


async def test_a_read_that_fails_late_leaves_no_trace(
    hass: HomeAssistant, database, cheap, caplog
) -> None:
    await set_up(hass)
    assert database.waiting

    for job in database.waiting:
        job.set_exception(RuntimeError("connection lost"))
    await hass.async_block_till_done()

    assert "never retrieved" not in caplog.text
