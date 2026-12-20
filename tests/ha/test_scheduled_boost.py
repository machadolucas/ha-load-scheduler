"""One-shot flexible requests through HA services, sensors and storage."""

from datetime import UTC, datetime, timedelta

import pytest
import voluptuous as vol
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service
from test_forecast_price import _setup
from test_reserve import snapshot

from custom_components.load_scheduler.const import DOMAIN

NOW = datetime(2026, 1, 1, 22, 10, tzinfo=UTC)


async def setup(hass, freezer, **config):
    freezer.move_to(NOW)
    hass.states.async_set("switch.heater", "off")
    on = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 30,
            "draw_kw": 3,
            "controlled_entity": "switch.heater",
            "horizon_hours": 48,
            **config,
        },
    )
    sid = next(iter(entry.subentries))
    sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")

    async def call(service="schedule_boost", **data):
        result = await hass.services.async_call(
            DOMAIN, service, {"entity_id": sensor, **data}, blocking=True, return_response=True
        )
        return result["scheduled_boost"][sid]

    return entry, sid, call, lambda: hass.states.get(sensor).attributes, on


async def test_preview_commit_adjust_cancel(hass, freezer):
    entry, sid, call, attrs, on = await setup(hass, freezer)
    hub = entry.runtime_data
    before = hub._runtime_snapshot()
    assert attrs()["scheduled_boost_supported"] and not attrs()["scheduled_charge_supported"]
    preview = await call(minutes=60, within_hours=36, preview=True)
    assert preview["planned_minutes"] == 60 and preview["extra_cost"] == 0.15
    assert dt_util.parse_datetime(preview["periods"][0]["start"]) >= NOW + timedelta(hours=23)
    assert not attrs()["scheduled_boost"] and hub._runtime_snapshot() == before
    saved = await call(minutes=60, within_hours=36)
    assert preview == saved == attrs()["scheduled_boost"]
    assert attrs()["scheduled_minutes"] == 90
    assert sum(p.get("scheduled_boost_minutes", 0) for p in attrs()["periods"]) == 60
    assert attrs()["target_minutes"] == 30 and not on
    added = await call(minutes=15, deadline=saved["deadline"])
    assert added["minutes"] == 75
    adjusted = await call("adjust_scheduled_boost", minutes=-30)
    assert adjusted["minutes"] == 45 and adjusted["deadline"] == saved["deadline"]
    with pytest.raises(ServiceValidationError):
        await call(minutes=15, within_hours=12)
    await hub.async_set_enabled(sid, False)
    assert attrs()["scheduled_boost"]["status"] == "paused" and not attrs()["periods"]
    await hub.async_set_enabled(sid, True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert attrs()["scheduled_boost"] == adjusted
    await entry.runtime_data.async_boost(sid, 20)
    assert attrs()["boost_until"] and attrs()["scheduled_boost"]["planned_minutes"] == 30
    assert await call("cancel_scheduled_boost") is None
    assert attrs()["boost_until"] and not attrs()["scheduled_boost"]


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"minutes": 0},
        {"minutes": 16},
        {"minutes": float("inf")},
        {"charge_pct": 90},
        {"minutes": 30, "charge_pct": 90},
        {"minutes": 30, "within_hours": 75},
        {"minutes": 30, "deadline": "2026-01-02T03:00:00"},
        {"minutes": 30, "deadline": NOW.isoformat()},
        {"minutes": 30, "within_hours": 2, "deadline": (NOW + timedelta(hours=1)).isoformat()},
    ],
)
async def test_invalid(hass, freezer, data):
    _, _, call, attrs, on = await setup(hass, freezer)
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await call(**data)
    assert not attrs()["scheduled_boost"] and not on


async def test_cap_and_expiry(hass, freezer):
    entry, sid, call, attrs, on = await setup(hass, freezer, price_cap=0.10, target_minutes=0)
    saved = await call(minutes=60, within_hours=1)
    assert saved["shortfall_minutes"] == 60 and saved["status"] == "partial"
    saved = await call(minutes=60, within_hours=1, replace=True, override_cap=True)
    assert saved["planned_minutes"] == 45 and saved["shortfall_minutes"] == 15
    assert not on
    freezer.move_to(NOW + timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["status"] == "expired"
    assert not attrs()["periods"]


async def test_meter_rollover(hass, freezer):
    def write(value):
        hass.states.async_set("sensor.done", str(value), {"unit_of_measurement": "min"})

    write(100)
    entry, _, call, attrs, on = await setup(
        hass, freezer, delivered_entity="sensor.done", target_minutes=0
    )
    await call(minutes=60, within_hours=12)
    write(115)
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 45
    freezer.move_to(NOW + timedelta(hours=10))
    write(30)
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 15
    write(45)
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["status"] == "complete"
    assert not attrs()["periods"]


async def test_tank_goal_and_stale_forecast(hass, freezer):
    entry, sid, call, attrs, on = await setup(
        hass, freezer, reserve_active=True, reserve_entity="sensor.tank"
    )
    target = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{sid}_target")
    hass.states.async_set("sensor.tank", "41", {"reserve_forecast": snapshot(NOW, target)})
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_charge_supported"]
    preview = await call(charge_pct=90, within_hours=12, preview=True)
    assert preview["baseline_pct"] < 90 <= preview["projected_pct"]
    assert not attrs()["scheduled_boost"] and not on
    saved = await call(charge_pct=90, within_hours=12)
    assert preview == saved and not on
    assert attrs()["reserve"]["deadline_pct"] == saved["projected_pct"]
    with pytest.raises(ServiceValidationError):
        await call("adjust_scheduled_boost", minutes=15)
    hass.states.async_set("sensor.tank", "unavailable")
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["status"] == "waiting"


async def test_quarter_pin_for_solar_only_load(hass, freezer):
    entry, sid, call, attrs, on = await setup(hass, freezer, target_minutes=0)
    saved = await call(minutes=15, within_hours=1)
    start = datetime.fromisoformat(saved["periods"][0]["start"])
    assert start > NOW and not on
    freezer.move_to(start)
    hass.states.async_set("switch.heater", "on")
    freezer.move_to(start + timedelta(minutes=9))
    await entry.runtime_data.async_refresh()
    assert (
        attrs()["periods"][0]["end"]
        == (start + timedelta(minutes=15)).astimezone(dt_util.DEFAULT_TIME_ZONE).isoformat()
    )
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 6
    freezer.move_to(start + timedelta(minutes=15))
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["status"] == "complete"
    assert not attrs()["periods"]


async def test_recorder_overlap_survives_reload(hass, freezer, monkeypatch):
    from types import SimpleNamespace

    import homeassistant.components.recorder as recorder
    from homeassistant.components.recorder import history

    entry, sid, call, attrs, on = await setup(
        hass, freezer, target_minutes=0, feedback_entity="sensor.power"
    )
    hass.states.async_set("sensor.power", "0", {"unit_of_measurement": "W"})
    await call(minutes=60, within_hours=24)

    def rows(hass, start, end, entity_id, **kw):
        # The relay stayed on while the thermostat stopped drawing.
        values = [(NOW - timedelta(minutes=1), "on")]
        if entity_id == "sensor.power":
            values = [(NOW - timedelta(minutes=1), "3000"), (NOW + timedelta(minutes=30), "0")]
        return {entity_id: [SimpleNamespace(state=v, last_changed=t) for t, v in values]}

    async def execute(fn):
        return fn()

    monkeypatch.setattr(history, "state_changes_during_period", rows)
    monkeypatch.setattr(
        recorder, "get_instance", lambda h: SimpleNamespace(async_add_executor_job=execute)
    )
    freezer.move_to(NOW + timedelta(hours=11))
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 30
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 30
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert attrs()["scheduled_boost"]["remaining_minutes"] == 30


async def test_no_prices_and_recovery(hass, freezer, no_startup_grace):
    entry, sid, call, attrs, on = await setup(hass, freezer, target_minutes=0)
    prices = hass.states.get("sensor.prices")
    hass.states.async_set("sensor.prices", "unavailable")
    hass.states.async_set("sensor.forecast", "unavailable")
    freezer.move_to(NOW + timedelta(minutes=30))
    await entry.runtime_data.async_refresh()
    saved = await call(minutes=30, within_hours=1)
    assert saved["status"] == "waiting" and not on
    hass.states.async_set("sensor.prices", "ok", prices.attributes)
    await entry.runtime_data.async_refresh()
    assert attrs()["scheduled_boost"]["planned_minutes"] == 30
    assert not on
