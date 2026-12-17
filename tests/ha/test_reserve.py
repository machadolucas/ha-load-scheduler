"""A linked forecast is advisory until an explicit, per-load opt-in."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
from test_forecast_price import _setup

from custom_components.load_scheduler import engine, reserve
from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD


def snapshot(now, target="number.target"):
    return {
        "version": 1,
        "generated_at": now.isoformat(),
        "target_entity": target,
        "capacity_kwh": 22,
        "floor_pct": 35,
        "ready_pct": 67,
        "charge_pct": 41,
        "quality": "degraded",
        "showers": 2,
        "shower_kwh": 2.93,
        "anchor_age_hours": 108,
        "urgent": True,
        "away": False,
        "requirements": [
            {"by": (now + timedelta(hours=2.5)).isoformat(), "reason": "recovery", "kwh": 6},
            {"by": (now + timedelta(hours=11)).isoformat(), "reason": "calibration", "kwh": 15},
        ],
        "losses": [{"by": (now + timedelta(hours=24)).isoformat(), "kwh": 8}],
    }


@pytest.mark.parametrize("active", [False, True])
async def test_real_and_shadow_are_isolated(hass, active):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("switch.heater", "off")
    entry = await _setup(
        hass,
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 300,
            "controlled_entity": "switch.heater",
            "draw_kw": 3,
            "horizon_hours": 48,
            "reserve_entity": "sensor.tank",
            "reserve_active": active,
        },
    )
    sid = next(iter(entry.subentries))
    registry = er.async_get(hass)
    target = registry.async_get_entity_id("number", DOMAIN, f"{sid}_target")
    sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{sid}_schedule")

    def attrs():
        return hass.states.get(sensor).attributes

    assert attrs()["reserve"]["status"] == "unavailable"
    baseline = attrs()["periods"]
    hub = entry.runtime_data

    def publish(**changes):
        hass.states.async_set(
            "sensor.tank",
            "41",
            {"reserve_forecast": {**snapshot(dt_util.utcnow(), target), **changes}},
        )

    publish()
    await hub.async_refresh()
    await hass.async_block_till_done()
    info = attrs()["reserve"]
    assert info["mode"] == ("active" if active else "shadow")
    assert info["status"] == "ok"
    assert info["after_showers_pct"] == 14.4
    assert info["baseline_shortfall_minutes"] == 300
    assert info["extra_cost"] > 0
    assert info["periods"] != []
    assert bool(on) == active
    assert (attrs()["periods"] == baseline) != active
    assert attrs()["reserve_review"]["baseline_shortfall_minutes"] == 300
    assert "periods" not in attrs()["reserve_review"]
    publish(away=True, requirements=[], urgent=False)
    await hub.async_refresh()
    assert attrs()["reserve"]["status"] == "away"
    await hub.async_set_enabled(sid, False)
    assert attrs()["reserve"]["status"] == "disabled"
    await hub.async_boost(sid, 60)
    assert attrs()["boost_until"] and attrs()["periods"]


@pytest.mark.parametrize(
    "bad",
    [
        {"version": 2},
        {"target_entity": "number.other"},
        {"generated_at": "2020-01-01T00:00:00Z"},
        {"generated_at": "2025-01-01"},
        {"charge_pct": float("nan")},
        {"capacity_kwh": 0},
        {"requirements": [{"by": "bad", "kwh": 1}]},
        {"losses": []},
        {"showers": True},
        {"urgent": "false"},
        {"quality": "unknown"},
        {"requirements": []},
    ],
)
def test_bad_forecast_never_applied(bad):
    now = datetime.now(UTC)
    assert reserve.parse({**snapshot(now), **bad}, "number.target", now) is None


def test_recovery_no_tariffs_and_missed_deadline():
    now = datetime.now(UTC)
    data = snapshot(now)
    data["requirements"][0]["by"] = (now - timedelta(minutes=1)).isoformat()
    f = reserve.parse(data, "number.target", now)
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL, 0, (now, now + timedelta(hours=48)), draw_kw=3
    )
    plan, info = reserve.evaluate(f, [], params, [], now)
    assert plan[0].start == now and plan[0].minutes == 120
    assert info["shortfall_minutes"] == 120 and info["extra_cost"] is None
    assert info["status"] == "shortfall"


@pytest.mark.parametrize(
    "overrides,valid",
    [
        ({}, True),
        ({"reserve_active": True}, True),
        ({"min_run_minutes": 15}, False),
        ({"draw_kw": 0}, False),
        ({"mode": "sequential"}, False),
        ({"coexist": True}, False),
    ],
)
async def test_config(hass, overrides, valid):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"name": "Hub", "buy_price_entity": "sensor.prices"}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Storage",
            "mode": "non_sequential",
            "target_minutes": 120,
            "controlled_entity": "switch.heater",
            "draw_kw": 3,
            "reserve_entity": "sensor.tank",
            **overrides,
        },
    )
    if valid:
        assert result["data"]["reserve_active"] == overrides.get("reserve_active", False)
    else:
        assert result["errors"]["reserve_entity"] == "invalid_reserve"


def test_unpriced_recovery_is_only_counted_once():
    now = datetime.now(UTC)
    f = reserve.parse(snapshot(now), "number.target", now)
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL, 0, (now, now + timedelta(hours=48)), draw_kw=3
    )
    plan, info = reserve.evaluate(f, [], params, [], now)
    assert sum(p.minutes for p in plan) == 300
    assert plan[0].start == now and plan[0].minutes == 120
    assert info["shortfall_minutes"] == 0
    assert info["extra_cost"] is None
    existing = [engine.Period(now, now + timedelta(hours=3))]
    plan, info = reserve.evaluate(f, [], params, existing, now)
    assert sum(p.minutes for p in plan) == 300
    assert info["shortfall_minutes"] == 0


def test_published_prices_do_not_displace_current_recovery_during_gap():
    now = datetime.now(UTC)
    f = reserve.parse(snapshot(now), "number.target", now)
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL, 0, (now, now + timedelta(hours=48)), draw_kw=3
    )
    slots = [engine.Slot(now + timedelta(hours=1), now + timedelta(hours=3), 0.25)]
    plan, info = reserve.evaluate(f, slots, params, [], now)
    assert plan[0].start == now
    assert info["shortfall_minutes"] == 0
    assert info["extra_cost"] is None
