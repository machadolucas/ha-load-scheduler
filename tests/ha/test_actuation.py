"""Actuation, restart catch-up, and runtime persistence."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import Mock

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.load_scheduler import actuation, coordinator
from custom_components.load_scheduler.const import DOMAIN, SAVE_DELAY, SUBENTRY_TYPE_LOAD


def _price_attributes(cheap: tuple[int, ...], n: int = 24) -> dict:
    base = dt_util.now().replace(second=0, microsecond=0)
    today = [
        {
            "start": (base + timedelta(minutes=15 * i)).isoformat(),
            "end": (base + timedelta(minutes=15 * (i + 1))).isoformat(),
            "buy": 0.01 if i in cheap else 0.20,
            "sell": 0.005,
        }
        for i in range(n)
    ]
    return {"data_today": today, "data_tomorrow": []}


async def _setup(
    hass: HomeAssistant,
    load_data: dict,
    cheap: tuple[int, ...],
    controlled_state: str | None = None,
    hub_data: dict | None = None,
) -> MockConfigEntry:
    hass.states.async_set("sensor.prices", "ok", _price_attributes(cheap))
    if controlled_state is not None:
        hass.states.async_set(load_data["controlled_entity"], controlled_state)
    subentry = ConfigSubentryData(
        subentry_type=SUBENTRY_TYPE_LOAD, title="Heater", unique_id=None, data=load_data
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices", **(hub_data or {})},
        unique_id="sensor.prices",
        subentries_data=[subentry],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _called_for(calls, entity_id: str) -> bool:
    return any(c.data.get("entity_id") == entity_id for c in calls)


async def test_actuates_on_when_now_is_in_a_period(hass: HomeAssistant) -> None:
    on = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 30,
            "controlled_entity": "input_boolean.heater",
        },
        cheap=(0, 1),  # cheapest two slots cover "now"
        controlled_state="off",
    )
    assert _called_for(on, "input_boolean.heater")


async def test_restart_catch_up_turns_off_a_load_left_on(hass: HomeAssistant) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    # Cheapest slots are hours away => nothing should be running now. The
    # controlled entity is still "on" (left on before a restart) => reconcile
    # must switch it off.
    await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 30,
            "controlled_entity": "input_boolean.heater",
        },
        cheap=(20, 21),
        controlled_state="on",
    )
    assert _called_for(off, "input_boolean.heater")


async def test_informational_load_is_never_actuated(hass: HomeAssistant) -> None:
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    await _setup(
        hass,
        {
            "name": "Dishwasher",
            "mode": "informational",
            "target_minutes": 30,
            "controlled_entity": "input_boolean.dw",
        },
        cheap=(0, 1),
        controlled_state="off",
    )
    assert on == []
    assert off == []


async def test_target_persists_across_reload(hass: HomeAssistant) -> None:
    entry = await _setup(
        hass,
        {"name": "Heater", "mode": "non_sequential", "target_minutes": 30},
        cheap=(0, 1),
    )
    subentry_id = next(iter(entry.subentries))
    reg = er.async_get(hass)
    number_id = reg.async_get_entity_id("number", DOMAIN, f"{subentry_id}_target")

    await hass.services.async_call(
        "number", "set_value", {"entity_id": number_id, "value": 45}, blocking=True
    )
    await hass.async_block_till_done()
    # Flush the debounced Store write, then reload the entry.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SAVE_DELAY + 1))
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    number_id = reg.async_get_entity_id("number", DOMAIN, f"{subentry_id}_target")
    assert float(hass.states.get(number_id).state) == 45


async def test_target_number_shows_every_click_within_the_refresh_debounce(
    hass: HomeAssistant,
) -> None:
    # The refresh after a set is debounced; the runtime (source of truth) is
    # published at once, so a second click inside the cooldown isn't lost.
    entry = await _setup(
        hass,
        {"name": "Heater", "mode": "non_sequential", "target_minutes": 30},
        cheap=(0, 1),
    )
    subentry_id = next(iter(entry.subentries))
    number_id = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{subentry_id}_target")
    for value in (45, 60):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": number_id, "value": value}, blocking=True
        )
    assert float(hass.states.get(number_id).state) == 60


async def test_period_end_replans_before_switching_off(hass: HomeAssistant, freezer) -> None:
    # 2026-11-16 07:45: a plan a few minutes old ended the run; the actuator
    # switched the heater off at the boundary and the next tick, 40 s later,
    # switched it back on. A period end must replan first and act on that.
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 15,
            "controlled_entity": "input_boolean.heater",
        },
        cheap=(0,),
        controlled_state="off",
    )
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    hass.states.async_set("input_boolean.heater", "on")  # our command landed
    await hass.async_block_till_done()
    (period,) = coord.data[sid].periods
    # The need grows without an event that would replan (as delivery measured
    # meanwhile can shrink or keep it): only a replan at the boundary sees it.
    coord.runtime_for(sid).target_minutes = 45

    # Fire only the actuator's boundary wake-up: jumping the clock with
    # async_fire_time_changed would also run the 5-minute replan tick.
    freezer.move_to(period.end)
    coord.actuator._unsub_boundary()  # it is fired by hand here instead
    coord.actuator._boundary_fired(period.end)
    await hass.async_block_till_done()

    assert not _called_for(off, "input_boolean.heater")
    assert coord.data[sid].active_period(period.end) is not None


@pytest.mark.parametrize("delay_ms", [0, 1, 120, 2000])
async def test_finish_only_the_quarter_already_selected(hass, freezer, delay_ms):
    freezer.move_to("2026-01-01 03:45:00")
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.delivered", "227.6")
    entry = await _setup(
        hass,
        {
            "name": "Floor",
            "target_minutes": 240,
            "min_service_minutes": 60,
            "price_cap": 0.15,
            "controlled_entity": "input_boolean.heater",
            "delivered_entity": "sensor.delivered",
        },
        cheap=(0,),
        controlled_state="off",
    )
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    hass.states.async_set("input_boolean.heater", "on")
    await hass.async_block_till_done()
    (period,) = coord.data[sid].periods
    freezer.move_to(period.end - timedelta(minutes=5))
    hass.states.async_set("sensor.delivered", "237.6")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data[sid].active_period(dt_util.utcnow()).end == period.end
    assert not off

    # The relay can still be on when the end timer runs, even several seconds late.
    freezer.move_to(period.end + timedelta(milliseconds=delay_ms))
    hass.states.async_set("sensor.delivered", "242.6")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert not coord.data[sid].periods
    assert len(off) == 1


@pytest.mark.parametrize("recovered", ["on", "off"])
@pytest.mark.parametrize("target", [0, 60])
async def test_refresh_during_missing_relay_preserves_only_a_running_quarter(
    hass, freezer, recovered, target
):
    freezer.move_to("2026-01-01 03:45:00")
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entity = "input_boolean.heater"
    entry = await _setup(
        hass,
        {
            "name": "Floor",
            "target_minutes": target,
            "min_service_minutes": 15,
            "controlled_entity": entity,
        },
        cheap=(0, 4, 5, 6, 7),
        controlled_state="off",
    )
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    hass.states.async_set(entity, "on")
    await hass.async_block_till_done()
    end = coord.data[sid].quarter_end
    assert end is not None
    on.clear()
    freezer.move_to(end - timedelta(minutes=9))
    for state in ("unavailable", "unknown"):
        hass.states.async_set(entity, state)
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.data[sid].active_period(dt_util.utcnow()).end == end
        assert coord.actuator.decision_attributes(sid)["observed_state"] == "unknown"
        assert not on and not off

    hass.states.async_set(entity, recovered)
    await hass.async_block_till_done()
    assert not off and not on
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert bool(coord.data[sid].active_period(dt_util.utcnow())) == (recovered == "on")
    assert not off and not on
    freezer.move_to(end)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert not coord.data[sid].active_period(end)
    assert len(off) == (1 if recovered == "on" else 0)


@pytest.mark.parametrize("event_first", [True, False])
@pytest.mark.parametrize("continue_run", [True, False])
async def test_live_event_racing_period_end(hass, freezer, monkeypatch, event_first, continue_run):
    freezer.move_to("2026-01-01 03:45:00")
    calls = []

    async def echo(call):
        calls.append(call.service)
        hass.states.async_set("input_boolean.heater", "on" if call.service == "turn_on" else "off")

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("homeassistant", service, echo)
    hass.states.async_set("sensor.sell", "0.20")
    entry = await _setup(
        hass,
        {"name": "Heater", "target_minutes": 15, "controlled_entity": "input_boolean.heater"},
        cheap=(0,),
        controlled_state="off",
        hub_data={"live_sell_entity": "sensor.sell"},
    )
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    (period,) = coord.data[sid].periods
    assert calls == ["turn_on"]
    calls.clear()
    coord.runtime_for(sid).target_minutes = 45 if continue_run else 0
    release = asyncio.Event()
    refresh = coord.async_refresh
    refreshes = 0

    async def slow_refresh():
        nonlocal refreshes
        refreshes += 1
        await release.wait()
        await refresh()

    monkeypatch.setattr(coord, "async_refresh", slow_refresh)
    # Advance only the planner and actuator. Moving the event loop's clock
    # would also fire the periodic tick and the sensors' own timers.
    clock = Mock(wraps=dt_util)
    clock.utcnow.return_value = period.end + timedelta(milliseconds=5)
    clock.now.return_value = dt_util.as_local(clock.utcnow.return_value)
    monkeypatch.setattr(actuation, "dt_util", clock)
    monkeypatch.setattr(coordinator, "dt_util", clock)
    coord.actuator._unsub_boundary()
    try:
        if event_first:
            hass.states.async_set("sensor.sell", "0.24")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        coord.actuator._boundary_fired(period.end)
        for _ in range(3):
            await asyncio.sleep(0)
        hass.states.async_set("sensor.sell", "0.25")
        # Drain the state listener and its scheduled reconcile while the recorder waits.
        for _ in range(5):
            await asyncio.sleep(0)
        before_refresh = list(calls)
    finally:
        release.set()
        await hass.async_block_till_done()
    assert not before_refresh
    assert refreshes == 1
    assert calls == ([] if continue_run else ["turn_off"])


async def test_timed_out_boundary_refresh_releases_expired_run_once(hass, freezer, monkeypatch):
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(
        hass,
        {"name": "Floor", "target_minutes": 15, "controlled_entity": "input_boolean.heater"},
        cheap=(0,),
        controlled_state="on",
    )
    coord = entry.runtime_data
    (period,) = next(iter(coord.data.values())).periods
    attempts = 0

    async def timeout():
        nonlocal attempts
        attempts += 1
        raise TimeoutError

    monkeypatch.setattr(coord, "async_refresh", timeout)
    coord.actuator._unsub_boundary()
    freezer.move_to(period.end)
    coord.actuator._boundary_fired(period.end)
    await hass.async_block_till_done()
    assert attempts == 1
    assert len(off) == 1


async def test_already_satisfied_at_startup_cannot_inherit_a_quarter(hass, freezer):
    freezer.move_to("2026-01-01 03:45:02")
    hass.states.async_set("sensor.delivered", "300")
    hass.states.async_set("input_boolean.heater", "on")
    freezer.tick(timedelta(seconds=2))
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(
        hass,
        {
            "name": "Floor",
            "target_minutes": 240,
            "min_service_minutes": 60,
            "controlled_entity": "input_boolean.heater",
            "delivered_entity": "sensor.delivered",
        },
        cheap=(0,),
    )
    assert not next(iter(entry.runtime_data.data.values())).periods
    assert len(off) == 1
