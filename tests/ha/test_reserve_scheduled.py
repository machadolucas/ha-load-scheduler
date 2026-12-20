"""Schedule extra stored heat without changing the relay's quarter boundaries."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.load_scheduler import engine, reserve

NOW = datetime(2026, 1, 1, 20, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def solve(
    prices, *, deadline, charge=50, start=NOW, loss=0, cap=None, running=False, policy=None, **goal
):
    end = NOW + 24 * QUARTER
    forecast = reserve.Forecast(
        start, charge, 20, 35, 0, 0, 1, "normal", False, None, ((start, 0), (end, loss))
    )
    slots = [
        engine.Slot(NOW + i * QUARTER, NOW + (i + 1) * QUARTER, price)
        for i, price in enumerate(prices)
        if price is not None
    ]
    params = engine.LoadParams(
        engine.ScheduleMode.NON_SEQUENTIAL,
        0,
        (start, end),
        draw_kw=4,
        cap=cap,
        running_minutes=5 if running else 0,
        finish_quarter_until=NOW + QUARTER if running else None,
    )
    return reserve.evaluate(
        forecast, slots, params, policy or reserve.Policy(), start, deadline=deadline, **goal
    )


def test_reports_baseline_at_partial_deadline():
    deadline = NOW + QUARTER + timedelta(minutes=5)
    prices = [0.2, 0.1, 0.2]
    base, ordinary = solve(prices, deadline=None, loss=3)
    plan, info = solve(prices, deadline=deadline, loss=3)
    assert plan == base
    assert info["deadline_pct"] == pytest.approx(49.167)
    assert info["deadline_baseline_pct"] == info["deadline_pct"]
    assert info["deadline_baseline_minutes"] == info["deadline_minutes"]
    assert "deadline_pct" not in ordinary


def test_charge_goal_can_use_full_quarter_crossing_deadline():
    deadline = NOW + 2 * QUARTER + timedelta(minutes=7, seconds=30)
    plan, info = solve(
        [0.6, 0.3, 0.1, 0.0],
        deadline=deadline,
        charge=97.5,
        charge_pct=100,
        policy=reserve.Policy(full_pct=90),
    )
    assert [(p.start, p.end) for p in plan] == [(NOW + 2 * QUARTER, NOW + 3 * QUARTER)]
    assert info["deadline_pct"] == 100
    assert info["deadline_minutes"] == 7.5
    assert info["deadline_shortfall_minutes"] == 0


def test_runtime_adds_least_cost_whole_quarters():
    deadline = NOW + 5 * QUARTER
    prices = [0.01, 0.3, 0.04, 0.06, 0.3, 0.0]
    plan, info = solve(prices, deadline=deadline, required_minutes=30)
    assert [(p.start, p.end) for p in plan] == [(NOW + 2 * QUARTER, NOW + 4 * QUARTER)]
    assert info["deadline_pct"] == 60
    assert info["deadline_minutes"] == 30
    assert info["deadline_baseline_minutes"] == 0
    assert info["deadline_baseline_pct"] == 50
    assert info["deadline_shortfall_minutes"] == 0


def test_cap_override_only_applies_before_deadline():
    prices = [0.01, 0.3, 0.1, 0.0, 0.1]
    deadline = NOW + 3 * QUARTER
    capped, info = solve(prices, deadline=deadline, cap=0.05, charge_pct=55)
    assert not capped
    assert info["deadline_pct"] == 50
    assert info["deadline_shortfall_minutes"] == 15
    override, info = solve(prices, deadline=deadline, cap=0.05, charge_pct=55, override_cap=True)
    assert override[0].start == NOW + 2 * QUARTER
    assert override[0].end == NOW + 4 * QUARTER
    assert info["deadline_pct"] == 55


def test_committed_current_quarter_and_running_remainder():
    deadline = NOW + QUARTER
    prices = [0.1, 0.3, 0.1]
    no_commitment, info = solve(prices, deadline=deadline, charge_pct=55)
    assert not no_commitment
    assert info["deadline_pct"] == 50
    committed, info = solve(prices, deadline=deadline, charge_pct=55, allow_current=True)
    assert committed[0].start == NOW and committed[0].end == deadline
    assert info["deadline_pct"] == 55
    start = NOW + timedelta(minutes=12)
    protected, info = solve(prices, start=start, deadline=deadline, charge_pct=55, running=True)
    assert protected[0].start == start and protected[0].end == deadline
    assert info["deadline_pct"] == 51


@pytest.mark.parametrize("prices", [[], [0.3, 0.1]])
def test_charge_requires_price_forecast_coverage(prices):
    plan, info = solve(prices, deadline=NOW + 3 * QUARTER, charge_pct=100)
    assert not plan
    assert info["deadline_pct"] is None


def test_runtime_stops_adding_heat_at_thermostat_capacity():
    deadline = NOW + 4 * QUARTER
    plan, info = solve([0.1] * 4, deadline=deadline, charge=97.5, required_minutes=45)
    assert sum(period.minutes for period in plan) == 15
    assert info["deadline_pct"] == 100
    assert info["deadline_minutes"] == 15
    full, info = solve([0.1] * 4, deadline=deadline, charge=100, required_minutes=45)
    assert not full
    assert info["deadline_pct"] == 100


def test_scheduled_goal_keeps_unpriced_emergency_recovery():
    deadline = NOW + 3 * QUARTER
    plan, info = solve([None, 0.9, 0.1], deadline=deadline, charge=19, cap=0.05, charge_pct=50)
    assert plan[0].start == NOW and plan[0].avg_cost is None
    assert info["status"] == "critical"
    assert info["deadline_shortfall_minutes"] > 0
