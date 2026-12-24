"""The tank planner keeps the next run for a tiny saving, and only then."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import _pure_imports  # noqa: F401 -- registers the isolated pure-module namespace
import pytest

# isort: split

from _load_scheduler_unit import reserve
from _load_scheduler_unit.engine import LoadParams, Period, ScheduleMode, Slot

NOW = datetime(2026, 1, 1, 20, tzinfo=UTC)
HOUR = timedelta(hours=1)
QUARTER = timedelta(minutes=15)


def forecast(start=NOW, charge=55.0, age=20.0, loss_kw=0.29) -> reserve.Forecast:
    ends = [start + h * HOUR for h in range(73)]
    data = {
        "version": 2,
        "generated_at": start.isoformat(),
        "target_entity": "number.target",
        "capacity_kwh": 22,
        "floor_pct": 35,
        "charge_pct": charge,
        "quality": "normal",
        "showers": 2,
        "shower_kwh": 2.93,
        "anchor_age_hours": age,
        "away": False,
        "occupied_at": None,
        "losses": [{"by": t.isoformat(), "kwh": round(h * loss_kw, 4)} for h, t in enumerate(ends)],
    }
    parsed = reserve.parse(data, "number.target", start)
    assert parsed is not None
    return parsed


def solve(prices, previous=None, *, start=NOW, policy=None, **options):
    changes = {k: options.pop(k) for k in ("charge", "age", "loss_kw") if k in options}
    slots = [Slot(NOW + i * HOUR, NOW + (i + 1) * HOUR, p) for i, p in enumerate(prices)]
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL, 0.0, (start, start + 72 * HOUR), draw_kw=3, **options
    )
    return reserve.evaluate(
        forecast(start, **changes),
        slots,
        params,
        policy or reserve.Policy(),
        start,
        previous=previous,
    )


def hours(periods) -> list[tuple[float, float]]:
    return [((p.start - NOW) / HOUR, (p.end - NOW) / HOUR) for p in periods]


# Two cheap nights hours apart within the same night, a third one a day later.
NIGHT = [0.30] * 6 + [0.080] * 2 + [0.30] + [0.080] * 2 + [0.30] * 17 + [0.07] * 5 + [0.30] * 39


def test_the_next_run_stays_for_a_tiny_saving():
    """With 75 % in the tank it hardly matters whether it heats at 2 or at 5."""
    dearer = NIGHT.copy()
    dearer[9] = dearer[10] = 0.0805
    free, _ = solve(dearer, charge=75)
    assert hours(free)[0] == (6.25, 8)
    previous = [Period(NOW + 9 * HOUR, NOW + 11 * HOUR), *free[1:]]
    kept, info = solve(dearer, previous, charge=75)
    assert hours(kept)[0] == (9, 11)
    assert info["status"] == "ok"
    # The projection belongs to the plan that is kept.
    heating = [p["at"] for p in info["projection"] if p["heating"]]
    assert heating[0] == (NOW + 9 * HOUR).isoformat()


def test_the_next_run_moves_for_a_real_saving():
    dearer = NIGHT.copy()
    dearer[9] = dearer[10] = 0.10
    previous = [Period(NOW + 9 * HOUR, NOW + 11 * HOUR)]
    assert hours(solve(dearer, previous, charge=75)[0])[0] == (6.25, 8)


def test_the_next_run_moves_when_waiting_would_use_up_the_shower_reserve():
    """The same prices at 55 %: three hours below the reserve are worth more than a cent."""
    previous = [Period(NOW + 9 * HOUR, NOW + 11 * HOUR)]
    assert hours(solve(NIGHT, previous, charge=55)[0])[0][0] == 6


def test_emergency_heat_never_waits_for_the_kept_plan():
    previous = [Period(NOW + 9 * HOUR, NOW + 11 * HOUR)]
    plan, info = solve(NIGHT, previous, charge=19)
    assert plan[0].start == NOW
    assert info["status"] == "critical"


def test_comfort_never_waits_for_the_kept_plan():
    """At 31 % the shower reserve runs out long before the planned run."""
    previous = [Period(NOW + 30 * HOUR, NOW + 32 * HOUR)]
    free, _ = solve(NIGHT, charge=31)
    kept, _ = solve(NIGHT, previous, charge=31)
    assert kept[0].start == free[0].start


def test_the_daily_service_is_not_pushed_past_midnight():
    midnight = NOW + 4 * HOUR
    previous = [Period(NOW + 6 * HOUR, NOW + 8 * HOUR)]
    plan, _ = solve(NIGHT, previous, min_service_minutes=45, min_service_by=midnight, charge=80)
    assert sum((min(p.end, midnight) - p.start) / HOUR for p in plan if p.start < midnight) >= 0.75


def test_the_price_limit_holds_for_the_kept_plan():
    dearer = NIGHT.copy()
    dearer[9] = dearer[10] = 0.0805
    previous = [Period(NOW + 9 * HOUR, NOW + 11 * HOUR)]
    assert hours(solve(dearer, previous, charge=75, cap=0.0802)[0])[0] == (6.25, 8)


def test_a_tank_that_filled_up_meanwhile_cuts_the_kept_run():
    previous = [Period(NOW, NOW + 4 * HOUR)]
    plan, info = solve([0.08] * 72, previous, charge=96, running_minutes=30)
    assert not plan or plan[0].end < NOW + 2 * HOUR
    assert max(p["charge_pct"] for p in info["projection"]) <= 100


def test_later_days_stay_free_to_change():
    dearer = NIGHT.copy()
    dearer[9] = dearer[10] = 0.0805
    previous = [
        Period(NOW + 9 * HOUR, NOW + 11 * HOUR),
        Period(NOW + 40 * HOUR, NOW + 43 * HOUR),
    ]
    kept, _ = solve(dearer, previous, charge=75)
    assert hours(kept)[:2] == [(9, 11), (30, 33)]


@pytest.mark.parametrize("empty", [None, []])
def test_without_a_previous_plan_the_best_one_counts(empty):
    assert hours(solve(NIGHT, empty)[0]) == hours(solve(NIGHT)[0])


def test_a_run_in_progress_is_not_cut_for_a_cent():
    """Halfway through, the rest of the run would otherwise move to the next trough."""
    prices = [0.0810] * 2 + [0.30] * 2 + [0.0800] * 3 + [0.30] * 65
    start = NOW + HOUR
    previous = [Period(NOW, NOW + 2 * HOUR)]
    args = {
        "start": start,
        "charge": 70.0,
        "running_minutes": 60,
        "policy": reserve.Policy(split_cost=0),
    }
    assert hours(solve(prices, **args)[0])[0][0] != 1
    assert hours(solve(prices, previous, **args)[0])[0][0] == 1


def test_the_kept_plan_gives_up_at_most_two_cents_and_rarely_moves():
    """Six hours of replans, a minute apart, while the reading of the tank wavers."""
    prices = [0.30] * 6 + [0.0800, 0.0803, 0.0806, 0.0800, 0.0804] + [0.30] * 61
    moves_free = moves_kept = 0
    kept = free = None
    for minute in range(0, 330, 5):
        start = NOW + timedelta(minutes=minute)
        charge = 55 - 1.32 * minute / 60 + 0.4 * ((minute * 7919) % 13 - 6) / 6
        new_free, _ = solve(prices, start=start, charge=charge, age=20 + minute / 60)
        new_kept, _ = solve(prices, kept, start=start, charge=charge, age=20 + minute / 60)
        if free and kept:
            moves_free += new_free[0].start != free[0].start
            moves_kept += new_kept[0].start != kept[0].start
        free, kept = new_free, new_kept
    assert moves_free >= 5
    assert moves_kept <= moves_free / 3
