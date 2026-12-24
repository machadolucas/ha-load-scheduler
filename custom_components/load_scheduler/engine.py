"""Pure scheduling engine for the Load Scheduler integration.

This module is deliberately **free of any Home Assistant imports** so it can be
unit-tested in isolation and reasoned about as pure functions: given a list of
price ``Slot``s and a ``LoadParams``, it returns the ``Period``s to run.

Design rules that keep it testable and DST-correct:

* Every datetime is timezone-aware. The engine **never calls ``now()``** — the
  caller passes an explicit ``now`` so behaviour is deterministic.
* Time arithmetic is done by adding/subtracting from the *actual slot
  boundaries* coming from the price source (which already carry the correct
  UTC offset), never by synthesising ``naive + timedelta(hours=n)``. This is
  what makes 23h/25h DST days work.
* Durations are tracked in **minutes** (floats). Scattered runs are bought in
  whole quarter-hours (``QUANTUM_MINUTES``), rounded up, with leftovers under
  ``TAIL_DEADBAND_MINUTES`` dropped; contiguous runs keep exact minutes.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache

# Small tolerance (minutes) for floating-point time comparisons.
_EPS = 1e-6

# Scattered (non-sequential) runs are bought in whole quarter-hours: the
# day-ahead market's resolution, and the shortest run worth switching a
# resistive load for. Longer (hourly) slots are cut into quarters so a 15-min
# need still fits; the run never starts or ends mid-quarter except where the
# window clips the quarter in progress.
QUANTUM_MINUTES = 15.0
# A leftover need smaller than this buys nothing. Delivered-today is measured to
# the second, so the remaining target is rarely a whole number of quarters;
# rounding a few seconds or minutes up to a whole quarter on every replan kept
# buying "one more" slot, and trimming to the exact minute (the old policy) left
# runs of seconds and sub-minute holes the relay then clicked through.
TAIL_DEADBAND_MINUTES = 5.0
# Picks closer than this are one run. Nothing should produce such a gap any
# more, but a hole of seconds is never worth an off/on cycle of the relay.
_MERGE_GAP_SECONDS = 60.0
# How much a new plan must save before it replaces the current one, in euros. Prices
# and needs move a little all the time, and two nearly equal options then trade
# places back and forth. A small load goes by a share of its own bill: two cents can
# be all that a floor costs in a day.
KEEP_PLAN_EUR = 0.02
KEEP_PLAN_SHARE = 0.05


class ScheduleMode(StrEnum):
    """How a load's run periods are chosen."""

    NON_SEQUENTIAL = "non_sequential"  # cheapest slots, possibly scattered
    SEQUENTIAL = "sequential"  # one (or more) contiguous block(s)
    INFORMATIONAL = "informational"  # compute + display only, never actuated


class RunSource(StrEnum):
    """Where the energy for a period is expected to come from."""

    GRID = "grid"  # imported at buy price
    SOLAR = "solar"  # self-consumed excess (opportunity cost = sell price)
    MIXED = "mixed"  # a merged period spanning both


@dataclass(frozen=True)
class Slot:
    """A single price slot from the (normalised) forecast.

    ``buy``/``sell`` are €/kWh. ``excess_kwh`` is the predicted *solar excess*
    available during the slot (kWh that would otherwise be exported); it is 0
    when there is no surplus or solar is not configured.
    """

    start: datetime
    end: datetime
    buy: float
    sell: float | None = None
    excess_kwh: float = 0.0

    @property
    def minutes(self) -> float:
        """Slot length in minutes."""
        return (self.end - self.start).total_seconds() / 60.0


@dataclass
class Period:
    """A scheduled run period (the engine's output)."""

    start: datetime
    end: datetime
    source: RunSource = RunSource.GRID
    # Average effective €/kWh, weighted by minutes. None without tariff coverage.
    avg_cost: float | None = 0.0

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0

    def estimated_cost(self, draw_kw: float | None) -> float | None:
        """Estimated run cost in euros, if both price and draw are known."""
        if self.avg_cost is None or draw_kw is None or not math.isfinite(draw_kw) or draw_kw <= 0:
            return None
        return draw_kw * self.minutes / 60.0 * self.avg_cost


@dataclass
class LoadParams:
    """Everything the engine needs to plan one load.

    ``window`` is the search window ``[start, end)`` (already resolved to
    concrete tz-aware datetimes by the caller, midnight-spanning allowed).
    ``target_minutes`` is the desired run time; for kWh-mode loads the caller
    converts kWh→minutes via the charge power before calling.
    """

    mode: ScheduleMode
    target_minutes: float
    window: tuple[datetime, datetime]
    # Anti-starvation floor: guaranteed minutes that ignore the price cap.
    min_service_minutes: float = 0.0
    # Absolute €/kWh cap: discretionary runtime above the min-service floor is
    # only scheduled in slots whose effective cost is <= cap. None disables it.
    cap: float | None = None
    # Load draw in kW (used to value solar excess and, in kWh mode, to size the
    # target). None => solar excess is treated as binary (any excess = solar).
    draw_kw: float | None = None
    solar_enabled: bool = False
    # Sequential only:
    runs_per_day: int = 1
    # Per-run block length when ``runs_per_day > 1``; ``target_minutes`` is then
    # the *total* still to deliver across the remaining runs. Delivered-today can
    # only be subtracted from that total — taken off each block, one finished run
    # shrank every block to nothing and the second run was never planned. None
    # keeps the plain form: ``runs_per_day`` blocks of ``target_minutes`` each.
    run_minutes: float | None = None
    min_separation_minutes: float = 0.0
    # Compressor protection (both modes):
    min_run_minutes: float = 0.0
    min_off_minutes: float = 0.0
    # Instant by which the min-service floor must be *delivered*. Delivered-today
    # is measured since local midnight, so guaranteed minutes placed after that
    # boundary never count towards the day they were meant to protect; the caller
    # passes the next local midnight. None leaves the floor free to float.
    min_service_by: datetime | None = None
    # How long the load's current on-run has lasted (0 when off), valid only when
    # the window starts *now*. A replan mid-run must not cut that run short of
    # ``min_run`` or move the rest of a sequential cycle elsewhere; see
    # ``_plan_runs`` / ``plan_sequential``.
    running_minutes: float = 0.0
    # Minutes since the load last switched off, measured to the window start
    # (None when on, or unknown). Replans are stateless, so without it a load
    # switched off a minute ago could be planned straight back on, breaking
    # ``min_off`` / ``min_separation``.
    stopped_minutes: float | None = None
    # End of the quarter selected and in progress at the previous replan.
    # A relay still reporting "on" at the boundary cannot buy another one.
    finish_quarter_until: datetime | None = None
    # By default a new sequential cycle begins on a tariff boundary. Opt in
    # to starting inside a tariff slot when that puts its end on a boundary.
    allow_mid_slot_start: bool = False
    # The coordinator can subdivide tariff slots for valuation. Such cuts are
    # not start boundaries unless mid-slot starts are enabled.
    allowed_starts: frozenset[datetime] | None = None
    # Planning preference in euros per start, excluded from billed energy.
    split_cost: float = 0.0
    # The window ends a fixed time from now rather than at a set hour. For display
    # only: such an end moves with every replan and says nothing.
    window_rolls: bool = False


def effective_cost(slot: Slot, draw_kw: float | None, solar_enabled: bool) -> float:
    """€/kWh the load effectively pays in this slot.

    Importing from the grid costs ``buy``. Running on predicted solar excess
    costs the *foregone* ``sell`` price (opportunity cost), which is lower. A
    partially-covered slot is blended by the covered fraction.
    """
    base = slot.buy
    if not solar_enabled or slot.sell is None or slot.excess_kwh <= 0:
        return base
    if draw_kw is None:
        # Binary model: any excess means the slot runs "on solar".
        return slot.sell
    load_kwh = draw_kw * (slot.minutes / 60.0)
    if load_kwh <= 0:
        return base
    covered = min(slot.excess_kwh, load_kwh)
    frac = covered / load_kwh
    return frac * slot.sell + (1.0 - frac) * slot.buy


def _slot_source(slot: Slot, draw_kw: float | None, solar_enabled: bool) -> RunSource:
    """Classify a slot as solar- or grid-sourced for display."""
    if solar_enabled and slot.sell is not None and slot.excess_kwh > 0:
        return RunSource.SOLAR
    return RunSource.GRID


@dataclass
class _Pick:
    """An internal selected interval (a slot, possibly trimmed)."""

    start: datetime
    end: datetime
    cost: float
    source: RunSource

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0


def _window_slots(slots: list[Slot], window: tuple[datetime, datetime]) -> list[Slot]:
    """Slots overlapping ``[window[0], window[1])``, **clipped** to it, time-ordered.

    Overlap (not just ``start`` inside) so the slot currently in progress — which
    began just before ``window[0]`` when that is clamped to ``now`` — is still
    eligible. Without this, a load that should be running *right now* would never
    be scheduled until the next slot boundary.

    Clipping matters because the planner budgets in minutes: an unclipped
    half-elapsed slot would spend a full slot of the target on runtime that has
    already gone by, and an unclipped tail slot would plan past the deadline.
    ``excess_kwh`` is scaled by the retained fraction so the solar valuation is
    unchanged — ``effective_cost`` divides it by a ``load_kwh`` that scales the
    same way, so the covered fraction (and the blended price) is invariant.
    """
    # UTC, like the slots: a clipped edge inherits the window's datetime, and
    # adding minutes to a *local* one is wall-clock arithmetic — across a DST
    # change a 120-minute plan then ran 60 or 180 real minutes.
    w_start, w_end = window[0].astimezone(UTC), window[1].astimezone(UTC)
    clipped: list[Slot] = []
    for s in slots:
        if s.end <= w_start or s.start >= w_end:
            continue
        start, end = max(s.start, w_start), min(s.end, w_end)
        if start == s.start and end == s.end:
            clipped.append(s)
            continue
        span = (end - start).total_seconds()
        if span <= 0:
            continue
        full = (s.end - s.start).total_seconds()
        clipped.append(
            Slot(
                start=start,
                end=end,
                buy=s.buy,
                sell=s.sell,
                excess_kwh=s.excess_kwh * (span / full) if full > 0 else s.excess_kwh,
            )
        )
    clipped.sort(key=lambda s: s.start)
    return clipped


def _merge(picks: list[_Pick]) -> list[Period]:
    """Merge contiguous picks (by time) into periods, weighting avg cost."""
    if not picks:
        return []
    picks = sorted(picks, key=lambda p: p.start)
    periods: list[Period] = []
    # Track weighted cost accumulation per open period.
    cur_cost_min = 0.0
    sources: set[RunSource] = set()
    for pick in picks:
        if periods and (pick.start - periods[-1].end).total_seconds() < _MERGE_GAP_SECONDS:
            # Contiguous (or within a few seconds) with the open period: extend it.
            periods[-1].end = max(periods[-1].end, pick.end)
        else:
            # Close out previous weighted average, start a new period.
            if periods:
                periods[-1].avg_cost = (
                    cur_cost_min / periods[-1].minutes if periods[-1].minutes else 0.0
                )
                periods[-1].source = _combine_sources(sources)
            periods.append(Period(start=pick.start, end=pick.end))
            cur_cost_min = 0.0
            sources = set()
        cur_cost_min += pick.cost * pick.minutes
        sources.add(pick.source)
    # Finalise the last open period.
    periods[-1].avg_cost = cur_cost_min / periods[-1].minutes if periods[-1].minutes else 0.0
    periods[-1].source = _combine_sources(sources)
    return periods


def _combine_sources(sources: set[RunSource]) -> RunSource:
    if not sources or sources == {RunSource.GRID}:
        return RunSource.GRID
    if sources == {RunSource.SOLAR}:
        return RunSource.SOLAR
    return RunSource.MIXED


def _mandatory_minutes(params: LoadParams) -> float:
    """How much longer a run in progress must go on to reach ``min_run``.

    Hardware protection, so it holds even with the target and floor both met,
    and ignores the cap. A divert or external run gets it too: the actuator's
    divert already refuses to shed before min_run, and a run the integration
    doesn't own is never switched off anyway. Fixed by the clock, never by
    delivered, so a replan can't stretch it.
    """
    if params.running_minutes <= _EPS or params.min_run_minutes <= 0:
        return 0.0
    return max(0.0, params.min_run_minutes - params.running_minutes)


def plan_non_sequential(slots: list[Slot], params: LoadParams) -> list[Period]:
    """Pick the cheapest (by effective cost) slots until the target is met.

    The first ``min_service_minutes`` are filled from the cheapest slots
    **regardless of price** (anti-starvation); the remaining discretionary
    minutes are only filled from slots at or below ``cap``. Both are bought in
    whole quarter-hours, rounded up, with a leftover under
    ``TAIL_DEADBAND_MINUTES`` dropped, so no run is shorter than a quarter
    (bar the one in progress) and none ends mid-quarter.

    The guarantee prefers slots finishing before ``min_service_by`` so it lands
    inside the day it is accounted against, but falls back to the whole window
    rather than going unmet — anti-starvation outranks same-day placement.

    With ``min_run_minutes`` or ``min_off_minutes`` set the load cannot be
    scattered a slot at a time, so selection switches to whole runs (see
    ``_plan_runs``).
    """
    target = max(params.target_minutes, params.min_service_minutes)
    whole_runs = params.min_run_minutes > 0 or params.min_off_minutes > 0
    # A running scattered load still finishes its quarter (below), so a met
    # target is no early exit for it.
    w_start = params.window[0].astimezone(UTC)
    finishing = (
        not whole_runs
        and params.running_minutes > _EPS
        and params.finish_quarter_until is not None
        and w_start < params.finish_quarter_until
    )
    if target <= 0 and _mandatory_minutes(params) <= _EPS and not finishing:
        return []
    guaranteed = params.min_service_minutes
    candidates = _window_slots(slots, params.window)
    if whole_runs:
        if not candidates:
            return []
        # Without a min_run the run is stepped a native slot at a time; the
        # *unclipped* length, so a few leftover minutes of the slot in progress
        # don't shrink the step (and multiply the iterations).
        unit = params.min_run_minutes or min(
            s.minutes for s in slots if s.end > params.window[0] and s.start < params.window[1]
        )
        grid = _Grid(candidates, params)
        return _merge(_plan_runs(grid, params, target, guaranteed, unit))

    # Whole quarter-hours only (see QUANTUM_MINUTES). Quarter the *raw* slots
    # before clipping so the pieces stay on the quarter-hour grid; the clip then
    # only shortens the quarter in progress (and the one at the window's end).
    candidates = _window_slots(_quarter_slots(slots), params.window)
    # The quarter in progress is clipped to ``now``. A running load may always
    # use the rest of it (that only carries the run to the boundary). A stopped
    # load may start in it only while most of it is left: starting with two
    # minutes to go made a two-minute run, the relay click for nothing that the
    # quarter-hour policy exists to prevent. A sliver at the window's far end is
    # dropped below the dead-band for the same reason (it is days away and
    # replanned long before then).
    running = params.running_minutes > _EPS
    fresh_start_min = QUANTUM_MINUTES - TAIL_DEADBAND_MINUTES
    candidates = [
        s
        for s in candidates
        if s.minutes >= QUANTUM_MINUTES - _EPS
        or (s.start == w_start and (running or s.minutes >= fresh_start_min - _EPS))
        or (s.start != w_start and s.minutes >= TAIL_DEADBAND_MINUTES - _EPS)
    ]
    pool = [
        (
            effective_cost(s, params.draw_kw, params.solar_enabled),
            s.start,
            s.end,
            _slot_source(s, params.draw_kw, params.solar_enabled),
        )
        for s in candidates
    ]
    # Cheapest first, with start time breaking ties for determinism.
    group = (
        params.split_cost > 0
        and params.draw_kw is not None
        and math.isfinite(params.draw_kw)
        and params.draw_kw > 0
    )
    # A clipped tail at the far end of a rolling window would otherwise
    # add a separate tiny run on top of the required whole quarters.
    if group:
        pool.sort(
            key=lambda c: (
                params.cap is not None and c[0] > params.cap,
                c[1] != w_start and (c[2] - c[1]).total_seconds() / 60 < QUANTUM_MINUTES - _EPS,
                c[0],
                c[1],
            )
        )
    else:
        pool.sort(key=lambda c: (c[0], c[1]))

    taken: set[int] = set()
    acc = 0.0

    def take(i: int) -> None:
        """Buy pool entry ``i``, crediting the clipped quarter in progress whole.

        Its elapsed part is either delivered already (a running load) or within
        the dead-band (a fresh start, see ``fresh_start_min``); counting only
        the minutes left bought one more quarter for the few minutes short.
        """
        nonlocal acc
        _, start, end, _ = pool[i]
        taken.add(i)
        acc += QUANTUM_MINUTES if start == w_start else (end - start).total_seconds() / 60.0

    # Reserve the running quarter before ranking the rest. Delivery can
    # reduce the number of quarters needed and otherwise displace this
    # one even minutes after starting it. Never inherit the next quarter.
    if finishing:
        for i, (_cost, start, end, _source) in enumerate(pool):
            if start == w_start and end == params.finish_quarter_until:
                take(i)
                break

    # Round up to whole quarters, but a need under the dead-band buys nothing:
    # it is the remainder of a target already (almost) delivered — seconds
    # measured on the feedback sensor — not a reason to start the load. Replans
    # shrink the need as delivery is measured, so the day still converges on
    # the target, within the dead-band below and a quarter above it.
    floor_need = guaranteed if guaranteed >= TAIL_DEADBAND_MINUTES - _EPS else 0.0
    if target < TAIL_DEADBAND_MINUTES - _EPS:
        target = floor_need

    # Pass 1: the cap-exempt guarantee, same-day quarters first, then anywhere.
    # Whole quarters, so the exemption overshoots the floor by less than one
    # quarter. Splitting the quarter at the exact floor minute (the old policy)
    # left its remainder of seconds to pass 2, which never bought it when dearer:
    # a 10-s hole mid-run, and a relay click on each side of it.
    service_by = params.min_service_by
    for same_day_only in (True, False):
        if service_by is None and same_day_only:
            continue
        for i, (_cost, _start, end, _source) in enumerate(pool):
            if floor_need - acc <= _EPS:
                break
            if i in taken or (same_day_only and service_by is not None and end > service_by):
                continue
            take(i)

    protected = taken.copy() if group else set()
    # Pass 2: discretionary minutes, subject to the cap.
    for i, (cost, _start, _end, _source) in enumerate(pool):
        if target - acc <= _EPS:
            break
        if i in taken or (params.cap is not None and cost > params.cap):
            continue
        take(i)

    if group:
        taken = _group_quarters(pool, taken, protected, params)
    return _merge(
        [
            _Pick(start, end, cost, source)
            for i, (cost, start, end, source) in enumerate(pool)
            if i in taken
        ]
    )


def _group_quarters(
    pool: list[tuple[float, datetime, datetime, RunSource]],
    taken: set[int],
    protected: set[int],
    params: LoadParams,
) -> set[int]:
    """Minimize energy plus starts for the existing quarter budget.

    The two price passes determine how many quarters are actually affordable
    and the service owed by midnight. Only exchange equivalent quarters.
    The start gets its usual whole credit. Keep short tails and any
    running commitment exactly as selected.
    """
    deadline = params.min_service_by
    ordered = sorted(range(len(pool)), key=lambda i: pool[i][1])
    before = {i for i in ordered if deadline is not None and pool[i][2] <= deadline}
    minimum = len(protected & before)
    total = len(taken)
    if not total or total == len(pool):
        return taken

    def over(i: int) -> bool:
        return params.cap is not None and pool[i][0] > params.cap

    # If the floor needed an exception on a side of midnight, the price
    # pass exhausted all affordable slots there. Retain them and that side's
    # exact count. Only the unavoidable expensive quarters can trade places.
    exceptions = {i in before for i in taken if over(i)}
    exact_before = len(taken & before) if exceptions else None
    # (count, on) -> (euros, starts, negative bit mask). Ties prefer fewer
    # starts, then earlier quarters. A gap in coverage always breaks a run.
    paths = {(0, params.running_minutes > _EPS): (0.0, 0, 0)}
    previous = params.window[0].astimezone(UTC)
    for position, i in enumerate(ordered):
        cost, start, end, _ = pool[i]
        minutes = (end - start).total_seconds() / 60
        # Outside an exception group, above-cap quarters are forbidden.
        # Inside one, affordable quarters are fixed and above-cap ones flexible.
        exception_group = (i in before) in exceptions
        fixed = (
            (start != params.window[0] and abs(minutes - QUANTUM_MINUTES) > _EPS)
            or (
                params.running_minutes > _EPS
                and start == params.window[0]
                and end == params.finish_quarter_until
            )
            or over(i) != exception_group
        )
        # Match the first quarter's scheduling credit to avoid selecting
        # it just because a refresh arrived a few seconds after the boundary.
        credited = QUANTUM_MINUTES if start == params.window[0] else minutes
        energy_cost = cost * (params.draw_kw or 0.0) * credited / 60
        adjacent = start == previous
        bit = 1 << (len(pool) - position - 1)
        next_paths: dict[tuple[int, bool], tuple] = {}
        for (count, on), score in paths.items():
            if position == len(before) and (
                count < minimum or (exact_before is not None and count != exact_before)
            ):
                continue
            if (not fixed or i not in taken) and count + len(pool) - position - 1 >= total:
                key = (count, False)
                if key not in next_paths or score < next_paths[key]:
                    next_paths[key] = score
            if count < total and (not fixed or i in taken):
                begin = not (on and adjacent)
                value = (
                    round(score[0] + energy_cost + (params.split_cost if begin else 0), 10),
                    score[1] + begin,
                    score[2] - bit,
                )
                key = (count + 1, True)
                if key not in next_paths or value < next_paths[key]:
                    next_paths[key] = value
        paths = next_paths
        previous = end
    mask = -min(paths.values())[2]
    return {i for pos, i in enumerate(ordered) if mask & (1 << (len(pool) - pos - 1))}


def active_quarter_end(slots: list[Slot], periods: list[Period], now: datetime) -> datetime | None:
    """End of the selected quarter in progress, before boosts are merged in.

    An active period may span many quarters. Use the feed's actual grid,
    including split hourly slots, and respect a clipped window deadline.
    """
    now = now.astimezone(UTC)
    active = next((p for p in periods if p.start <= now < p.end), None)
    if active is None:
        return None
    for slot in slots:
        if slot.start <= now < slot.end:
            for part in _quarter_slots([slot]):
                if part.start <= now < part.end:
                    return min(part.end, active.end)
    return None


def _quarter_slots(slots: list[Slot]) -> list[Slot]:
    """Cut slots longer than ``QUANTUM_MINUTES`` into quarters from their start.

    An hourly feed would otherwise force whole hours on a 15-minute need. Each
    piece keeps the slot's price and a proportional share of its solar excess,
    which leaves ``effective_cost`` unchanged (see ``_window_slots``).
    """
    step = timedelta(minutes=QUANTUM_MINUTES)
    out: list[Slot] = []
    for s in slots:
        if s.minutes <= QUANTUM_MINUTES + _EPS:
            out.append(s)
            continue
        full = (s.end - s.start).total_seconds()
        t = s.start
        while t < s.end:
            e = min(t + step, s.end)
            out.append(
                Slot(
                    start=t,
                    end=e,
                    buy=s.buy,
                    sell=s.sell,
                    excess_kwh=s.excess_kwh * ((e - t).total_seconds() / full),
                )
            )
            t = e
    return out


class _Grid:
    """The window's slots as a splittable timeline, in minutes from the window start.

    Offsets (not datetimes) and per-slot cost/source computed once per plan keep
    the block scan cheap — it runs once per run placed, over a few hundred slots.

    A slot can be split at any instant, so a partly consumed slot leaves its
    remainder buyable: marking the whole slot spent when a run (or a guard) ends
    inside it wasted the rest — a 30-min run in an hourly slot threw away the
    other half hour and pushed the load into a dearer slot. Fragments keep the
    slot's price: ``effective_cost`` is invariant when span and ``excess_kwh``
    scale together (see ``_window_slots``).
    """

    def __init__(self, win: list[Slot], params: LoadParams) -> None:
        # UTC so ``at()`` adds real elapsed minutes (see ``_window_slots``).
        self.origin = params.window[0].astimezone(UTC)
        self.start = [self.offset(s.start) for s in win]
        self.end = [self.offset(s.end) for s in win]
        self.cost = [effective_cost(s, params.draw_kw, params.solar_enabled) for s in win]
        self.src = [_slot_source(s, params.draw_kw, params.solar_enabled) for s in win]
        self.used = [False] * len(win)

    def offset(self, t: datetime) -> float:
        return (t - self.origin).total_seconds() / 60.0

    def at(self, minutes: float) -> datetime:
        return self.origin + timedelta(minutes=minutes)

    def split(self, t: float) -> None:
        """Cut the slot containing ``t`` (strictly inside it) in two."""
        j = bisect_right(self.start, t) - 1
        if j < 0 or not (self.start[j] + _EPS < t < self.end[j] - _EPS):
            return
        columns: tuple[tuple[list, object], ...] = (
            (self.start, t),
            (self.end, self.end[j]),
            (self.cost, self.cost[j]),
            (self.src, self.src[j]),
            (self.used, self.used[j]),
        )
        for col, value in columns:
            col.insert(j + 1, value)
        self.end[j] = t

    def contiguous_from(self, t: float, limit: float) -> float:
        """Unbroken, unused minutes starting exactly at ``t`` (at most ``limit``)."""
        j = bisect_left(self.start, t - _EPS)
        acc, cursor = 0.0, t
        while j < len(self.start) and acc < limit - _EPS:
            if self.used[j] or abs(self.start[j] - cursor) > _EPS:
                break
            acc += min(self.end[j] - self.start[j], limit - acc)
            cursor = self.end[j]
            j += 1
        return acc

    def cost_between(self, a: float, b: float) -> float:
        """cost·minutes of ``[a, b)`` (uncovered minutes cost nothing)."""
        total = 0.0
        for j in range(bisect_left(self.end, a + _EPS), len(self.start)):
            if self.start[j] >= b - _EPS:
                break
            total += self.cost[j] * max(0.0, min(self.end[j], b) - max(self.start[j], a))
        return total

    def take(self, a: float, b: float, guard: float = 0.0) -> list[_Pick]:
        """Spend ``[a, b)`` (plus ``guard`` either side) and return its picks."""
        for t in (a, b, a - guard, b + guard):
            self.split(t)
        picks: list[_Pick] = []
        j = bisect_left(self.start, a - _EPS)
        while j < len(self.start) and self.start[j] < b - _EPS:
            picks.append(
                _Pick(
                    start=self.at(max(self.start[j], a)),
                    end=self.at(min(self.end[j], b)),
                    cost=self.cost[j],
                    source=self.src[j],
                )
            )
            j += 1
        lo, hi = a - guard, b + guard
        for j in range(bisect_left(self.start, lo - _EPS), len(self.start)):
            if self.start[j] >= hi - _EPS:
                break
            if self.end[j] > lo + _EPS:
                self.used[j] = True
        return picks


class _Runs:
    """Runs already committed to a plan: merged, time-ordered, in grid minutes."""

    def __init__(self) -> None:
        self.starts: list[float] = []
        self.ends: list[float] = []

    def add(self, a: float, b: float) -> None:
        i = bisect_left(self.starts, a)
        if i > 0 and self.ends[i - 1] >= a - _EPS:
            i -= 1
            a, b = self.starts[i], max(b, self.ends[i])
            del self.starts[i], self.ends[i]
        while i < len(self.starts) and self.starts[i] <= b + _EPS:
            b = max(b, self.ends[i])
            del self.starts[i], self.ends[i]
        self.starts.insert(i, a)
        self.ends.insert(i, b)

    def fits(self, a: float, b: float, min_off: float, touch_only: bool) -> bool:
        """Whether ``[a, b)`` may join the plan beside the existing runs.

        Each neighbour must be either touching (the block extends that run, and
        a run extended stays a legal length) or at least ``min_off`` away. A
        guard that also forbids touching — marking the neighbourhood spent —
        split one cheap stretch into min_run pieces and pushed the second one
        somewhere dearer. ``touch_only`` admits extensions alone: how a tail
        shorter than ``min_run`` is kept legal.
        """
        i = bisect_right(self.starts, a)
        touches = False
        if i > 0:
            gap = a - self.ends[i - 1]
            if abs(gap) <= _EPS:
                touches = True
            elif gap < min_off - _EPS:
                return False
        if i < len(self.starts):
            gap = self.starts[i] - b
            if abs(gap) <= _EPS:
                touches = True
            elif gap < min_off - _EPS:
                return False
        return touches or not touch_only


def _plan_runs(
    grid: _Grid, params: LoadParams, target: float, guaranteed: float, unit: float
) -> list[_Pick]:
    """Select whole runs of at least ``min_run_minutes`` until the target is met.

    ``min_run`` is a hardware constraint, so it has to shape the *selection*, not
    trim it afterwards: picking the cheapest scattered slots and then deleting
    the fragments shorter than ``min_run`` throws those minutes away entirely,
    leaving the load short even when a cheap contiguous run existed elsewhere.
    ``min_off`` likewise: bridging gaps after the fact ran the load through
    expensive slots the plan never priced. Every block placed is kept at least
    ``min_off`` from the other runs, or glued onto one of them.

    Runs are taken ``unit`` (``min_run``, else one native slot) at a time,
    except that the last one absorbs the remainder so the target is still hit
    exactly. A tail smaller than ``min_run`` is only legal glued onto an
    existing run — the combined run is long enough — and is otherwise skipped
    rather than overshot, unless it is the anti-starvation floor, which is
    allowed to overshoot to stay a legal run length.

    A run already in progress (``running_minutes``) is part of the plan: it
    first gets pinned out to ``min_run`` from the window start (cap-exempt,
    overshooting the target by at most ``min_run - running``, and even with
    nothing left to deliver — see ``_mandatory_minutes``), and later blocks may
    extend it as ordinary cap-checked picks. Without this a replan two minutes
    into a run re-optimised the remainder as a fresh block elsewhere and
    switched the load off.
    """
    hard = params.min_run_minutes
    min_off = params.min_off_minutes
    runs = _Runs()
    picks: list[_Pick] = []
    acc = 0.0

    def add_run(a: float, b: float) -> None:
        runs.add(a, b)
        # Blocks start on slot boundaries, so without a cut where the off-time
        # expires the first legal restart inside a slot was never tried (an
        # hourly slot with min_off 10 offered nothing at all).
        if min_off > 0:
            grid.split(b + min_off)

    def commit(block: tuple[float, float, float]) -> None:
        nonlocal acc
        a, b, _ = block
        picks.extend(grid.take(a, b))
        add_run(a, b)
        acc += b - a

    running = params.running_minutes
    if running > _EPS:
        add_run(-running, 0.0)
        need = _mandatory_minutes(params)
        if need > _EPS:
            span = grid.contiguous_from(0.0, need)
            if span > _EPS:
                commit((0.0, span, 0.0))
    elif params.stopped_minutes is not None and min_off > 0:
        # The run that just ended, so the next one keeps min_off from it. Ends
        # strictly before the window start: "touching" it would mean restarting
        # at once, the exact short-cycle min_off exists to prevent. None (no
        # observed stop, e.g. after a restart) means no guard.
        end = -max(params.stopped_minutes, 1e-3)
        add_run(end - 1.0, end)

    def find(
        length: float, cap: float | None, in_guarantee: bool, touch_only: bool = False
    ) -> tuple[float, float, float] | None:
        limits: tuple[datetime | None, ...] = (None,)
        if in_guarantee and params.min_service_by is not None:
            limits = (params.min_service_by, None)
        for limit in limits:
            block = _best_block(
                grid,
                length,
                cap=cap,
                not_after=limit,
                runs=runs,
                min_off=min_off,
                touch_only=touch_only,
            )
            if block is not None:
                return block
        return None

    while True:
        remaining = target - acc
        if remaining <= _EPS:
            break
        in_guarantee = acc < guaranteed - _EPS
        cap = None if in_guarantee else params.cap
        if remaining >= 2 * unit - _EPS:
            length: float | None = unit
        elif remaining >= hard - _EPS:
            length = remaining  # last run absorbs the remainder exactly
        else:
            length = None  # a tail below min_run
        if length is not None:
            if in_guarantee:
                # Only the floor (rounded up to a legal run) is cap-exempt; the
                # discretionary rest is cap-checked in later steps.
                length = min(length, max(guaranteed - acc, hard))
            block = find(length, cap, in_guarantee)
            if block is None and length > unit + _EPS:
                # No single block of the remainder: take one unit and let the
                # rest glue on or go elsewhere, rather than stopping short.
                block = find(unit, cap, in_guarantee)
        else:
            glued = find(remaining, cap, in_guarantee, touch_only=True)
            alone = find(hard, None, True) if in_guarantee else None
            options = [b for b in (glued, alone) if b is not None]
            block = min(options, key=lambda b: b[2]) if options else None
        if block is None:
            break
        commit(block)
    return picks


def _best_block(
    grid: _Grid,
    block_minutes: float,
    *,
    cap: float | None = None,
    not_after: datetime | None = None,
    runs: _Runs | None = None,
    min_off: float = 0.0,
    touch_only: bool = False,
) -> tuple[float, float, float] | None:
    """Cheapest unbroken run of exactly ``block_minutes``, starting on a boundary.

    Scans by **real minutes**, not slot counts, and weights each slot's cost by
    the minutes actually taken from it. Both matter because the forecast mixes
    resolutions — the day-ahead feed is quarter-hourly while the predictor slots
    appended beyond its horizon are hourly — so "n slots per block" sizes the run
    wrong on one side of the seam, and an unweighted cost sum compares an hour
    against a quarter of an hour as if they were the same purchase.

    ``cap`` rejects a block whose minutes-weighted average exceeds it;
    ``not_after`` requires the run to finish by then. With ``runs`` the block
    must also sit legally beside them (``_Runs.fits``), and blocks ending exactly
    where a run begins are tried too, so a run can grow backwards. Returns
    ``(start, end, cost·minutes)`` in grid minutes, or ``None`` if nothing fits.
    """
    start, end, cost, used = grid.start, grid.end, grid.cost, grid.used
    n = len(start)
    limit = None if not_after is None else grid.offset(not_after)
    best: tuple[float, float, float] | None = None

    def consider(a: float, b: float, total: float) -> None:
        nonlocal best
        if limit is not None and b > limit + _EPS:
            return
        if cap is not None and total / block_minutes > cap + _EPS:
            return
        if runs is not None and not runs.fits(a, b, min_off, touch_only):
            return
        # `<` (strict) keeps the *earliest* cheapest block on ties.
        if best is None or total < best[2] - _EPS:
            best = (a, b, total)

    for i in range(n):
        if limit is not None and start[i] + block_minutes > limit + _EPS:
            break  # time-ordered: every later start ends later still
        if used[i]:
            continue
        acc = total = 0.0
        j = i
        while j < n and acc < block_minutes - _EPS:
            if used[j] or (j > i and abs(end[j - 1] - start[j]) > _EPS):
                break  # spent, or a gap / DST hole: the run would not be contiguous
            take = min(end[j] - start[j], block_minutes - acc)
            acc += take
            total += cost[j] * take
            j += 1
        if acc >= block_minutes - _EPS:
            consider(start[i], start[i] + block_minutes, total)

    for run_start in runs.starts if runs is not None else ():
        j = bisect_left(end, run_start - _EPS)
        if j >= n or abs(end[j] - run_start) > _EPS:
            continue
        acc = total = 0.0
        k = j
        while k >= 0 and acc < block_minutes - _EPS:
            if used[k] or (k < j and abs(end[k] - start[k + 1]) > _EPS):
                break
            take = min(end[k] - start[k], block_minutes - acc)
            acc += take
            total += cost[k] * take
            k -= 1
        if acc >= block_minutes - _EPS:
            consider(run_start - block_minutes, run_start, total)
    return best


def _sequential_blocks(params: LoadParams) -> list[float]:
    """The contiguous block lengths still to place (any partial run first)."""
    total = max(params.target_minutes, params.min_service_minutes)
    if total <= _EPS:
        return []
    runs = max(1, params.runs_per_day)
    per_run = params.run_minutes
    if per_run is None:
        return [total] * runs
    if per_run <= _EPS:
        return [total]
    # Whole runs still to do, the first absorbing the partial remainder of a run
    # that was interrupted (or is in progress) — the delivered minutes came off
    # the day's total, not off every block.
    # Never more blocks than runs: a floor above runs × run_minutes grows the
    # first block rather than adding a cycle nobody configured.
    count = min(max(1, math.ceil(total / per_run - _EPS)), runs)
    return [total - (count - 1) * per_run] + [per_run] * (count - 1)


class _CyclePrices:
    """Quote contiguous runs, including ones whose edges cut a price slot."""

    def __init__(self, grid: _Grid) -> None:
        self.grid = grid
        self.prefix = [0.0]
        self.contiguous_end = grid.end.copy()
        for a, b, cost in zip(grid.start, grid.end, grid.cost, strict=True):
            self.prefix.append(self.prefix[-1] + (b - a) * cost)
        for i in range(len(grid.start) - 2, -1, -1):
            if abs(grid.end[i] - grid.start[i + 1]) <= _EPS:
                self.contiguous_end[i] = self.contiguous_end[i + 1]

    def quote(self, a: float, b: float) -> float | None:
        grid = self.grid
        i = bisect_right(grid.start, a + _EPS) - 1
        if i < 0 or a >= grid.end[i] - _EPS or b > self.contiguous_end[i] + _EPS:
            return None
        j = bisect_left(grid.end, b - _EPS)
        start_cost = self.prefix[i] + (a - grid.start[i]) * grid.cost[i]
        end_cost = self.prefix[j] + (b - grid.start[j]) * grid.cost[j]
        return end_cost - start_cost


@dataclass(frozen=True, slots=True)
class _CyclePath:
    spans: tuple[tuple[float, float], ...] = ()
    before_deadline: float = 0.0
    completed: int = 0
    cost: float = 0.0


def _place_cycles(
    grid: _Grid,
    params: LoadParams,
    blocks: list[float],
    *,
    floor: float,
    floor_by_deadline: float,
    earliest: float,
    guard: float,
) -> tuple[tuple[float, float], ...]:
    """Maximise service and cycle count, then price the best legal schedule.

    Each layer places one cycle. Within a layer, paths with the same remaining
    lengths, runtime and end are interchangeable for all future starts. For a
    tariff-aligned start, a sweep keeps the best prefix far enough in the past.
    A prefix can also add a cycle exactly when its own separation expires.
    """
    if not blocks:
        return ()
    quote = cache(_CyclePrices(grid).quote)
    limit = grid.end[-1] if params.min_service_by is None else grid.offset(params.min_service_by)
    if params.allowed_starts is None:
        tariff_starts = set(grid.start)
        end_edges = set(grid.end)
    else:
        tariff_starts = {grid.offset(at) for at in params.allowed_starts}
        # Only the original tariff boundaries and the edges of actual coverage
        # can end an opt-in mid-slot cycle. PV-only subdivisions affect its cost.
        end_edges = tariff_starts | {grid.end[-1]}
        end_edges.update(a for a, b in zip(grid.end, grid.start[1:], strict=False) if b - a > _EPS)
    tariff_starts.add(0.0)  # a window can open inside a tariff slot
    end_edges.add(limit)
    starts_by_length: dict[float, list[float]] = {}

    def starts_for(length: float) -> list[float]:
        if length not in starts_by_length:
            starts = tariff_starts
            if params.allow_mid_slot_start:
                starts = starts | {end - length for end in end_edges}
            starts_by_length[length] = sorted(
                a for a in starts if a >= earliest - _EPS and a + length <= grid.end[-1] + _EPS
            )
        return starts_by_length[length]

    def rank(path: _CyclePath, minutes: float) -> tuple:
        return (
            -min(floor_by_deadline, path.before_deadline),
            -min(floor, minutes),
            -path.completed,
            -minutes,
            round(path.cost, 8),
            path.spans,
        )

    def prefixes(previous: list, starts: list[float]):
        # A prefix finishing before the new start contributes the same
        # pre-deadline minutes if that start is still today. After the limit,
        # later cycles cannot change that score.
        prefix = None
        cursor = 0
        for a in starts:
            while cursor < len(previous) and previous[cursor][0] + guard <= a + _EPS:
                entry = previous[cursor][1]
                if prefix is None or entry[0] < prefix[0]:
                    prefix = entry
                cursor += 1
            if prefix is not None:
                yield a, prefix[1]
        for end, (_, path) in previous:
            yield end + guard, path

    lengths = tuple(sorted(max(length, params.min_run_minutes) for length in blocks))
    best = _CyclePath()
    best_rank = rank(best, 0.0)
    paths = {(lengths, 0.0): {earliest - guard: (best_rank, best)}}
    cap = params.cap
    for _ in lengths:
        next_paths: dict[tuple[tuple[float, ...], float], dict] = {}
        for (remaining, minutes), by_end in paths.items():
            previous = sorted(by_end.items())
            floor_left = max(0.0, floor - minutes)
            for request in dict.fromkeys(remaining):
                idx = remaining.index(request)
                rest = remaining[:idx] + remaining[idx + 1 :]
                exempt = (
                    min(request, max(floor_left, params.min_run_minutes)) if floor_left else 0.0
                )
                choices = (request, exempt) if _EPS < exempt < request - _EPS else (request,)
                for length in choices:
                    total_minutes = round(minutes + length, 8)
                    bucket = next_paths.setdefault((rest, total_minutes), {})
                    full = length >= request - _EPS
                    extra = length - exempt
                    for a, prefix in prefixes(previous, starts_for(length)):
                        b = a + length
                        total = quote(a, b)
                        if total is None:
                            continue
                        if cap is not None and total > (cap + _EPS) * length and extra > _EPS:
                            # Only the outstanding floor (rounded up to min_run)
                            # can be purchased above the cap.
                            tail = quote(a + exempt, b) if exempt else total
                            if tail is None or tail > (cap + _EPS) * extra:
                                continue
                        path = _CyclePath(
                            spans=(*prefix.spans, (a, b)),
                            before_deadline=prefix.before_deadline + max(0.0, min(b, limit) - a),
                            completed=prefix.completed + full,
                            cost=prefix.cost + total,
                        )
                        key = rank(path, total_minutes)
                        end = round(b, 8)
                        old = bucket.get(end)
                        if old is None or key < old[0]:
                            bucket[end] = (key, path)
                        if key < best_rank:
                            best, best_rank = path, key
        paths = {state: options for state, options in next_paths.items() if options}
        if not paths:
            break

    return best.spans


def plan_sequential(slots: list[Slot], params: LoadParams) -> list[Period]:
    """Find contiguous cycles, meeting daily minimum service before price ranking."""
    blocks = _sequential_blocks(params)
    mandatory = _mandatory_minutes(params)
    if not blocks and mandatory <= _EPS:
        return []
    win = _window_slots(slots, params.window)
    if not win:
        return []

    grid = _Grid(win, params)
    floor = params.min_service_minutes
    guard = max(params.min_separation_minutes, params.min_off_minutes)
    pinned_end = 0.0
    earliest = 0.0

    running = params.running_minutes
    if running > _EPS:
        # Fixed by the on-clock, even if delivered data lags or the element idles.
        # Minimum run and outstanding floor are exempt; the remaining suffix
        # of this active cycle stays subject to the live cap.
        cycle = blocks.pop(0) if blocks else 0.0
        run_len = params.run_minutes if params.run_minutes is not None else cycle
        wanted = min(max(0.0, run_len - running), cycle)
        exempt = max(mandatory, min(wanted, floor))
        pinned_end = grid.contiguous_from(0.0, max(mandatory, wanted))
        exempt = min(exempt, pinned_end)
        if (
            params.cap is not None
            and pinned_end > exempt + _EPS
            and grid.cost_between(exempt, pinned_end) / (pinned_end - exempt) > params.cap + _EPS
        ):
            pinned_end = exempt
        earliest = pinned_end + guard
    elif params.stopped_minutes is not None:
        earliest = max(0.0, guard - params.stopped_minutes)

    floor_left = max(0.0, floor - pinned_end)
    same_day_end = pinned_end
    if params.min_service_by is not None:
        same_day_end = max(0.0, min(pinned_end, grid.offset(params.min_service_by)))
    cycles = _place_cycles(
        grid,
        params,
        blocks,
        floor=floor_left,
        floor_by_deadline=max(0.0, floor - same_day_end),
        earliest=earliest,
        guard=guard,
    )
    if pinned_end > _EPS:
        cycles = ((0.0, pinned_end), *cycles)
    return [period for a, b in cycles for period in _merge(grid.take(a, b))]


def compute_plan(slots: list[Slot], params: LoadParams) -> list[Period]:
    """Dispatch to the right algorithm for the load's mode.

    ``INFORMATIONAL`` loads are scheduled exactly like ``SEQUENTIAL`` ones (the
    dishwasher case: find the cheapest contiguous block to *show*); the caller
    is responsible for not actuating them.
    """
    if params.mode is ScheduleMode.NON_SEQUENTIAL:
        periods = plan_non_sequential(slots, params)
    else:
        periods = plan_sequential(slots, params)
    if params.min_run_minutes or params.min_off_minutes:
        win = _window_slots(slots, params.window)
        costs = [effective_cost(s, params.draw_kw, params.solar_enabled) for s in win]

        def gap_cost(a: datetime, b: datetime) -> tuple[float, float]:
            return _interval_cost(win, costs, a, b)

        periods = enforce_min_run_off(
            periods,
            params.min_run_minutes,
            params.min_off_minutes,
            running_minutes=params.running_minutes,
            window_start=params.window[0],
            gap_cost=gap_cost,
        )
    return periods


def replan(current: list[Period], slots: list[Slot], params: LoadParams) -> list[Period]:
    """:func:`compute_plan`, staying with the ``current`` plan if that is as good."""
    return keep_plan(current, compute_plan(slots, params), slots, params)


@dataclass(frozen=True)
class _Job:
    """What a plan does and costs under the current prices, for comparing two plans."""

    periods: list[Period]
    minutes: float  # the quarter in progress counts whole, as in the planner
    in_time: float  # of which before the floor's deadline
    over_cap: float
    energy: float  # euros
    starts: float  # euros, the planning cost of every start


def _job(periods: list[Period], slots: list[Slot], params: LoadParams) -> _Job | None:
    """Measure ``periods``, or ``None`` when a part of them has no price."""
    win = _window_slots(slots, params.window)
    start = params.window[0].astimezone(UTC)
    kw = params.draw_kw
    kw = kw if kw is not None and math.isfinite(kw) and kw > 0 else 1.0
    priced: list[Period] = []
    minutes = in_time = over_cap = energy = 0.0
    for period in periods:
        picks = []
        for slot in win:
            a, b = max(slot.start, period.start), min(slot.end, period.end)
            if a < b:
                cost = effective_cost(slot, params.draw_kw, params.solar_enabled)
                source = _slot_source(slot, params.draw_kw, params.solar_enabled)
                picks.append(_Pick(a, b, cost, source))
        if abs(sum(pick.minutes for pick in picks) - period.minutes) > _EPS:
            return None
        for pick in picks:
            credit = pick.minutes
            if pick.start == start:
                credit += start.minute % QUANTUM_MINUTES + start.second / 60
                credit += start.microsecond / 60_000_000
            minutes += credit
            energy += pick.cost * kw * credit / 60
            if params.min_service_by is None or pick.end <= params.min_service_by:
                in_time += credit
            if params.cap is not None and pick.cost > params.cap + _EPS:
                over_cap += credit
        priced.extend(_merge(picks))
    starts = len(priced)
    if priced and params.running_minutes > _EPS and priced[0].start == start:
        starts -= 1
    return _Job(priced, minutes, in_time, over_cap, energy, starts * params.split_cost)


def keep_plan(
    current: list[Period], planned: list[Period], slots: list[Slot], params: LoadParams
) -> list[Period]:
    """What is left of the ``current`` plan, unless ``planned`` is clearly better.

    Near-equal options would otherwise trade places with every small change of
    the input. Only a plan that still does the same job is kept: as many minutes,
    as many of them before the floor's deadline and no more above the cap. Its
    cost is measured with today's prices, so what is given up never exceeds
    ``KEEP_PLAN_EUR``, however often it is kept.

    Loads with a minimum run or off time are always planned afresh: their planner
    shapes whole runs, and what is left of one may no longer be a legal run.
    """
    if not current or not planned or params.min_run_minutes > 0 or params.min_off_minutes > 0:
        return planned
    start, end = (t.astimezone(UTC) for t in params.window)
    if params.mode is ScheduleMode.NON_SEQUENTIAL:
        left = [
            replace(p, start=max(p.start, start), end=min(p.end, end))
            for p in current
            if p.end > start and p.start < end
        ]
        if (
            left
            and left[0].start == start
            and params.running_minutes <= _EPS
            and start.minute % QUANTUM_MINUTES + start.second / 60 > TAIL_DEADBAND_MINUTES
        ):
            # It should be running and isn't, and most of this quarter is gone.
            return planned
    else:
        left = _cycles_ahead(current, start, params)
        if (
            not left
            or left[-1].end > end
            or sorted(round(p.minutes, 3) for p in left)
            != sorted(round(p.minutes, 3) for p in planned)
        ):
            return planned
    mine, best = _job(left, slots, params), _job(planned, slots, params)
    if not mine or not mine.periods or best is None:
        return planned
    if (
        params.mode is not ScheduleMode.NON_SEQUENTIAL
        and params.cap is not None
        and any(p.avg_cost is None or p.avg_cost > params.cap + _EPS for p in mine.periods)
    ):
        return planned  # the cap counts for the average of a cycle
    floor = params.min_service_minutes
    saving = mine.energy + mine.starts - best.energy - best.starts
    if (
        abs(mine.minutes - best.minutes) >= TAIL_DEADBAND_MINUTES
        or min(mine.in_time, floor) < min(best.in_time, floor) - TAIL_DEADBAND_MINUTES
        or mine.over_cap > best.over_cap + _EPS
        or saving > min(KEEP_PLAN_EUR, KEEP_PLAN_SHARE * abs(best.energy)) + _EPS
    ):
        return planned
    return mine.periods


def _cycles_ahead(current: list[Period], start: datetime, params: LoadParams) -> list[Period]:
    """The planned cycles, if each can still run in full from its own start.

    One whose time has just come begins now: the relay needs a moment to answer,
    and giving up the plan in that moment would switch the load on and off again.
    """
    cycles = sorted(current, key=lambda p: p.start)
    late = (start - cycles[0].start).total_seconds() / 60
    if params.stopped_minutes is not None and (
        params.stopped_minutes + max(0.0, -late) < params.min_separation_minutes - _EPS
    ):
        return []  # a stop the plan didn't foresee: the pause after it isn't over
    if late > _EPS:
        if params.running_minutes > _EPS or late > TAIL_DEADBAND_MINUTES:
            return []
        first = replace(cycles[0], start=start, end=cycles[0].end + (start - cycles[0].start))
        if (
            len(cycles) > 1
            and first.end + timedelta(minutes=params.min_separation_minutes) > cycles[1].start
        ):
            return []
        cycles[0] = first
    return cycles


def _interval_cost(
    win: list[Slot], costs: list[float], a: datetime, b: datetime
) -> tuple[float, float]:
    """``(cost·minutes, covered minutes)`` of running through ``[a, b)``."""
    total = covered = 0.0
    for slot, cost in zip(win, costs, strict=True):
        lo, hi = max(slot.start, a), min(slot.end, b)
        if hi > lo:
            minutes = (hi - lo).total_seconds() / 60.0
            total += cost * minutes
            covered += minutes
    return total, covered


def enforce_min_run_off(
    periods: list[Period],
    min_run: float,
    min_off: float,
    *,
    running_minutes: float = 0.0,
    window_start: datetime | None = None,
    gap_cost: Callable[[datetime, datetime], tuple[float, float]] | None = None,
) -> list[Period]:
    """Bridge too-short off-gaps and drop too-short runs (compressor protection).

    A safety net: the planners already shape their selection around both
    limits, so on their output this is normally a no-op.

    Off-gaps shorter than ``min_off`` are filled (the load keeps running through
    them rather than short-cycling); any remaining period shorter than
    ``min_run`` is then dropped. A bridged gap is priced with ``gap_cost`` (the
    real slots it runs through) when given; without it the gap is assumed to
    cost the neighbours' blend, which understates it when it bridges dear slots.

    A period starting at ``window_start`` while the load is already running is
    the continuation of that run and is never dropped: its true length includes
    ``running_minutes``, and dropping it could only cut the run shorter still.
    """
    if not periods:
        return []
    ordered = sorted(periods, key=lambda p: p.start)
    merged = [Period(ordered[0].start, ordered[0].end, ordered[0].source, ordered[0].avg_cost)]
    for p in ordered[1:]:
        last = merged[-1]
        gap = (p.start - last.end).total_seconds() / 60.0
        if gap < min_off - _EPS:
            w_last, w_p = last.minutes, p.minutes
            cost_min, w_gap = gap_cost(last.end, p.start) if gap_cost and gap > 0 else (0.0, 0.0)
            total = w_last + w_p + w_gap
            last.avg_cost = (
                (last.avg_cost * w_last + p.avg_cost * w_p + cost_min) / total
                if total and last.avg_cost is not None and p.avg_cost is not None
                else None
            )
            last.source = last.source if last.source == p.source else RunSource.MIXED
            last.end = max(last.end, p.end)
        else:
            merged.append(Period(p.start, p.end, p.source, p.avg_cost))

    def continues_run(p: Period) -> bool:
        return (
            running_minutes > _EPS
            and window_start is not None
            and abs((p.start - window_start).total_seconds()) < 1.0
        )

    return [p for p in merged if p.minutes >= min_run - _EPS or continues_run(p)]


def merge_periods(periods: list[Period]) -> list[Period]:
    """Merge overlapping/adjacent periods (by time) into a minimal set.

    Used to fold a manual boost interval into the computed plan. ``avg_cost`` is
    a minutes-weighted blend of the merged inputs (good enough for display).
    """
    if not periods:
        return []
    ordered = sorted(periods, key=lambda p: p.start)
    merged = [Period(ordered[0].start, ordered[0].end, ordered[0].source, ordered[0].avg_cost)]
    for p in ordered[1:]:
        last = merged[-1]
        if p.start <= last.end:
            w_last, w_p = last.minutes, p.minutes
            total = w_last + w_p
            last.avg_cost = (
                (last.avg_cost * w_last + p.avg_cost * w_p) / total
                if total and last.avg_cost is not None and p.avg_cost is not None
                else None
            )
            last.source = last.source if last.source == p.source else RunSource.MIXED
            last.end = max(last.end, p.end)
        else:
            merged.append(Period(p.start, p.end, p.source, p.avg_cost))
    return merged
