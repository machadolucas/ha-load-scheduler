"""When a new plan may replace the current one.

Two nearly equal options trade places with every small change of the input, and
the planned start jumps with them. The current plan stays unless the new one is
clearly better, but only as long as it does the same job.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import _pure_imports  # noqa: F401 -- registers the isolated pure-module namespace
import pytest

# isort: split

from _load_scheduler_unit import engine
from _load_scheduler_unit.engine import LoadParams, Period, ScheduleMode, Slot

START = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


def day(prices: dict[int, float], *, base: float = 0.20) -> list[Slot]:
    """24 h of quarters: ``prices`` by hour, ``base`` for the others."""
    return [
        Slot(at(q / 4), at(q / 4) + QUARTER, buy=prices.get(q // 4, base)) for q in range(24 * 4)
    ]


def params(now: float = 0.0, **changes) -> LoadParams:
    base = {
        "mode": ScheduleMode.NON_SEQUENTIAL,
        "target_minutes": 60.0,
        "window": (at(now), at(24)),
        "draw_kw": 3.0,
        "split_cost": 0.05,
    }
    return LoadParams(**{**base, **changes})


def replan(slots, wanted, current):
    return engine.keep_plan(current, engine.compute_plan(slots, wanted), slots, wanted)


def spans(periods) -> list[tuple[float, float]]:
    return [
        ((p.start - START).total_seconds() / 3600, (p.end - START).total_seconds() / 3600)
        for p in periods
    ]


LATER = [Period(at(4), at(5))]


def test_a_tiny_saving_does_not_move_the_start():
    # 3 kWh at 0.100 instead of 0.104: 1.2 cents.
    slots = day({2: 0.100, 4: 0.104})
    assert spans(engine.compute_plan(slots, params())) == [(2, 3)]
    assert spans(replan(slots, params(), LATER)) == [(4, 5)]


def test_a_real_saving_does():
    slots = day({2: 0.095, 4: 0.104})  # 2.7 cents
    assert spans(replan(slots, params(), LATER)) == [(2, 3)]


def test_a_small_load_goes_by_its_own_bill():
    """0.15 kW for an hour costs 1.5 cents: two cents would freeze its plan for good."""
    slots = day({2: 0.095, 4: 0.104})
    small = params(draw_kw=0.15)
    assert spans(replan(slots, small, LATER)) == [(2, 3)]


def test_a_load_without_a_known_draw_counts_as_one_kilowatt():
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, params(draw_kw=None), LATER)) == [(4, 5)]


def test_the_kept_plan_shows_the_current_prices():
    slots = day({2: 0.100, 4: 0.104})
    kept = replan(slots, params(), [Period(at(4), at(5), avg_cost=0.5)])
    assert kept[0].avg_cost == pytest.approx(0.104)


@pytest.mark.parametrize("target", [45.0, 75.0])
def test_a_changed_need_is_planned_afresh(target):
    slots = day({2: 0.100, 4: 0.104})
    planned = engine.compute_plan(slots, params(target_minutes=target))
    assert replan(slots, params(target_minutes=target), LATER) == planned


def test_the_floor_is_never_pushed_past_midnight():
    slots = day({2: 0.100, 4: 0.100})
    wanted = params(target_minutes=0.0, min_service_minutes=60.0, min_service_by=at(3.5))
    assert spans(replan(slots, wanted, LATER)) == [(2, 3)]


def test_the_price_limit_holds_for_the_kept_plan():
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, params(cap=0.102), LATER)) == [(2, 3)]


def test_hours_without_a_price_are_not_kept():
    slots = [s for s in day({2: 0.100, 4: 0.104}) if s.start != at(4.5)]
    assert spans(replan(slots, params(), LATER)) == [(2, 3)]


def test_a_run_in_progress_goes_on():
    """Without the rule the rest of the run would move for less than a cent."""
    slots = day({2: 0.104, 5: 0.100})
    running = params(now=2.5, target_minutes=30.0, running_minutes=30.0, split_cost=0.0)
    assert spans(engine.compute_plan(slots, running)) == [(5, 5.5)]
    assert spans(replan(slots, running, [Period(at(2), at(3))])) == [(2.5, 3)]


def test_the_quarter_in_progress_counts_whole():
    """Seven minutes into the run: eight are left of this quarter, 53 of the hour."""
    slots = day({2: 0.104, 5: 0.100})
    now = 2 + 7 / 60
    running = params(now=now, target_minutes=53.0, running_minutes=7.0)
    assert spans(replan(slots, running, [Period(at(2), at(3))])) == [(now, 3)]


def test_a_stopped_load_does_not_start_for_the_last_minutes_of_a_quarter():
    slots = day({2: 0.104, 5: 0.100})
    stopped = params(now=2 + 12 / 60, target_minutes=60.0)
    assert spans(replan(slots, stopped, [Period(at(2), at(3.25))])) == [(5, 6)]


@pytest.mark.parametrize("limit", ["min_run_minutes", "min_off_minutes"])
def test_loads_with_run_limits_are_always_planned_afresh(limit):
    """Their planner shapes whole runs; a cut one may no longer be legal."""
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, params(**{limit: 30.0}), LATER)) == [(2, 3)]


def test_nothing_to_keep():
    slots = day({2: 0.100})
    assert spans(replan(slots, params(), [])) == [(2, 3)]
    assert replan(slots, params(target_minutes=0.0), LATER) == []
    assert spans(replan(slots, params(now=6, target_minutes=60.0), LATER)) == [(6, 7)]


def cycle(now: float = 0.0, **changes) -> LoadParams:
    return params(now, mode=ScheduleMode.INFORMATIONAL, draw_kw=None, split_cost=0.0, **changes)


def test_a_suggested_cycle_stays_for_a_tiny_saving():
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, cycle(), LATER)) == [(4, 5)]
    assert spans(replan(day({2: 0.05, 4: 0.104}), cycle(), LATER)) == [(2, 3)]


def test_a_cycle_that_should_have_started_is_planned_afresh():
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, cycle(now=4.25), LATER)) == [(4.25, 5.25)]


def test_a_cycle_whose_relay_has_not_answered_yet_still_starts_now():
    """Dropping the plan in this very moment would switch the load on and off again."""
    slots = day({4: 0.104, 8: 0.100})
    moment = 4 + 2 / 3600
    waiting = params(moment, mode=ScheduleMode.SEQUENTIAL, split_cost=0.0)
    assert spans(engine.compute_plan(slots, waiting)) == [(8, 9)]
    [(begin, end)] = spans(replan(slots, waiting, LATER))
    assert begin == pytest.approx(moment)
    assert end - begin == pytest.approx(1.0)
    # Six minutes later something is wrong with it, and near the deadline it may not fit.
    late = params(4.1, mode=ScheduleMode.SEQUENTIAL, split_cost=0.0)
    assert spans(replan(slots, late, LATER)) == [(8, 9)]
    tight = params(moment, mode=ScheduleMode.SEQUENTIAL, window=(at(moment), at(5)))
    assert replan(slots, tight, LATER) == []


def test_a_kept_cycle_respects_the_pause_after_a_stop():
    """Somebody stopped a run a minute ago; the next one needs two hours of distance."""
    slots = day({5: 0.100, 7: 0.101})
    stopped = params(
        4.5,
        mode=ScheduleMode.SEQUENTIAL,
        runs_per_day=2,
        run_minutes=60.0,
        min_separation_minutes=120.0,
        stopped_minutes=1.0,
    )
    current = [Period(at(5), at(6))]
    assert spans(replan(slots, stopped, current)) == [(7, 8)]
    stopped.stopped_minutes = 100.0
    assert spans(replan(slots, stopped, current)) == [(5, 6)]

    # The same when the run that was stopped is the planned one, two minutes old.
    begun = replace(stopped, window=(at(5 + 2 / 60), at(24)), stopped_minutes=1.0)
    [(begin, _end)] = spans(replan(slots, begun, current))
    assert begin >= 5 + 2 / 60 + 119 / 60


def test_the_price_limit_holds_for_the_average_of_a_kept_cycle():
    prices = [0.05, 0.15, 0.0985, 0.30, 0.0985, 0.16, 0.05] + [0.30] * 5
    slots = [Slot(at(h), at(h + 1), buy=price) for h, price in enumerate(prices)]
    capped = params(mode=ScheduleMode.SEQUENTIAL, target_minutes=180.0, cap=0.10, draw_kw=1.0)
    assert spans(replan(slots, capped, [Period(at(4), at(7))])) == [(0, 3)]
    capped.cap = None
    assert spans(replan(slots, capped, [Period(at(4), at(7))])) == [(4, 7)]


def test_a_cycle_of_another_length_is_planned_afresh():
    slots = day({2: 0.100, 4: 0.104})
    assert spans(replan(slots, cycle(target_minutes=30.0), LATER)) == [(2, 2.5)]


def test_replans_with_noisy_prices_keep_the_start_and_cost_next_to_nothing():
    """One evening of replans while the forecast for two equal nights wavers."""
    moves_free = moves_kept = 0
    extra = 0.0
    kept: list[Period] = []
    free_before: list[Period] = []
    for step in range(200):
        wobble = 0.002 * ((step * 7919) % 11 - 5) / 5
        slots = day({2: 0.100 + wobble, 4: 0.100 - wobble})
        free = engine.compute_plan(slots, params())
        now_kept = engine.keep_plan(kept, free, slots, params())
        moves_free += bool(free_before) and spans(free) != spans(free_before)
        moves_kept += bool(kept) and spans(now_kept) != spans(kept)
        extra = max(
            extra,
            sum(p.estimated_cost(3.0) for p in now_kept) - sum(p.estimated_cost(3.0) for p in free),
        )
        kept, free_before = now_kept, free
    assert moves_free > 30
    assert moves_kept == 0
    assert extra <= engine.KEEP_PLAN_EUR
