"""Schedule sensor exposes actual on/heating state for the card's dot."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD


def _prices() -> dict:
    base = dt_util.now().replace(second=0, microsecond=0)
    return {
        "data_today": [
            {
                "start": (base + timedelta(minutes=15 * i)).isoformat(),
                "end": (base + timedelta(minutes=15 * (i + 1))).isoformat(),
                "buy": 0.10,
            }
            for i in range(24)
        ],
        "data_tomorrow": [],
    }


async def test_effective_rule_updates_without_replanning_and_tracks_unknown_relay(hass):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", _prices())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="sensor.prices",
        data={"name": "Hub", "buy_price_entity": "sensor.prices", "decision_history": True},
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={
                    "name": "Heater",
                    "mode": "non_sequential",
                    "target_minutes": 0,
                    "controlled_entity": "switch.heater",
                    "temp_entity": "sensor.room",
                    "temp_min": 18,
                    "keep_on_price": 0.11,
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hub = entry.runtime_data
    sid = next(iter(entry.subentries))
    registry = er.async_get(hass)
    sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")
    binary = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{sid}_running")

    def attrs():
        return hass.states.get(sensor).attributes

    assert attrs()["decision_rule"] == "keep_on_price"
    assert attrs()["decision_until"] and attrs()["requested_state"] == "on"
    assert attrs()["observed_state"] == "unknown" and attrs()["active"] is None
    assert hass.states.get(binary).state == "unknown"
    assert not on and not off
    await hub.async_set_enabled(sid, False)
    await hub.async_boost(sid, 15)
    await hass.async_block_till_done()
    assert attrs()["decision_rule"] == "boost"
    assert not attrs()["enabled"] and attrs()["status"] == "ok"
    assert attrs()["decision_until"] == hub.runtime[sid].boost_until.isoformat()
    hass.states.async_set("switch.heater", "off")
    await hass.async_block_till_done()
    assert attrs()["observed_state"] == "off" and attrs()["pending_command"] == "on"
    hass.states.async_set("switch.heater", "on")
    await hass.async_block_till_done()
    assert attrs()["observed_state"] == "on" and attrs()["pending_command"] is None
    for i in range(24):
        hass.states.async_set("sensor.room", "19" if i % 2 else "17")
        await hass.async_block_till_done()
        assert attrs()["decision_rule"] == ("boost" if i % 2 else "temperature")
    history = hub.actuator.diagnostics(sid)["decision_history"]
    assert len(history) == 20
    assert all(
        a["decision_rule"] != b["decision_rule"] for a, b in zip(history, history[1:], strict=False)
    )
    await hub.async_stop_boost(sid)
    await hass.async_block_till_done()
    assert off and attrs()["decision_rule"] == "stop"
    assert attrs()["pending_command"] == attrs()["requested_state"] == "off"
    assert attrs()["observed_state"] == "on"
    hass.states.async_set("switch.heater", "off")
    await hass.async_block_till_done()
    assert attrs()["decision_rule"] == "manual_hold" and attrs()["decision_until"]
    assert attrs()["requested_state"] is None and attrs()["pending_command"] is None
    hass.states.async_set("switch.heater", "unavailable")
    await hass.async_block_till_done()
    assert attrs()["observed_state"] == "unknown" and attrs()["active"] is None
    assert hass.states.get(binary).state == "unknown"


async def test_schedule_sensor_active_and_heating(hass: HomeAssistant) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", _prices())
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.heater_power", "0", {"unit_of_measurement": "W"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={
                    "name": "Heater",
                    "mode": "non_sequential",
                    "target_minutes": 60,
                    "controlled_entity": "switch.heater",
                    "feedback_entity": "sensor.heater_power",
                    "feedback_idle_w": 50,
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    sid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{subentry_id}_schedule")

    # Off (switch off, element drawing nothing).
    attrs = hass.states.get(sid).attributes
    assert attrs["active"] is False and attrs["heating"] is False

    # On but element idle (power below threshold) => active, not heating.
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.heater_power", "20", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    attrs = hass.states.get(sid).attributes
    assert attrs["active"] is True and attrs["heating"] is False

    # Element drawing power => heating.
    hass.states.async_set("sensor.heater_power", "1500", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert hass.states.get(sid).attributes["heating"] is True

    # The same draw from a kW-reporting sensor is still heating (1.5 kW is not
    # "1.5 W, below the 50 W idle threshold").
    hass.states.async_set("sensor.heater_power", "1.5", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    assert hass.states.get(sid).attributes["heating"] is True
    hass.states.async_set("sensor.heater_power", "0.02", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    assert hass.states.get(sid).attributes["heating"] is False


async def test_schedule_sensor_rationale_attributes(hass: HomeAssistant) -> None:
    """The diagnostic card's data: targets math + a static config summary."""
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", _prices())
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("sensor.heater_power", "0", {"unit_of_measurement": "W"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={
                    "name": "Heater",
                    "mode": "non_sequential",
                    "target_minutes": 60,
                    "controlled_entity": "switch.heater",
                    "feedback_entity": "sensor.heater_power",
                    "feedback_idle_w": 50,
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    sid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{subentry_id}_schedule")
    attrs = hass.states.get(sid).attributes

    # Rationale: nothing delivered yet, so the full target remains and is scheduled.
    assert attrs["delivered_minutes"] == 0
    assert attrs["remaining_minutes"] == 60
    assert attrs["min_service_remaining"] == 0
    # Whole quarters; the first is already a few seconds under way (the fixture
    # slots start at "now"), and only its remainder is still to come.
    assert 58 < attrs["scheduled_minutes"] <= 60
    days = attrs["daily_progress"]
    assert abs(days["today_minutes"] + days["tomorrow_minutes"] - attrs["scheduled_minutes"]) < 0.2
    assert attrs["est_cost"] is None  # no draw_kw configured
    assert attrs["periods"][0]["avg_cost"] == 0.1
    assert attrs["periods"][0]["est_cost"] is None
    assert attrs["solar_enabled"] is False  # hub has no solar source
    assert attrs["boost_until"] is None

    # Structured rationale the diagnostic card narrates.
    rat = attrs["rationale"]
    assert rat is not None
    assert rat["skip_reason"] is None  # the full target was scheduled
    assert rat["mode"] == "non_sequential"
    assert rat["scheduled_minutes"] == attrs["scheduled_minutes"]
    assert rat["cap"] is None
    assert rat["solar_enabled"] is False
    assert rat["boost"] is False
    assert rat["cheapest_cost"] == 0.1
    assert rat["candidate_count"] > 0

    # Static config summary (the load's type + its wiring).
    cfg = attrs["config"]
    assert cfg["mode"] == "non_sequential"
    assert cfg["priority"] == 0
    assert cfg["runs_per_day"] == 1
    assert cfg["target_type"] == "runtime"
    assert cfg["allow_solar"] is True
    assert cfg["cap"] is None
    assert cfg["controlled_entity"] == "switch.heater"
    assert cfg["feedback_entity"] == "sensor.heater_power"
    assert cfg["feedback_idle_w"] == 50  # card uses this to split heating vs idle

    # Delivered-today shrinks the remaining target (dynamic remaining). Pin the
    # measurement timestamp so the throttled recorder refresh doesn't overwrite.
    coordinator = entry.runtime_data
    coordinator._delivered_today[subentry_id] = 20.0
    coordinator._delivered_at = dt_util.utcnow()
    await coordinator.async_request_refresh()
    await hass.async_block_till_done()
    attrs = hass.states.get(sid).attributes
    assert attrs["delivered_minutes"] == 20
    assert attrs["remaining_minutes"] == 40


async def test_rationale_reports_all_above_cap(hass: HomeAssistant) -> None:
    """A cap below every price leaves nothing scheduled, explained as such."""
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("sensor.prices", "ok", _prices())  # all slots @ 0.10
    hass.states.async_set("switch.heater", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={
                    "name": "Heater",
                    "mode": "non_sequential",
                    "target_minutes": 60,
                    "min_service_minutes": 0,
                    "price_cap": 0.05,  # below every 0.10 slot
                    "controlled_entity": "switch.heater",
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    subentry_id = next(iter(entry.subentries))
    sid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{subentry_id}_schedule")
    rat = hass.states.get(sid).attributes["rationale"]
    assert rat["skip_reason"] == "all_above_cap"
    assert rat["cap"] == 0.05
    assert rat["cap_qualifying_count"] == 0
    assert rat["scheduled_minutes"] == 0


def test_schedule_sensor_excludes_bulky_attrs_from_recorder() -> None:
    """The big, slow-changing attributes stay out of the recorder."""
    from custom_components.load_scheduler.sensor import LoadScheduleSensor

    assert {
        "periods",
        "config",
        "rationale",
        "daily_progress",
    } <= LoadScheduleSensor._unrecorded_attributes
