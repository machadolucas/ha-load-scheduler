"""Unit tests for the pure scheduling engine.

The engine has no Home Assistant dependency, so it is loaded directly from its
file via importlib — importing the package would pull in ``__init__.py`` (and
thus Home Assistant). This keeps ``pytest`` runnable with nothing but stdlib.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

_ENGINE_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "load_scheduler"
    / "engine.py"
)
_spec = importlib.util.spec_from_file_location("ls_engine", _ENGINE_PATH)
engine = importlib.util.module_from_spec(_spec)
# Register before exec: dataclasses resolves the string annotations produced by
# ``from __future__ import annotations`` via ``sys.modules[cls.__module__]``.
sys.modules["ls_engine"] = engine
_spec.loader.exec_module(engine)

Slot = engine.Slot
LoadParams = engine.LoadParams
ScheduleMode = engine.ScheduleMode
RunSource = engine.RunSource


def make_slots(
    start: datetime,
    prices: list[float],
    *,
    slot_minutes: int = 15,
    sell: list[float] | None = None,
    excess: list[float] | None = None,
) -> list[Slot]:
    """Build a contiguous run of slots from ``prices`` (one per slot)."""
    slots: list[Slot] = []
    t = start
    for i, p in enumerate(prices):
        end = t + timedelta(minutes=slot_minutes)
        slots.append(
            Slot(
                start=t,
                end=end,
                buy=p,
                sell=None if sell is None else sell[i],
                excess_kwh=0.0 if excess is None else excess[i],
            )
        )
        t = end
    return slots


def full_window(slots: list[Slot]) -> tuple[datetime, datetime]:
    return (slots[0].start, slots[-1].end)


def total_minutes(periods) -> float:
    return sum(p.minutes for p in periods)


# --------------------------------------------------------------------------- #
# effective_cost
# --------------------------------------------------------------------------- #


def test_effective_cost_no_solar_returns_buy():
    s = Slot(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        buy=10,
        sell=2,
        excess_kwh=1,
    )
    assert engine.effective_cost(s, draw_kw=4, solar_enabled=False) == 10


def test_effective_cost_binary_when_no_draw():
    s = Slot(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        buy=10,
        sell=2,
        excess_kwh=1,
    )
    assert engine.effective_cost(s, draw_kw=None, solar_enabled=True) == 2


def test_effective_cost_full_coverage_is_sell():
    # 15 min @ 4 kW = 1 kWh load; 1 kWh excess => fully solar => sell price.
    s = Slot(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        buy=10,
        sell=2,
        excess_kwh=1.0,
    )
    assert engine.effective_cost(s, draw_kw=4, solar_enabled=True) == pytest.approx(2)


def test_effective_cost_partial_coverage_blends():
    # load 1 kWh, excess 0.5 kWh => half solar, half grid.
    s = Slot(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 15, tzinfo=UTC),
        buy=10,
        sell=2,
        excess_kwh=0.5,
    )
    assert engine.effective_cost(s, draw_kw=4, solar_enabled=True) == pytest.approx(6.0)


# --------------------------------------------------------------------------- #
# non-sequential
# --------------------------------------------------------------------------- #


def test_non_sequential_picks_cheapest_scattered():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 1, 3, 2])  # 4x15min
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=30, window=full_window(slots)
    )
    periods = engine.plan_non_sequential(slots, params)
    assert total_minutes(periods) == pytest.approx(30)
    # cheapest two slots are index 1 (price 1) and index 3 (price 2); not contiguous
    assert len(periods) == 2
    starts = sorted(p.start for p in periods)
    assert starts[0] == start + timedelta(minutes=15)
    assert starts[1] == start + timedelta(minutes=45)


def test_non_sequential_merges_contiguous():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=30, window=full_window(slots)
    )
    periods = engine.plan_non_sequential(slots, params)
    assert len(periods) == 1  # the two cheap slots are adjacent => merged
    assert periods[0].minutes == pytest.approx(30)


def test_non_sequential_fractional_target_is_whole_quarters_in_one_run():
    # 47.3 minutes is rounded up to four whole quarters; nothing is trimmed, so
    # the run stays one period on quarter-hour edges.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 1, 1, 1])  # first slot is the priciest
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=47.3, window=full_window(slots)
    )
    periods = engine.plan_non_sequential(slots, params)
    assert [(p.start, p.end) for p in periods] == [(start, slots[-1].end)]


def test_non_sequential_rounds_up_to_whole_quarters():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 2, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=20, window=full_window(slots)
    )
    periods = engine.plan_non_sequential(slots, params)
    assert [(p.start, p.end) for p in periods] == [(start, slots[1].end)]


@pytest.mark.parametrize(
    ("target", "expected"), [(2.6, 0), (4.9, 0), (5.0, 15), (17.6, 30), (47.6, 60)]
)
def test_non_sequential_leftover_below_the_deadband_buys_nothing(target, expected):
    # Delivered-today is measured to the second: a leftover of seconds or a few
    # minutes is noise, not need, and must not buy a whole quarter; anything
    # larger is rounded up to whole quarters.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 2, 3, 4, 5, 6])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=target, window=full_window(slots)
    )
    assert total_minutes(engine.plan_non_sequential(slots, params)) == pytest.approx(expected)


def test_hourly_feed_is_bought_in_quarters():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [9, 1, 9], slot_minutes=60)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=15, window=full_window(slots)
    )
    periods = engine.plan_non_sequential(slots, params)
    cheap = start + timedelta(hours=1)
    assert [(p.start, p.end) for p in periods] == [(cheap, cheap + timedelta(minutes=15))]


@pytest.mark.parametrize("cap", [None, 0.22])
def test_satisfied_run_does_not_roll_forward_after_late_wakeups(cap):
    # A sequence of real quarter prices. The relay has yet to confirm off.
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.19688, 0.21764, 0.23196, 0.23521, 0.26578, 0.22555])
    for slot in slots[1:]:
        for delay in (0, 0.001, 0.12, 2, 300):
            now = slot.start + timedelta(seconds=delay)
            params = LoadParams(
                mode=ScheduleMode.NON_SEQUENTIAL,
                target_minutes=0,
                window=(now, slots[-1].end),
                running_minutes=(now - start).total_seconds() / 60,
                finish_quarter_until=slots[0].end,
                cap=cap,
            )
            assert engine.compute_plan(slots, params) == []


@pytest.mark.parametrize("minimum", [0, 31.4])
def test_replan_finishes_the_selected_quarter_when_the_cheapest_set_shrinks(minimum):
    start = datetime(2026, 1, 1, 14, 30, tzinfo=UTC)
    slots = make_slots(start, [0.15, 0.19, 0.13, 0.12])
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        31.4,
        full_window(slots),
        min_service_minutes=minimum,
        cap=0.14 if minimum else None,
    )
    plan = engine.compute_plan(slots, params)
    now = start + timedelta(minutes=2.8)
    params.finish_quarter_until = engine.active_quarter_end(slots, plan, now)
    assert params.finish_quarter_until == slots[0].end
    params.window = (now, slots[-1].end)
    params.running_minutes = 2.8
    params.target_minutes = 28.8
    params.min_service_minutes = max(0, minimum - 2.6)
    # Both later quarters now cost less. A fresh start can wait, but a
    # scheduled run that already started must keep its original boundary.
    plan = engine.compute_plan(slots, params)
    assert (plan[0].start, plan[0].end) == (now, slots[0].end)
    assert all(p.start != slots[1].start for p in plan)
    params.running_minutes = 0
    assert engine.compute_plan(slots, params)[0].start == slots[2].start


def test_finish_does_not_inherit_the_end_of_a_merged_hour():
    start = datetime(2026, 1, 1, 0, 7, tzinfo=UTC)
    slots = make_slots(start, [0.1], slot_minutes=60)
    params = LoadParams(ScheduleMode.NON_SEQUENTIAL, 60, full_window(slots))
    periods = engine.compute_plan(slots, params)
    assert periods[0].minutes == 60
    now = start + timedelta(minutes=19)
    end = engine.active_quarter_end(slots, periods, now)
    assert end == start + timedelta(minutes=30)
    params.target_minutes = 2
    params.running_minutes = 19
    params.window = (now, slots[-1].end)
    params.finish_quarter_until = end
    assert engine.compute_plan(slots, params)[0].end == end
    params.window = (end + timedelta(milliseconds=1), slots[-1].end)
    assert engine.compute_plan(slots, params) == []


def test_fractional_floor_does_not_leave_a_hole_mid_run():
    # 2026-11-17: 0.16 min delivered left a 44.84-min floor before midnight. The
    # floor split the dearest quarter at 14.84 min and its 10-s remainder was
    # never bought: 23:15-23:29:50 + 23:30-00:00, two relay clicks.
    t0 = datetime(2026, 11, 17, 20, 0, tzinfo=UTC)  # 22:00 Helsinki
    # 22:00 … 23:00 dear, 23:15 0.0998, 23:30/23:45 0.0866, then cheap night.
    prices = [0.2] * 5 + [0.0998, 0.0866, 0.0866] + [0.084] * 20
    slots = make_slots(t0, prices)
    midnight = datetime(2026, 11, 17, 22, 0, tzinfo=UTC)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=284.84,
        min_service_minutes=44.84,
        min_service_by=midnight,
        window=(t0, slots[-1].end),
    )
    periods = engine.plan_non_sequential(slots, params)
    # 19 whole quarters in one run: the 23:15 quarter whole, then the night.
    assert [(p.start, p.end) for p in periods] == [
        (slots[5].start, slots[5].start + timedelta(minutes=19 * 15))
    ]
    for p in periods:
        for t in (p.start, p.end):
            assert t.second == 0 and t.minute % 15 == 0


def test_non_sequential_cap_limits_discretionary():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [10, 1, 8, 2])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        cap=5,
    )
    periods = engine.plan_non_sequential(slots, params)
    # Only the two slots <= cap (prices 1 and 2) qualify => 30 min, not 45.
    assert total_minutes(periods) == pytest.approx(30)


def test_price_ceiling_includes_exact_price_and_exempts_only_the_minimum():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.22001, 0.30, 0.22, 0.35, 0.38, 0.40])
    params = LoadParams(ScheduleMode.NON_SEQUENTIAL, 240, full_window(slots), cap=0.22)
    assert total_minutes(engine.compute_plan(slots, params)) == 15
    params.min_service_minutes = 60
    assert total_minutes(engine.compute_plan(slots, params)) == 60


def test_min_service_overrides_cap_even_at_zero_target():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # Two cheap adjacent slots, then an isolated above-cap slot (price 8) that
    # the guarantee must still pick because only 3 slots can satisfy 45 min.
    slots = make_slots(start, [1, 1, 20, 8, 20])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=0,  # user set 0 (e.g. summer)
        window=full_window(slots),
        cap=5,
        min_service_minutes=45,
    )
    periods = engine.plan_non_sequential(slots, params)
    # Guarantee forces 45 min including the isolated slot above the cap (8 > 5).
    assert total_minutes(periods) == pytest.approx(45)
    costs = [round(p.avg_cost, 3) for p in periods]
    assert any(c > 5 for c in costs)


def test_non_sequential_empty_when_zero_target_and_no_min_service():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 2, 3, 4])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=0, window=full_window(slots)
    )
    assert engine.plan_non_sequential(slots, params) == []


def test_non_sequential_window_filters_slots():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 1, 1])
    # Window only admits the last two slots.
    window = (start + timedelta(minutes=30), start + timedelta(minutes=60))
    params = LoadParams(mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=60, window=window)
    periods = engine.plan_non_sequential(slots, params)
    assert total_minutes(periods) == pytest.approx(30)  # only 30 min available
    assert periods[0].start >= start + timedelta(minutes=30)


# --------------------------------------------------------------------------- #
# sequential
# --------------------------------------------------------------------------- #


def test_sequential_finds_cheapest_block():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 1, 2, 3, 9, 1, 1])
    params = LoadParams(mode=ScheduleMode.SEQUENTIAL, target_minutes=30, window=full_window(slots))
    periods = engine.plan_sequential(slots, params)
    assert len(periods) == 1
    # cheapest 2-slot block is indices 5,6 (1+1) -> starts at minute 75
    assert periods[0].start == start + timedelta(minutes=75)
    assert periods[0].minutes == pytest.approx(30)


def test_sequential_multiple_runs_no_overlap():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 1, 2, 3, 9, 1, 1])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=30,
        window=full_window(slots),
        runs_per_day=2,
    )
    periods = engine.plan_sequential(slots, params)
    assert len(periods) == 2
    periods.sort(key=lambda p: p.start)
    # No overlap between the two runs.
    assert periods[0].end <= periods[1].start
    assert all(p.minutes == pytest.approx(30) for p in periods)


def test_sequential_separation_pushes_second_run_away():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 5, 5, 1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=30,
        window=full_window(slots),
        runs_per_day=2,
        min_separation_minutes=30,
    )
    periods = engine.plan_sequential(slots, params)
    assert len(periods) == 2
    periods.sort(key=lambda p: p.start)
    gap = (periods[1].start - periods[0].end).total_seconds() / 60.0
    assert gap >= 30 - 1e-6


def test_sequential_block_longer_than_window_returns_nothing():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 2])  # only 30 min available
    params = LoadParams(mode=ScheduleMode.SEQUENTIAL, target_minutes=60, window=full_window(slots))
    assert engine.plan_sequential(slots, params) == []


# --------------------------------------------------------------------------- #
# dispatch + informational
# --------------------------------------------------------------------------- #


def test_informational_uses_sequential_algorithm():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 1, 1, 9])
    seq = engine.compute_plan(
        slots,
        LoadParams(mode=ScheduleMode.SEQUENTIAL, target_minutes=30, window=full_window(slots)),
    )
    info = engine.compute_plan(
        slots,
        LoadParams(mode=ScheduleMode.INFORMATIONAL, target_minutes=30, window=full_window(slots)),
    )
    assert [(p.start, p.end) for p in seq] == [(p.start, p.end) for p in info]


# --------------------------------------------------------------------------- #
# solar sourcing
# --------------------------------------------------------------------------- #


def test_non_sequential_prefers_solar_and_labels_source():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # Slot 2 is grid-cheap (buy 1); slot 0 has solar excess making it cheapest.
    slots = make_slots(
        start,
        [3, 9, 1, 9],
        sell=[0.2, 0.2, 0.2, 0.2],
        excess=[2.0, 0.0, 0.0, 0.0],
    )
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=15,
        window=full_window(slots),
        solar_enabled=True,
        draw_kw=4,
    )
    periods = engine.plan_non_sequential(slots, params)
    assert len(periods) == 1
    # Solar slot (effective cost 0.2) beats the grid-cheap slot (1.0).
    assert periods[0].start == start
    assert periods[0].source == RunSource.SOLAR


# --------------------------------------------------------------------------- #
# min-run / min-off (compressor protection)
# --------------------------------------------------------------------------- #


def test_min_off_shapes_selection_instead_of_bridging():
    # Cheapest 3 slots are 0, 1, 3 (price 1), but slot 3 sits within min_off of
    # the first run. Bridging the gap afterwards used to run the load through the
    # unpriced 9 at slot 2 for 60 minutes; the selection now keeps the run legal
    # itself — one 45-min run — and prices every minute of it.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 1, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        min_off_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert len(periods) == 1
    assert periods[0].minutes == pytest.approx(45)
    assert periods[0].avg_cost == pytest.approx((1 + 1 + 9) / 3)


def test_min_run_drops_short_fragment():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 9, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=15,
        window=full_window(slots),
        min_run_minutes=30,
    )
    # The only run (15 min) is shorter than min_run, so nothing is scheduled.
    assert engine.compute_plan(slots, params) == []


# --------------------------------------------------------------------------- #
# window clipping
# --------------------------------------------------------------------------- #


def test_partly_elapsed_slot_is_clipped_to_the_window():
    # The window opens 10 min into the first 15-min slot: a running load may use
    # its last 5 minutes (they extend the run), then tops up from the next slot.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=20,
        window=(start + timedelta(minutes=10), slots[-1].end),
        running_minutes=10,
    )
    periods = engine.plan_non_sequential(slots, params)
    assert [(p.start, p.end) for p in periods] == [(start + timedelta(minutes=10), slots[1].end)]


def test_stopped_load_does_not_start_in_the_clipped_quarter():
    # Off at 00:10: starting now would be a 5-minute run unless the next quarter
    # is bought too; the plan starts on the next quarter boundary instead.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 9, 1, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=15,
        window=(start + timedelta(minutes=10), slots[-1].end),
    )
    periods = engine.plan_non_sequential(slots, params)
    assert [(p.start, p.end) for p in periods] == [(slots[2].start, slots[2].end)]


def test_slot_overrunning_the_window_is_clipped_at_the_deadline():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [9, 1], slot_minutes=60)
    deadline = start + timedelta(minutes=90)  # halfway through the cheap slot
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL, target_minutes=60, window=(start, deadline)
    )
    periods = engine.plan_non_sequential(slots, params)
    assert max(p.end for p in periods) <= deadline
    assert total_minutes(periods) == pytest.approx(60)


def test_clipping_preserves_the_solar_blend():
    # excess_kwh scales with the clipped span, so the covered fraction — and
    # therefore the effective price — is the same as for the whole slot.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [10], slot_minutes=60, sell=[2.0], excess=[4.0])
    whole = engine.effective_cost(slots[0], draw_kw=4, solar_enabled=True)
    clipped = engine._window_slots(slots, (start + timedelta(minutes=30), slots[0].end))
    assert clipped[0].minutes == pytest.approx(30)
    assert engine.effective_cost(clipped[0], draw_kw=4, solar_enabled=True) == pytest.approx(whole)


# --------------------------------------------------------------------------- #
# mixed slot resolutions (15-min day-ahead + hourly predictor forecast)
# --------------------------------------------------------------------------- #


def mixed_slots() -> list[Slot]:
    """Four 15-min slots at 10, then four hourly slots at 1 (the cheap region)."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    quarter = make_slots(start, [10, 10, 10, 10])
    hourly = make_slots(quarter[-1].end, [1, 1, 1, 1], slot_minutes=60)
    return quarter + hourly


def test_sequential_block_sized_in_minutes_not_slots():
    slots = mixed_slots()
    params = LoadParams(mode=ScheduleMode.SEQUENTIAL, target_minutes=120, window=full_window(slots))
    periods = engine.plan_sequential(slots, params)
    assert len(periods) == 1
    assert periods[0].minutes == pytest.approx(120)
    # Two hours of the cheap hourly region, not "120 min = 8 quarter-hours".
    assert periods[0].start == slots[4].start


def test_sequential_weights_block_cost_by_minutes():
    # An unweighted per-slot sum would rate the 4x15-min region (4 x 10 = 40)
    # against the 2 hourly slots (2 x 11 = 22) and wrongly prefer the hourly one;
    # per kWh the quarter-hours are cheaper for the same 60 minutes.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    quarter = make_slots(start, [10, 10, 10, 10])
    hourly = make_slots(quarter[-1].end, [11, 11], slot_minutes=60)
    slots = quarter + hourly
    params = LoadParams(mode=ScheduleMode.SEQUENTIAL, target_minutes=60, window=full_window(slots))
    periods = engine.plan_sequential(slots, params)
    assert periods[0].start == start
    assert periods[0].minutes == pytest.approx(60)


# --------------------------------------------------------------------------- #
# min-run aware selection
# --------------------------------------------------------------------------- #


def test_min_run_keeps_the_minutes_instead_of_dropping_a_fragment():
    # Cheap slots at 0-1 and an isolated one at 5. Slot-at-a-time selection would
    # pick all three and then delete the lone 15-min run, delivering only 30 of
    # the 45 minutes. Run-unit selection buys one contiguous 45-min run instead.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 2, 9, 9, 1, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        min_run_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert len(periods) == 1
    assert periods[0].minutes == pytest.approx(45)
    assert periods[0].start == start
    assert total_minutes(periods) == pytest.approx(45)


def test_min_run_splits_into_whole_runs_and_honours_min_off():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9, 1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        min_run_minutes=30,
        min_off_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert total_minutes(periods) == pytest.approx(60)
    assert all(p.minutes >= 30 - 1e-6 for p in periods)
    periods.sort(key=lambda p: p.start)
    for a, b in zip(periods, periods[1:], strict=False):
        assert (b.start - a.end).total_seconds() / 60.0 >= 30 - 1e-6


def test_min_service_may_overshoot_to_reach_a_legal_run_length():
    # Target is smaller than min_run, but the anti-starvation floor still has to
    # be delivered, so it is rounded up to one legal run rather than skipped.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 2, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=15,
        window=full_window(slots),
        min_service_minutes=15,
        min_run_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert total_minutes(periods) == pytest.approx(30)
    assert periods[0].start == start


# --------------------------------------------------------------------------- #
# min-service is held to the accounting day
# --------------------------------------------------------------------------- #


def test_min_service_prefers_slots_before_its_deadline():
    # The cheapest slots are after midnight, but delivered-today resets there, so
    # the guaranteed minutes must land before it; discretionary ones need not.
    start = datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 6, 9, 9, 1, 1, 1, 1])  # midnight after slot 3
    midnight = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        min_service_minutes=30,
        min_service_by=midnight,
    )
    periods = engine.plan_non_sequential(slots, params)
    assert total_minutes(periods) == pytest.approx(60)
    before = sum(
        (min(p.end, midnight) - p.start).total_seconds() / 60.0
        for p in periods
        if p.start < midnight
    )
    assert before == pytest.approx(30)  # exactly the floor, taken from the two cheapest
    assert periods[0].start == start  # the 5 and 6, i.e. cheapest before midnight


def test_min_service_falls_back_past_its_deadline_rather_than_going_unmet():
    # Only 15 min of the accounting day is left: the floor takes what it can
    # before midnight and the rest afterwards, still cap-exempt.
    start = datetime(2026, 1, 1, 23, 45, tzinfo=UTC)
    slots = make_slots(start, [9, 9, 9, 9])
    midnight = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=0,
        window=full_window(slots),
        min_service_minutes=30,
        min_service_by=midnight,
        cap=1.0,  # everything is above cap; the floor ignores it
    )
    periods = engine.plan_non_sequential(slots, params)
    assert total_minutes(periods) == pytest.approx(30)
    assert periods[0].start == start


def test_no_min_service_deadline_leaves_the_floor_free():
    start = datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    slots = make_slots(start, [5, 6, 9, 9, 1, 1, 1, 1])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        min_service_minutes=30,
    )
    periods = engine.plan_non_sequential(slots, params)
    # Unconstrained, all 60 minutes come from the cheap post-midnight run.
    assert total_minutes(periods) == pytest.approx(60)
    assert periods[0].start == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# regressions: in-progress runs, partial slots, min_off, multi-run, caps
# --------------------------------------------------------------------------- #


def _two_cheap_windows() -> list[Slot]:
    """00:00-06:00 in 15-min slots: 0.1 at 00:00-00:30 and 03:00-03:30, 0.2 at 05-06."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    prices = [1.0] * 24
    for i in (0, 1, 12, 13):
        prices[i] = 0.1
    for i in range(20, 24):
        prices[i] = 0.2
    return make_slots(start, prices)


def test_replan_mid_run_continues_the_run_to_min_run():
    slots = _two_cheap_windows()
    start = slots[0].start
    base = dict(mode=ScheduleMode.NON_SEQUENTIAL, min_run_minutes=30)
    fresh = engine.compute_plan(
        slots, LoadParams(target_minutes=60, window=full_window(slots), **base)
    )
    assert [(p.start.hour, p.start.minute, p.minutes) for p in fresh] == [(0, 0, 30), (3, 0, 30)]
    # Two minutes in: 58 left. Re-optimising that as one fresh block moved it to
    # 05:00-05:58 and switched the running load off after two minutes.
    now = start + timedelta(minutes=2)
    replan = engine.compute_plan(
        slots,
        LoadParams(target_minutes=58, window=(now, slots[-1].end), running_minutes=2, **base),
    )
    assert replan[0].start == now
    assert replan[0].end == start + timedelta(minutes=30)  # the run reaches min_run
    assert replan[1].start == start + timedelta(hours=3)
    assert total_minutes(replan) == pytest.approx(58)


def test_running_load_may_glue_a_tail_shorter_than_min_run():
    # 10 minutes left, below min_run: standalone it is illegal (nothing planned),
    # but the load is already on, so extending the current run is fine.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [0.5] * 8)
    base = dict(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=10,
        window=full_window(slots),
        min_run_minutes=30,
    )
    assert engine.compute_plan(slots, LoadParams(**base)) == []
    periods = engine.compute_plan(slots, LoadParams(**base, running_minutes=30))
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(10))]


def test_running_load_is_pinned_to_min_run_even_past_the_target():
    # 5 minutes left but the run is only 10 minutes old: it keeps going to
    # min_run (overshooting by at most min_run - running), cap or not.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [5.0, 5.0, 0.1, 0.1])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=5,
        window=full_window(slots),
        min_run_minutes=30,
        cap=1.0,
        running_minutes=10,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(20))]


def test_safety_net_keeps_the_continuation_of_a_running_load():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    stub = [engine.Period(start, start + timedelta(minutes=10))]
    assert engine.enforce_min_run_off(stub, 30, 0) == []
    kept = engine.enforce_min_run_off(stub, 30, 0, running_minutes=25, window_start=start)
    assert len(kept) == 1


def test_min_run_not_a_multiple_of_the_slot_keeps_the_remainder():
    # Hourly slots, min_run 30: marking a whole hour spent after a 30-min run
    # split the cheap stretch into three half-hours plus an expensive one.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [9, 9, 1, 1, 1, 9, 9], slot_minutes=60)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=120,
        window=full_window(slots),
        min_run_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [
        (start + timedelta(hours=2), pytest.approx(120))
    ]
    assert periods[0].avg_cost == pytest.approx(1)


def test_min_run_20_on_quarter_hours_runs_continuously():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1] * 8)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        min_run_minutes=20,
    )
    periods = engine.compute_plan(slots, params)
    assert len(periods) == 1  # not 20 on / 10 off
    assert periods[0].minutes == pytest.approx(60)


def test_partly_used_slot_remainder_is_still_buyable():
    # Only 40 minutes exist (15 + 15 + 10); target 40, min_run 20 used to get 20.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 1])
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=40,
        window=(start, start + timedelta(minutes=40)),
        min_run_minutes=20,
    )
    assert total_minutes(engine.compute_plan(slots, params)) == pytest.approx(40)


def test_min_off_alone_skips_expensive_gaps_instead_of_bridging():
    # Alternating cheap/expensive quarter-hours. Post-hoc bridging produced one
    # 105-minute period whose avg_cost ignored 45 bridged minutes at 0.5.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [0.1, 0.5] * 8)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        min_off_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert total_minutes(periods) == pytest.approx(60)
    assert all(p.avg_cost == pytest.approx(0.1) for p in periods)
    for a, b in zip(periods, periods[1:], strict=False):
        assert (b.start - a.end).total_seconds() / 60.0 >= 30 - 1e-6


def test_safety_net_prices_the_bridged_gap():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    m = lambda n: start + timedelta(minutes=n)  # noqa: E731
    periods = [engine.Period(m(0), m(15), avg_cost=0.1), engine.Period(m(30), m(45), avg_cost=0.1)]
    out = engine.enforce_min_run_off(periods, 0, 30, gap_cost=lambda a, b: (0.5 * 15, 15.0))
    assert len(out) == 1
    assert out[0].avg_cost == pytest.approx((1.5 + 1.5 + 7.5) / 45)


def test_min_off_alone_still_hits_the_exact_target():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1] * 8, slot_minutes=60)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        min_off_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(45))]


def test_multi_run_sequential_splits_the_remaining_total():
    # 2 x 30 with 10 delivered: 50 left = a 20-min remainder + one whole run.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9, 2, 2, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=50,
        run_minutes=30,
        runs_per_day=2,
        window=full_window(slots),
    )
    periods = engine.compute_plan(slots, params)
    assert sorted(p.minutes for p in periods) == [pytest.approx(20), pytest.approx(30)]
    assert periods[0].start == start  # the whole run takes the cheapest block


def test_multi_run_sequential_after_one_run_still_plans_the_second():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=30,  # 60 total - 30 delivered
        run_minutes=30,
        runs_per_day=2,
        window=full_window(slots),
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(30))]


def test_running_sequential_cycle_continues_in_place():
    # The cheapest block is later, but a cycle in progress can't move there.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [9, 9, 1, 1])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=20,  # 30-min cycle, 10 already run
        run_minutes=30,
        window=full_window(slots),
        running_minutes=10,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(20))]


def test_sequential_respects_the_cap():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0, 1.0])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL, target_minutes=30, window=full_window(slots), cap=0.1
    )
    assert engine.compute_plan(slots, params) == []


def test_sequential_mid_slot_start_is_opt_in():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.30, 0.02])
    params = LoadParams(ScheduleMode.SEQUENTIAL, 20, full_window(slots), cap=0.10)

    assert engine.compute_plan(slots, params) == []

    params.allow_mid_slot_start = True
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.end, p.avg_cost) for p in periods] == [
        (start + timedelta(minutes=10), slots[-1].end, pytest.approx(0.09)),
    ]


def test_sequential_mid_slot_start_can_end_at_a_clipped_deadline():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.30, 0.02])
    deadline = start + timedelta(minutes=25)
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        20,
        (start, deadline),
        cap=0.18,
        allowed_starts=frozenset(s.start for s in slots),
        allow_mid_slot_start=True,
    )

    assert [(p.start, p.end) for p in engine.compute_plan(slots, params)] == [
        (start + timedelta(minutes=5), deadline)
    ]


def test_sequential_pricing_cuts_do_not_enable_additional_default_starts():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    # The half-hourly tariff was split at 15-minute solar boundaries.
    slots = make_slots(start, [0.30, 0.02, 0.30, 0.02])
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        15,
        full_window(slots),
        cap=0.10,
        allowed_starts=frozenset((slots[0].start, slots[2].start)),
    )

    assert engine.compute_plan(slots, params) == []

    # Opening the window mid-tariff remains a legal start.
    params.window = slots[1].start, slots[-1].end
    assert [(p.start, p.end) for p in engine.compute_plan(slots, params)] == [
        (slots[1].start, slots[1].end)
    ]


def test_sequential_maximises_cycle_count_before_price():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.40, 0.0, 0.0, 0.20, 0.20])
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        60,
        full_window(slots),
        cap=0.30,
        run_minutes=30,
        runs_per_day=2,
        min_separation_minutes=15,
    )

    # The free middle block leaves no space for a second run.
    assert [(p.start, p.end) for p in engine.compute_plan(slots, params)] == [
        (slots[0].start, slots[1].end),
        (slots[3].start, slots[4].end),
    ]


def test_sequential_can_restart_at_both_guard_boundaries_inside_a_tariff():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.05, 0.05], slot_minutes=60)
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        34,
        full_window(slots),
        cap=0.10,
        run_minutes=17,
        runs_per_day=2,
        min_off_minutes=13,
        stopped_minutes=3,
        allowed_starts=frozenset(s.start for s in slots),
    )
    periods = engine.compute_plan(slots, params)

    assert [(p.start, p.end) for p in periods] == [
        (start + timedelta(minutes=10), start + timedelta(minutes=27)),
        (start + timedelta(minutes=40), start + timedelta(minutes=57)),
    ]


def test_sequential_prefers_today_even_when_a_cheaper_cycle_is_under_cap_tomorrow():
    start = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)
    slots = make_slots(start, [0.30, 0.30, 0.01, 0.01])
    midnight = slots[1].end
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        30,
        full_window(slots),
        cap=0.35,
        min_service_minutes=30,
        min_service_by=midnight,
    )

    assert [(p.start, p.end) for p in engine.compute_plan(slots, params)] == [(start, midnight)]


@pytest.mark.parametrize(("tail", "expected"), [(0.08, 30), (0.12, 15)])
def test_sequential_exempts_only_floor_when_the_full_cycle_cannot_meet_cap(tail, expected):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.40, tail])
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        30,
        full_window(slots),
        cap=0.10,
        min_service_minutes=15,
    )

    assert total_minutes(engine.compute_plan(slots, params)) == pytest.approx(expected)


def test_sequential_full_forecast_fits_ten_cycles_with_separation_and_floor():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [0.05 + (i % 31) / 1000 for i in range(3 * 96)])
    params = LoadParams(
        ScheduleMode.SEQUENTIAL,
        503.5,
        full_window(slots),
        cap=0.10,
        run_minutes=51.6,
        runs_per_day=10,
        min_separation_minutes=11.2,
        allow_mid_slot_start=True,
        min_service_minutes=285,
        min_service_by=start + timedelta(days=1),
    )
    periods = engine.compute_plan(slots, params)

    assert len(periods) == 10
    assert total_minutes(periods) == pytest.approx(503.5)
    assert all(
        following.start - previous.end >= timedelta(minutes=11.2)
        for previous, following in zip(periods, periods[1:], strict=False)
    )


def test_sequential_floor_is_cap_exempt_but_only_the_floor():
    # No cap-compliant 30-min block: only the 15-min floor runs, and before the
    # accounting-day boundary even though the post-midnight slots are cheaper.
    start = datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    midnight = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [2.0, 2.0, 2.0, 2.0, 1.0, 1.0])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=30,
        window=full_window(slots),
        cap=0.1,
        min_service_minutes=15,
        min_service_by=midnight,
    )
    periods = engine.compute_plan(slots, params)
    assert [p.minutes for p in periods] == [pytest.approx(15)]
    assert periods[0].end <= midnight


def test_sequential_block_below_min_run_is_rounded_up():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1, 1, 9, 9])
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=10,
        window=full_window(slots),
        min_run_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(30))]


def test_small_floor_does_not_exempt_the_whole_slot_from_the_cap():
    # One expensive hourly slot: the 5-min floor runs, the other 40 minutes of
    # the 45 target are discretionary and above the cap.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0], slot_minutes=60)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        cap=0.1,
        min_service_minutes=5,
    )
    periods = engine.compute_plan(slots, params)
    # Rounded up to one quarter: the exemption overshoots by under a quarter,
    # never by the rest of the hour.
    assert total_minutes(periods) == pytest.approx(15)


def test_floor_split_remainder_is_still_used_when_under_cap():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [0.05], slot_minutes=60)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        cap=0.1,
        min_service_minutes=5,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(45))]


def test_min_run_floor_only_exempts_one_legal_run():
    # min_run 30, floor 5, target 45 in one expensive stretch: the floor rounds
    # up to one 30-min run; the remaining 15 are discretionary and above cap.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0] * 4)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=45,
        window=full_window(slots),
        cap=0.1,
        min_service_minutes=5,
        min_run_minutes=30,
    )
    assert total_minutes(engine.compute_plan(slots, params)) == pytest.approx(30)


def test_sequential_floor_fallback_is_rounded_up_to_min_run():
    # Every price is above the cap: the 5-min floor falls back uncapped, but a
    # 5-min block would only be dropped by the min_run safety net.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0] * 8)
    params = LoadParams(
        mode=ScheduleMode.SEQUENTIAL,
        target_minutes=60,
        window=full_window(slots),
        cap=0.1,
        min_service_minutes=5,
        min_run_minutes=30,
    )
    periods = engine.compute_plan(slots, params)
    assert [p.minutes for p in periods] == [pytest.approx(30)]


def _seq_replan_at_2(prices, *, target, floor=0.0, cap=None):
    """First plan, then the replan two minutes in (delivered 2, running 2)."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, prices)
    base = dict(mode=ScheduleMode.SEQUENTIAL, run_minutes=target, min_run_minutes=30, cap=cap)
    first = engine.compute_plan(
        slots,
        LoadParams(
            target_minutes=target, min_service_minutes=floor, window=full_window(slots), **base
        ),
    )
    now = start + timedelta(minutes=2)
    replan = engine.compute_plan(
        slots,
        LoadParams(
            target_minutes=max(0.0, target - 2),
            min_service_minutes=max(0.0, floor - 2),
            window=(now, slots[-1].end),
            running_minutes=2,
            **base,
        ),
    )
    return start, first, replan


@pytest.mark.parametrize(
    ("target", "floor", "cap"),
    [(10, 0, None), (0, 5, None), (60, 5, 0.1)],
    ids=["small_target_rounded_up", "floor_only", "floor_fallback_above_cap"],
)
def test_sequential_replan_keeps_the_committed_min_run_and_nothing_more(target, floor, cap):
    # Each first plan is one 30-min run (min_run round-up / uncapped floor
    # fallback). The replan at minute 2 used to size the pin from the target:
    # cut to minute 10, dropped entirely, or stretched to 60 above the cap.
    start, first, replan = _seq_replan_at_2([1.0] * 8, target=target, floor=floor, cap=cap)
    assert [(p.start, p.minutes) for p in first] == [(start, pytest.approx(30))]
    assert [(p.start, p.end) for p in replan] == [
        (start + timedelta(minutes=2), start + timedelta(minutes=30))
    ]


def test_sequential_continuation_past_min_run_is_cap_checked():
    # Under the cap the cycle runs on to its full length.
    start, _, replan = _seq_replan_at_2([0.2] * 8, target=60, cap=0.5)
    assert [(p.start, p.end) for p in replan] == [
        (start + timedelta(minutes=2), start + timedelta(minutes=60))
    ]


def test_non_sequential_min_run_holds_with_nothing_left_to_deliver():
    # Target and floor both met (e.g. a divert run): still protected to min_run.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0] * 4)
    params = LoadParams(
        mode=ScheduleMode.NON_SEQUENTIAL,
        target_minutes=0,
        window=full_window(slots),
        min_run_minutes=30,
        cap=0.1,
        running_minutes=5,
    )
    periods = engine.compute_plan(slots, params)
    assert [(p.start, p.minutes) for p in periods] == [(start, pytest.approx(25))]


@pytest.mark.parametrize("mode", [ScheduleMode.NON_SEQUENTIAL, ScheduleMode.SEQUENTIAL])
def test_restart_is_offered_mid_slot_when_the_off_time_expires(mode):
    # One hourly slot, just stopped, min_off 10: minutes 10-40 are legal, but
    # starts were only tried on slot boundaries so nothing was planned.
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slots = make_slots(start, [1.0], slot_minutes=60)
    params = LoadParams(
        mode=mode,
        target_minutes=30,
        window=full_window(slots),
        min_off_minutes=10,
        stopped_minutes=0.0,
    )
    periods = engine.compute_plan(slots, params)
    assert len(periods) == 1
    assert periods[0].minutes == pytest.approx(30)
    assert (periods[0].start - start).total_seconds() / 60.0 == pytest.approx(10, abs=0.01)
    # None — no observed stop — means no guard at all.
    free = engine.compute_plan(slots, LoadParams(**{**params.__dict__, "stopped_minutes": None}))
    assert free[0].start == start


# --------------------------------------------------------------------------- #
# DST: the coordinator passes a *local* window; arithmetic must stay in UTC
# --------------------------------------------------------------------------- #

HELSINKI = ZoneInfo("Europe/Helsinki")


def _real_minutes(periods) -> float:
    return sum(
        (p.end.astimezone(UTC) - p.start.astimezone(UTC)).total_seconds() / 60.0 for p in periods
    )


@pytest.mark.parametrize("day", [29, 25], ids=["spring_2026-03-29", "autumn_2026-10-25"])
@pytest.mark.parametrize(
    "extra",
    [
        dict(mode=ScheduleMode.NON_SEQUENTIAL),
        dict(mode=ScheduleMode.NON_SEQUENTIAL, min_run_minutes=30),
        dict(mode=ScheduleMode.NON_SEQUENTIAL, min_off_minutes=30),
        dict(mode=ScheduleMode.SEQUENTIAL, run_minutes=120),
    ],
    ids=["plain", "min_run", "min_off", "sequential"],
)
@pytest.mark.parametrize("flat", [False, True], ids=["cheap_across_change", "from_window_start"])
def test_plans_across_dst_run_real_minutes_inside_the_window(day, extra, flat):
    # Both changes happen at 01:00 UTC. The cheap two hours straddle it; or, with
    # flat prices, the plan starts at a mid-slot window start just before it.
    month = 3 if day == 29 else 10
    t0 = datetime(2026, month, day - 1, 21, 0, tzinfo=UTC)
    prices = [1.0] * 44  # 21:00 → 08:00 UTC
    if not flat:
        for i in range(12, 20):  # 00:00-02:00 UTC
            prices[i] = 0.1
    slots = make_slots(t0, prices)
    local_start = (
        datetime(2026, month, day, 1, 7, tzinfo=HELSINKI)
        if not flat
        else datetime(2026, month, day, 0, 53, tzinfo=UTC).astimezone(HELSINKI)
    )
    window = (local_start, datetime(2026, month, day, 9, 0, tzinfo=HELSINKI))
    params = LoadParams(target_minutes=120, window=window, **extra)
    periods = engine.compute_plan(slots, params)
    assert _real_minutes(periods) == pytest.approx(120)
    assert all(window[0] <= p.start and p.end <= window[1] for p in periods)
    if not flat:
        cheap = datetime(2026, month, day, 0, 0, tzinfo=UTC)
        assert [(p.start, p.end) for p in periods] == [(cheap, cheap + timedelta(hours=2))]
    else:
        # In UTC: PEP 495 makes an inter-zone == with an ambiguous local time
        # (the repeated autumn hour) always False. A stopped scattered load
        # waits for the next quarter rather than start in the clipped one.
        expected = window[0].astimezone(UTC)
        if extra == dict(mode=ScheduleMode.NON_SEQUENTIAL):
            expected = datetime(2026, month, day, 1, 0, tzinfo=UTC)
        assert periods[0].start.astimezone(UTC) == expected


# --------------------------------------------------------------------------- #
# replay: replan every minute, like the coordinator, and watch the switch
# --------------------------------------------------------------------------- #


def _replay(slots, make_params, minutes, *, on_at_start=False, delivered_lag=None):
    """Drive the plan minute by minute; return the on-runs as (start, end) minutes.

    ``delivered_lag`` None freezes delivered at 0 (idle feedback); an int makes
    delivered the on-time up to that many minutes ago (the coordinator's cache).
    """
    t0 = slots[0].start
    # ``on_at_start``: switched on (externally) a minute before the replay.
    on, on_since, off_since = on_at_start, -1 if on_at_start else None, None
    runs: list[tuple[int, int]] = []
    quarter_end = None
    for k in range(minutes):
        delivered = 0.0
        if delivered_lag is not None:
            upto = k - delivered_lag
            spans = [*runs, (on_since, k)] if on else runs
            delivered = sum(max(0, min(b, upto) - a) for a, b in spans)
        now = t0 + timedelta(minutes=k)
        params = make_params(
            now,
            delivered,
            running=float(k - on_since) if on else 0.0,
            stopped=float(k - off_since) if not on and off_since is not None else None,
        )
        params.finish_quarter_until = quarter_end
        plan = engine.compute_plan(slots, params)
        quarter_end = engine.active_quarter_end(slots, plan, now)
        want = any(p.start <= now < p.end for p in plan)
        if want and not on:
            on, on_since = True, k
        elif on and not want:
            on, off_since = False, k
            runs.append((on_since, k))
    if on:
        runs.append((on_since, minutes))
    return runs


def _sequential_2x60(slots):
    def make(now, delivered, *, running, stopped):
        return LoadParams(
            mode=ScheduleMode.SEQUENTIAL,
            target_minutes=max(0.0, 120 - delivered),
            run_minutes=60,
            runs_per_day=2,
            min_separation_minutes=60,
            window=(now, slots[-1].end),
            running_minutes=running,
            stopped_minutes=stopped,
        )

    return make


def test_replay_sequential_with_idle_feedback_never_overruns_or_merges_cycles():
    # Delivered frozen at 0: sizing the pin from delivered re-pinned a full hour
    # every minute (720 minutes on, cap ignored). Each cycle now ends at run
    # length and the next keeps its separation.
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.2] * 48)
    runs = _replay(slots, _sequential_2x60(slots), 720)
    assert runs, "the load should run"
    assert all(b - a <= 60 for a, b in runs)
    assert all(nxt[0] - prev[1] >= 60 for prev, nxt in zip(runs, runs[1:], strict=False))


def test_replay_sequential_with_lagging_delivered_keeps_two_separate_cycles():
    # A 2-minute delivered cache used to glue cycle two straight onto cycle one.
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.2] * 48)
    runs = _replay(slots, _sequential_2x60(slots), 720, delivered_lag=2)
    assert len(runs) == 2
    assert all(58 <= b - a <= 60 for a, b in runs)
    assert runs[1][0] - runs[0][1] >= 60


def test_replay_non_sequential_pin_stops_at_min_run_despite_stale_delivered():
    # Started externally in an above-cap stretch, delivered frozen at 0: the
    # pin carries the run to min_run and no further; restarts keep min_off.
    start = datetime(2026, 1, 1, tzinfo=UTC)
    slots = make_slots(start, [1.0] * 8 + [0.1] * 16)

    def make(now, delivered, *, running, stopped):
        return LoadParams(
            mode=ScheduleMode.NON_SEQUENTIAL,
            target_minutes=max(0.0, 120 - delivered),
            window=(now, slots[-1].end),
            cap=0.5,
            min_run_minutes=30,
            min_off_minutes=30,
            running_minutes=running,
            stopped_minutes=stopped,
        )

    runs = _replay(slots, make, 360, on_at_start=True)
    assert runs[0] == (-1, 29)  # exactly min_run, then off in the dear stretch
    assert all(nxt[0] - prev[1] >= 30 for prev, nxt in zip(runs, runs[1:], strict=False))


def test_replay_non_sequential_never_makes_a_run_shorter_than_a_quarter():
    # Replanned every minute with delivered lagging two minutes (the
    # coordinator's cache) and a deadline floor: every run spans whole quarters
    # and starts and ends on quarter edges.
    start = datetime(2026, 1, 1, tzinfo=UTC)
    prices = [0.3, 0.1, 0.25, 0.1, 0.12, 0.3, 0.11, 0.1] * 6

    slots = make_slots(start, prices)

    def make(now, delivered, *, running, stopped):
        return LoadParams(
            mode=ScheduleMode.NON_SEQUENTIAL,
            target_minutes=max(0.0, 100 - delivered),
            min_service_minutes=max(0.0, 40 - delivered),
            min_service_by=start + timedelta(hours=4),
            window=(now, slots[-1].end),
            running_minutes=running,
            stopped_minutes=stopped,
        )

    runs = _replay(slots, make, 12 * 60, delivered_lag=2)
    assert runs
    assert 95 <= sum(b - a for a, b in runs) < 115
    assert all(a % 15 == 0 and b % 15 == 0 and b - a >= 15 for a, b in runs), runs


# DST correctness is handled at the boundary, not here: price_source normalises
# all slots to UTC (a DST-free zone) before they reach the engine, and the
# window resolver anchors to local wall-clock. The engine therefore only ever
# does DST-free arithmetic. See test_price_source.py (UTC normalisation across a
# transition) and test_windows.py (wall-clock anchoring / real elapsed).


@pytest.mark.parametrize(
    ("cost", "draw", "runs"), [(0, 1, 2), (0.005, 1, 2), (0.05, 1, 1), (0.05, 4, 2)]
)
def test_switching_cost_is_per_start_and_excluded_from_energy_bill(cost, draw, runs):
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.1, 0.18, 0.1])
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL, 30, full_window(slots), draw_kw=draw, split_cost=cost
    )
    result = engine.compute_plan(slots, params)
    assert total_minutes(result) == 30 and len(result) == runs
    assert sum(p.estimated_cost(draw) for p in result) == pytest.approx(
        (0.07 if runs == 1 else 0.05) * draw
    )


def test_switch_cost_retains_minimum_before_midnight_and_cap():
    slots = make_slots(
        datetime(2026, 1, 1, 23, tzinfo=UTC), [0.31, 0.33, 0.32, 0.6, 0.01, 0.5, 0.01]
    )
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        90,
        full_window(slots),
        draw_kw=0.5,
        split_cost=0.05,
        min_service_minutes=30,
        min_service_by=slots[3].end,
        cap=0.22,
    )
    result = engine.compute_plan(slots, params)
    assert total_minutes(result) == 60
    # Spending 3.5 cents more on the guaranteed pair joins it to the
    # first affordable quarter after midnight, saving a 5-cent start.
    assert result[0].start == slots[2].start and result[0].end == slots[4].end
    assert [p.start for p in result[1:]] == [slots[6].start]
    params.split_cost = 0.01
    result = engine.compute_plan(slots, params)
    assert result[0].start == slots[0].start and result[0].end == slots[1].end
    assert [p.start for p in result[1:]] == [slots[4].start, slots[6].start]


def test_switch_cost_does_not_move_cheap_minimum_past_midnight():
    slots = make_slots(
        datetime(2026, 1, 1, 23, 15, tzinfo=UTC), [0.12, 0.8, 0.13, 0.01, 0.01, 0.01]
    )
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        45,
        full_window(slots),
        draw_kw=0.5,
        split_cost=0.05,
        min_service_minutes=30,
        min_service_by=slots[2].end,
        cap=0.22,
    )
    result = engine.compute_plan(slots, params)
    assert total_minutes(result) == 45
    assert result[0].start == slots[0].start and result[1].start == slots[2].start


def test_switch_cost_does_not_bridge_tariff_gap_or_overbuy():
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.01, 0.5, 0.01, 0.15])
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL, 30, full_window(slots), draw_kw=0.4, split_cost=0.05
    )
    result = engine.compute_plan([slots[0], *slots[2:]], params)
    assert len(result) == 1 and result[0].start == slots[2].start and total_minutes(result) == 30
    params.target_minutes = 0
    assert engine.compute_plan(slots, params) == []


def test_running_quarter_is_pinned_and_subsequent_start_has_a_cost():
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.4, 0.15, 0.1, 0.1])
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        30,
        (slots[0].start + timedelta(minutes=10), slots[-1].end),
        draw_kw=1,
        split_cost=0.05,
        running_minutes=10,
        finish_quarter_until=slots[0].end,
    )
    result = engine.compute_plan(slots, params)
    assert len(result) == 1 and result[0].end == slots[1].end and total_minutes(result) == 20
    params.target_minutes = 0
    assert total_minutes(engine.compute_plan(slots, params)) == 5
    params.window = (slots[1].start, slots[-1].end)
    assert engine.compute_plan(slots, params) == []


def test_group_can_start_seconds_after_boundary_and_preserves_solar_price():
    slots = make_slots(
        datetime(2026, 1, 1, tzinfo=UTC),
        [0.13, 0.3, 0.5, 0.1],
        sell=[0, 0.01, 0, 0],
        excess=[0, 1, 0, 0],
    )
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        30,
        (slots[0].start + timedelta(seconds=2), slots[-1].end),
        draw_kw=1,
        split_cost=0.05,
        solar_enabled=True,
    )
    result = engine.compute_plan(slots, params)
    assert len(result) == 1 and result[0].start == params.window[0]
    assert result[0].source == RunSource.MIXED and result[0].end == slots[1].end


def test_rolling_window_tail_does_not_buy_a_third_run():
    slots = make_slots(datetime(2026, 1, 1, tzinfo=UTC), [0.1, 0.11, 0.4, 0.01])
    params = LoadParams(
        ScheduleMode.NON_SEQUENTIAL,
        30,
        (slots[0].start, slots[-1].start + timedelta(minutes=6)),
        draw_kw=1,
        split_cost=0.05,
    )
    result = engine.compute_plan(slots, params)
    assert total_minutes(result) == 30 and len(result) == 1
