"""On-time measurement used for recorder-backed 'delivered today'."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD
from custom_components.load_scheduler.coordinator import (
    DeliveryTarget,
    _measure_delivery,
    _state_on,
)


def _on_minutes(states, start, end, threshold):
    target = DeliveryTarget(
        "sensor.feedback" if threshold is not None else None,
        "switch.test",
        threshold or 0,
        "W",
        True,
    )
    fb, relay = (states, []) if threshold is not None else ([], states)
    return _measure_delivery(fb, relay, start, end, target)[0]


class _FakeState:
    def __init__(self, state: str, last_changed: datetime) -> None:
        self.state = state
        self.last_changed = last_changed


def test_state_on_with_power_threshold() -> None:
    assert _state_on("60", 50) is True  # element drawing power => delivering
    assert _state_on("40", 50) is False  # below idle threshold => idle
    assert _state_on("unavailable", 50) is False
    # No threshold => plain on/off entity.
    assert _state_on("on", None) is True
    assert _state_on("off", None) is False


def test_state_on_binary_feedback_fallback() -> None:
    """A feedback_entity may be a binary_sensor: non-numeric state with a
    threshold configured falls back to the on/off check instead of always
    reading as not-delivering (mirrors sensor.py's live-dot fallback)."""
    assert _state_on("on", 50) is True
    assert _state_on("heating", 50) is True
    assert _state_on("off", 50) is False
    assert _state_on("unknown", 50) is False
    assert _state_on("unavailable", 50) is False


def test_on_minutes_sums_on_durations_and_clamps_window() -> None:
    start = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    end = start + timedelta(hours=2)
    states = [
        _FakeState("on", start - timedelta(hours=1)),  # already on before midnight
        _FakeState("off", start + timedelta(minutes=30)),
        _FakeState("on", start + timedelta(minutes=60)),  # on again until end
    ]
    # on 00:00–00:30 (30) + on 01:00–02:00 (60) = 90 min
    assert _on_minutes(states, start, end, None) == 90.0


def test_on_minutes_power_threshold() -> None:
    start = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    states = [
        _FakeState("0", start),
        _FakeState("3000", start + timedelta(minutes=15)),  # heating 00:15–01:00 = 45
    ]
    assert _on_minutes(states, start, end, 50) == 45.0


def test_on_minutes_empty() -> None:
    start = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    assert _on_minutes([], start, start + timedelta(hours=1), None) == 0.0


def test_on_minutes_binary_feedback_with_threshold() -> None:
    """A power threshold over recorded on/off states still counts the "on"
    span, via _state_on's binary fallback, instead of reading 0 all day."""
    start = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    end = start + timedelta(hours=1)
    states = [
        _FakeState("off", start),
        _FakeState("on", start + timedelta(minutes=15)),  # heating 00:15-01:00 = 45
    ]
    assert _on_minutes(states, start, end, 50) == 45.0


def _hub_entry(hass: HomeAssistant, load_data: dict) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data=load_data,
            )
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def test_delivered_targets_dead_feedback_falls_back_to_controlled(
    hass: HomeAssistant,
) -> None:
    """An unavailable feedback sensor must not zero delivered-minutes all day —
    the target degrades to the controlled entity (no threshold)."""
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", {"data_today": [], "data_tomorrow": []})
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.heater_power", "unavailable")
    entry = _hub_entry(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 60,
            "controlled_entity": "switch.heater",
            "feedback_entity": "sensor.heater_power",
            "feedback_idle_w": 50,
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    targets = coordinator._delivered_targets()
    target = targets[subentry_id]
    assert target.relay == "switch.heater" and not target.live
    assert target.feedback == "sensor.heater_power"  # still preserve historical readings


async def test_delivered_targets_live_feedback_used_directly(hass: HomeAssistant) -> None:
    """A live (non-dead) feedback sensor is used as-is, with its idle-W threshold."""
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", {"data_today": [], "data_tomorrow": []})
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.heater_power", "0.0")
    entry = _hub_entry(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 60,
            "controlled_entity": "switch.heater",
            "feedback_entity": "sensor.heater_power",
            "feedback_idle_w": 50,
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    targets = coordinator._delivered_targets()
    assert targets[subentry_id] == DeliveryTarget(
        "sensor.heater_power", "switch.heater", 50, None, True
    )


async def test_delivered_targets_scale_threshold_to_a_kw_feedback_sensor(
    hass: HomeAssistant,
) -> None:
    """A kW feedback sensor gets its W threshold expressed in kW (50 W → 0.05)."""
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", {"data_today": [], "data_tomorrow": []})
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.heater_power", "1.5", {"unit_of_measurement": "kW"})
    entry = _hub_entry(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 60,
            "controlled_entity": "switch.heater",
            "feedback_entity": "sensor.heater_power",
            "feedback_idle_w": 50,
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    target = entry.runtime_data._delivered_targets()[subentry_id]
    start = datetime(2026, 6, 16, tzinfo=UTC)
    rows = [_FakeState("0.04", start), _FakeState("0.05", start + timedelta(minutes=10))]
    assert _measure_delivery(rows, [], start, start + timedelta(hours=1), target) == (
        50,
        "feedback",
        False,
    )


def test_power_history_outweighs_relay_even_before_feedback_restores():
    start = datetime(2026, 6, 16, tzinfo=UTC)

    def row(value, minutes):
        return _FakeState(value, start + timedelta(minutes=minutes))

    target = DeliveryTarget("sensor.power", "switch.test", 50, "W", False)
    relay = [row("on", -20), row("off", 35)]
    feedback = [row("200", -5), row("0", 10), row("unavailable", 30), row("200", 45)]
    # 10 known minutes + 5 relay minutes during the gap + 15 known minutes.
    end = start + timedelta(hours=1)
    assert _measure_delivery(feedback, relay, start, end, target) == (30, "mixed", True)
    assert _measure_delivery([], relay, start, end, target) == (35, "relay", True)
    assert _measure_delivery(feedback[:2], relay, start, end, target) == (10, "feedback", True)


@pytest.mark.parametrize("cooldown", [False, True])
async def test_restore_remeasures_once_and_ordinary_samples_do_not(hass, freezer, cooldown):
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    # Keep the regular five-minute tick out of this window. Exercise the
    # coordinator's ten-second cooldown explicitly instead of depending on UTC.
    freezer.move_to("2026-06-05 10:01:00+00:00")
    hass.states.async_set("sensor.prices", "ok", {"data_today": []})
    entry = _hub_entry(
        hass,
        {
            "name": "Test",
            "mode": "non_sequential",
            "target_minutes": 0,
            "controlled_entity": "switch.heater",
            "feedback_entity": "sensor.power",
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    sid = next(iter(entry.subentries))
    coord._delivered_at = dt_util.utcnow()
    if cooldown:
        await coord.async_request_refresh()

    async def remeasure():
        coord._delivered_today = {sid: 15}
        coord._delivery_status[sid] = ("feedback", False)
        coord._delivered_at = dt_util.utcnow()

    with patch.object(coord, "async_refresh_delivered", side_effect=remeasure) as measure:

        async def advance(seconds):
            freezer.tick(timedelta(seconds=seconds))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

        hass.states.async_set("sensor.power", "0")
        await hass.async_block_till_done()
        await advance(4)  # availability batch completes after three seconds
        assert measure.await_count == (0 if cooldown else 1)
        await advance(7)  # an existing coordinator refresh can defer this until t+10
        measure.assert_awaited_once()
        hass.states.async_set("sensor.power", "200")
        await hass.async_block_till_done()
        await advance(15)  # past both timers, so a second query would have fired
        measure.assert_awaited_once()
        assert coord.data[sid].delivered_minutes == 15
        assert coord.data[sid].delivery_source == "feedback"
        assert not coord.data[sid].delivery_provisional
