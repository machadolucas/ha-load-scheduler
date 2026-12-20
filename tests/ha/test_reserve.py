"""One opt-in stored heat plan with price, feedback and service constraints."""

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
        "version": 2,
        "generated_at": now.isoformat(),
        "target_entity": target,
        "capacity_kwh": 22,
        "floor_pct": 35,
        "charge_pct": 41,
        "quality": "degraded",
        "showers": 2,
        "shower_kwh": 2.93,
        "anchor_age_hours": 108,
        "away": False,
        "occupied_at": None,
        "losses": [
            {"by": now.isoformat(), "kwh": 0},
            {"by": (now + timedelta(hours=72)).isoformat(), "kwh": 20.64},
        ],
    }


@pytest.mark.parametrize("active", [False, True])
async def test_one_plan_only_when_enabled(hass, active, freezer):
    # With a flat tariff, a fresh start is legitimate early in a quarter.
    # Test the emergency override with only five minutes left in this one.
    freezer.move_to(datetime(2026, 1, 1, 12, 10, tzinfo=UTC))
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

    assert attrs()["reserve"]["status"] == ("unavailable" if active else "disabled")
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
    assert "reserve_review" not in attrs()
    if not active:
        assert info["status"] == "disabled" and "projection" not in info
        assert attrs()["periods"] == baseline
        return
    assert info["mode"] == "unified" and info["status"] == "ok"
    assert info["after_showers_pct"] == 14.4
    assert info["projection"] and "periods" not in info
    assert hass.states.get(target).attributes["reserve_mode"] == "unified"
    assert not on
    publish(charge_pct=19)
    await hub.async_refresh()
    await hass.async_block_till_done()
    assert attrs()["reserve"]["status"] == "critical" and on
    publish(away=True)
    await hub.async_refresh()
    assert attrs()["reserve"]["status"] == "away"
    assert "reserve_mode" not in hass.states.get(target).attributes
    await hub.async_set_enabled(sid, False)
    assert attrs()["reserve"]["status"] == "disabled"
    await hub.async_boost(sid, 60)
    assert attrs()["boost_until"] and attrs()["periods"]


@pytest.mark.parametrize(
    "bad",
    [
        {"version": 1},
        {"target_entity": "number.other"},
        {"generated_at": "2020-01-01T00:00:00Z"},
        {"generated_at": "2025-01-01"},
        {"charge_pct": float("nan")},
        {"capacity_kwh": 0},
        {"losses": [{"by": "bad", "kwh": 1}] * 2},
        {"losses": []},
        {"showers": True},
        {"away": "false"},
        {"quality": "unknown"},
        {"occupied_at": "bad"},
    ],
)
def test_bad_forecast_never_applied(bad):
    now = datetime.now(UTC)
    assert reserve.parse({**snapshot(now), **bad}, "number.target", now) is None


@pytest.mark.parametrize(
    "overrides,valid",
    [
        ({}, True),
        ({"reserve_active": True}, True),
        ({"min_run_minutes": 15}, False),
        ({"draw_kw": 0}, False),
        ({"mode": "sequential"}, False),
        ({"coexist": True}, False),
        ({"comfort_pct": 20}, False),
        ({"full_pct": 25}, False),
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
        assert (
            result["errors"].get("comfort_pct") == "invalid_policy"
            if "comfort_pct" in overrides or "full_pct" in overrides
            else result["errors"]["reserve_entity"] == "invalid_reserve"
        )


NOW = datetime(2026, 1, 1, 20, tzinfo=UTC)
HOUR = timedelta(hours=1)


def solve(prices, *, charge=41, age=110, policy=None, boost=None, start=NOW, **options):
    f = reserve.parse(
        {**snapshot(start), "charge_pct": charge, "anchor_age_hours": age}, "number.target", start
    )
    slots = [
        engine.Slot(NOW + i * HOUR, NOW + (i + 1) * HOUR, price)
        for i, price in enumerate(prices)
        if price is not None
    ]
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL, 360, (start, start + 72 * HOUR), draw_kw=3, **options
    )
    return reserve.evaluate(f, slots, params, policy or reserve.Policy(), start, boost)


def test_two_price_troughs_and_one_balance():
    prices = [0.35] * 6 + [0.12] * 4 + [0.32] * 16 + [0.07] * 7 + [0.28] * 39
    plan, info = solve(prices)
    assert plan[0].start == NOW + 6 * HOUR
    assert 180 <= plan[0].minutes <= 240
    assert plan[1].start >= NOW + 26 * HOUR
    points = info["projection"]
    assert points[0]["charge_pct"] == 41 and len(points) == 289
    assert min(p["charge_pct"] for p in points) >= 30
    assert max(p["charge_pct"] for p in points[:133]) == 100
    assert info["ready_pct"] == 61.6
    # Dropping below comfort starts only a small initial recovery.
    plan, _ = solve(prices, charge=26)
    assert plan[0].start == NOW and plan[0].minutes <= 90


@pytest.mark.parametrize("prices", [[], [None, 0.1], [0.8]])
def test_emergency_ignores_cap_and_missing_tariffs(prices):
    plan, info = solve(prices, charge=19, cap=0.05)
    assert plan[0].start == NOW and info["status"] == "critical"
    assert (plan[0].avg_cost is None) == (not prices or prices[0] is None)


def test_running_quarter_and_boost_are_counted_once():
    prices = [0.6, 0.1, 0.1]
    end = NOW + HOUR / 4
    start = NOW + timedelta(minutes=13)
    plan, _ = solve(prices, start=start, charge=90, running_minutes=13, finish_quarter_until=end)
    assert plan[0].start == start and plan[0].end == end
    plan, info = solve(prices, charge=90, boost=NOW + HOUR / 2)
    assert plan[0].minutes == 30
    assert info["projection"][2]["charge_pct"] == 96.2


def test_daily_minimum_and_split_price():
    prices = [0.21, 0.22, 0.21, 0.03]
    args = dict(charge=80, min_service_minutes=120, min_service_by=NOW + 3 * HOUR, cap=0.01)
    plan, _ = solve(prices, **args)
    assert len(plan) == 1 and plan[0].minutes == 120 and plan[0].end <= NOW + 3 * HOUR
    plan, _ = solve(prices, policy=reserve.Policy(split_cost=0), **args)
    assert len(plan) == 2 and plan[0].start == NOW and plan[1].start == NOW + 2 * HOUR


def test_overdue_anchor_and_saturation():
    plan, info = solve([0.4, 0.4, 0.01, 0.01], charge=90, age=170)
    assert plan[0].start == NOW and max(p["charge_pct"] for p in info["projection"]) == 100
    assert plan[0].minutes <= 60


def test_minimum_survives_thermostat_saturation():
    plan, _ = solve(
        [0.35, 0.3, 0.2, 0.1], charge=100, min_service_minutes=45, min_service_by=NOW + HOUR
    )
    assert plan[0].end <= NOW + HOUR and plan[0].minutes == 45


def test_known_return_preheats_without_an_immediate_away_emergency():
    data = {
        **snapshot(NOW),
        "charge_pct": 18,
        "away": True,
        "occupied_at": (NOW + 6 * HOUR).isoformat(),
    }
    f = reserve.parse(data, "number.target", NOW)
    slots = [
        engine.Slot(NOW + i * HOUR, NOW + (i + 1) * HOUR, 0.08 if i in (3, 4, 5) else 0.35)
        for i in range(10)
    ]
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL, 0, (NOW, NOW + 10 * HOUR), draw_kw=3
    )
    plan, info = reserve.evaluate(f, slots, params, reserve.Policy(), NOW)
    assert plan[0].start == NOW + 3 * HOUR and info["status"] == "ok"
    assert info["projection"][24]["charge_pct"] >= 30


def test_legacy_target_is_not_added_to_tank_demand():
    plan, info = solve([0.3] * 6, charge=90)
    assert not plan and info["status"] == "ok"
    # Reduced preferred ceiling still allows the independent calibration.
    plan, info = solve([0.3] * 6, charge=90, age=166, policy=reserve.Policy(full_pct=80))
    assert plan[0].end <= NOW + 2 * HOUR
    assert max(p["charge_pct"] for p in info["projection"]) == 100


def test_precision_preserves_cheaper_overnight_path_near_full_tank():
    prices = (
        [0.25] * 3
        + [0.07] * 5
        + [0.25] * 8
        + [0.108]
        + [0.25] * 11
        + [0.102] * 4
        + [0.25] * 18
        + [0.085] * 5
        + [0.25] * 17
    )
    args = dict(charge=55, age=138)
    coarse, _ = solve(prices, policy=reserve.Policy(tank_steps_per_quarter=2), **args)
    fine, info = solve(prices, **args)
    assert any(p.start == NOW + 16 * HOUR for p in coarse)
    assert all(p.end <= NOW + 8 * HOUR or p.start >= NOW + 28 * HOUR for p in fine)
    assert max(p["charge_pct"] for p in info["projection"][:121]) == 100
    assert min(p["charge_pct"] for p in info["projection"]) >= 30
    assert sum(p.estimated_cost(3) for p in fine) < sum(p.estimated_cost(3) for p in coarse)


async def _tank_with_relay(hass, target, **settings):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("switch.heater", "off")
    entry = await _setup(
        hass,
        {
            "name": "Tank",
            "mode": "non_sequential",
            "target_minutes": target,
            "controlled_entity": "switch.heater",
            "draw_kw": 3,
            "horizon_hours": 48,
            "reserve_entity": "sensor.tank",
            "reserve_active": True,
            **settings,
        },
    )
    sid = next(iter(entry.subentries))
    number = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{sid}_target")
    hub = entry.runtime_data

    async def publish(charge):
        data = {**snapshot(dt_util.utcnow(), number), "charge_pct": charge}
        hass.states.async_set("sensor.tank", str(charge), {"reserve_forecast": data})
        await hub.async_refresh()
        await hass.async_block_till_done()

    return hub, sid, publish, on, off


@pytest.mark.parametrize("target", [0, 180])
async def test_real_clock_skew_does_not_cancel_running_reserve_quarter(
    hass, freezer, monkeypatch, target
):
    """The UTC clock advances between calls in production, unlike a frozen test clock."""
    from unittest.mock import Mock

    from custom_components.load_scheduler import coordinator

    freezer.move_to(NOW + timedelta(minutes=1))
    hub, sid, publish, on, off = await _tank_with_relay(hass, target)
    clock = Mock(wraps=dt_util)
    clock.now.side_effect = lambda: dt_util.now() - timedelta(microseconds=4)
    monkeypatch.setattr(coordinator, "dt_util", clock)

    await publish(19)
    assert on
    assert hub.data[sid].quarter_end == NOW + HOUR / 4
    hass.states.async_set("switch.heater", "on")
    await hass.async_block_till_done()
    off.clear()
    end = NOW + HOUR / 4
    freezer.tick(timedelta(minutes=2))
    await publish(99)
    assert not off
    assert hub.data[sid].quarter_end == end
    assert hub.data[sid].active_period(dt_util.utcnow()).end == end
    freezer.move_to(end + timedelta(milliseconds=1))
    await publish(99)
    assert len(off) == 1


def test_nearly_full_tank_defers_service_without_forgiving_it():
    # A saturated thermostat delivers no minutes. A small remainder must
    # not keep buying the cheapest quarter over and over after each replan.
    for minute in (0, 15, 30, 45, 60):
        start = NOW + timedelta(minutes=minute)
        plan, _ = solve(
            [0.10, 0.11, 0.19, 0.22],
            charge=99,
            age=1,
            start=start,
            min_service_minutes=12.7,
            min_service_by=NOW + 4 * HOUR,
        )
        assert plan and plan[0].start >= start + HOUR
        assert plan[0].end <= NOW + 4 * HOUR and plan[0].minutes >= 12.7
    start = NOW + timedelta(minutes=45)
    plan, _ = solve([0.10, 0.2, 0.3], start=start, charge=90, min_service_minutes=12.7)
    assert plan[0].start == start


def test_saturation_never_vetoes_last_service_slot_or_boost():
    end = NOW + HOUR / 4
    plan, _ = solve(
        [0.40, None, 0.10],
        charge=100,
        min_service_minutes=60,
        min_service_by=NOW + 2 * HOUR,
        cap=0.01,
    )
    assert plan[0].start == NOW and plan[0].end == NOW + HOUR
    plan, _ = solve([0.30, 0.1, 0.1], charge=100, min_service_minutes=15, boost=end)
    assert plan[0].start == NOW and plan[0].end == end


async def test_reserve_period_started_by_timer_is_protected(hass, freezer):
    """The first plan for a later start has no current-quarter marker."""
    freezer.move_to(NOW + timedelta(minutes=10))
    hass.states.async_set("sensor.done", "0", {"unit_of_measurement": "min"})
    hub, sid, publish, on, off = await _tank_with_relay(
        hass, 0, min_service_minutes=15, delivered_entity="sensor.done"
    )
    await publish(80)
    assert hub.data[sid].quarter_end is None
    selected = hub.data[sid].periods[0]
    assert selected.start > dt_util.utcnow()
    freezer.move_to(selected.start)
    on.clear()
    hub.actuator._unsub_boundary()
    hub.actuator._boundary_fired(selected.start)
    await hass.async_block_till_done()
    assert on
    hass.states.async_set("switch.heater", "on")
    await hass.async_block_till_done()
    off.clear()
    freezer.tick(timedelta(minutes=2))
    hass.states.async_set("sensor.done", "15", {"unit_of_measurement": "min"})
    await publish(99)
    assert not off
    assert hub.data[sid].quarter_end == selected.start + HOUR / 4
    freezer.move_to(selected.start + HOUR / 4)
    await publish(99)
    assert len(off) == 1
