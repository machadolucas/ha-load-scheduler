"""Parse solar-production forecast entities into per-slot available energy.

Supports Solcast (``detailedForecast`` / ``detailedHourly``: a list of
``{period_start, pv_estimate}`` where ``pv_estimate`` is the **average power in
kW** over the period) and a generic ``forecast`` list. Pure (operates on
attribute dicts), normalised to UTC. A forecast period's energy is integrated
onto the scheduling slots it overlaps, so a 30-min Solcast period feeds the two
15-min price slots beneath it.

Confirmed against live Solcast data: summing ``pv_estimate × period_hours`` over
a day equals the sensor's daily-total kWh, i.e. ``pv_estimate`` is power, not
energy.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from math import isfinite

from .engine import LoadParams, ScheduleMode, Slot, _window_slots

_FORECAST_ATTRS = ["detailedForecast", "detailedHourly", "forecast", "watts"]
_START_KEYS = ["period_start", "start", "time", "datetime", "from"]
# Power keys, with the divisor to convert the value to kW.
_POWER_KEYS: dict[str, float] = {
    "pv_estimate": 1.0,
    "power_kw": 1.0,
    "power": 1.0,
    "value": 1.0,
    "watts": 1000.0,
    "power_w": 1000.0,
}


@dataclass(frozen=True)
class SolarFit:
    """Compare final day-ahead estimates with measured daily production (kWh)."""

    days: int = 0
    predicted: float = 0
    actual: float = 0

    @property
    def factor(self) -> float:
        if self.days < 2 or self.predicted < 0.5:
            return 1.0
        return min(1.0, self.actual / self.predicted)


def fit_daily_production(reference, production, tz, today, days) -> SolarFit:
    """Pair completed local dates only. Never carry a reading through a missing day."""

    def daily(rows, offset):
        values: dict[date, float] = {}
        for state in rows:
            local = state.last_updated.astimezone(tz)
            day = local.date() + timedelta(days=offset)
            if not 1 <= (today - day).days <= days:
                continue
            # A midnight rollover or a stale overnight counter is not a daily total.
            if local.hour < (12 if offset else 3):
                continue
            values.pop(day, None)
            unit = state.attributes.get("unit_of_measurement")
            if (
                unit not in ("kWh", "Wh")
                or state.attributes.get("stale")
                or state.attributes.get("dataCorrect") is False
            ):
                continue
            try:
                value = float(state.state)
            except TypeError, ValueError:
                continue
            if isfinite(value) and value >= 0:
                values[day] = value / (1000 if unit == "Wh" else 1)
        return values

    predicted = daily(reference, 1)
    actual = daily(production, 0)
    pairs = [d for d in actual if predicted.get(d, 0) > 0]
    return SolarFit(len(pairs), sum(predicted[d] for d in pairs), sum(actual[d] for d in pairs))


class SolarFormatError(ValueError):
    """Raised when a solar entity's attributes can't be understood."""


@dataclass(frozen=True)
class SolarPeriod:
    """A forecast period with its average power in kW."""

    start: datetime
    end: datetime
    power_kw: float


def _parse_dt(value: object) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        raise SolarFormatError(f"unparseable period start: {value!r}")
    if dt.tzinfo is None:
        raise SolarFormatError(f"period start is not timezone-aware: {value!r}")
    return dt.astimezone(UTC)


def parse_solar(attributes: dict) -> list[SolarPeriod]:
    """Normalise a solar entity's attributes into UTC ``SolarPeriod``s."""
    attr = next((a for a in _FORECAST_ATTRS if a in attributes), None)
    if attr is None:
        raise SolarFormatError("no recognised solar forecast attribute")
    items = attributes.get(attr) or []
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise SolarFormatError(f"attribute {attr!r} is not a list of dicts")

    sample = items[0]
    start_key = next((k for k in _START_KEYS if k in sample), None)
    power_key = next((k for k in _POWER_KEYS if k in sample), None)
    if start_key is None or power_key is None:
        raise SolarFormatError("could not find start/power keys in forecast items")
    divisor = _POWER_KEYS[power_key]

    # Malformed items (a null estimate, a bad timestamp, a missing key) are
    # skipped rather than failing the whole forecast — and with it the refresh.
    # Period ends come from every item with a usable start, estimate or not, so
    # a missing estimate is a gap rather than the previous period stretched
    # across it (which would invent surplus).
    parsed: list[tuple[datetime, float | None]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            start = _parse_dt(it.get(start_key))
        except SolarFormatError, TypeError, ValueError:
            continue
        value = it.get(power_key)
        power: float | None = None
        if value is not None and not isinstance(value, bool):
            try:
                estimate = float(value) / divisor
            except OverflowError, TypeError, ValueError:
                pass
            else:
                if isfinite(estimate):
                    power = estimate
        parsed.append((start, power))
    if not any(p[1] is not None for p in parsed):
        raise SolarFormatError(f"no usable items in {attr!r}")
    parsed.sort(key=lambda p: p[0])
    starts = [p[0] for p in parsed]
    # Most common gap → assumed period length for the final item.
    gaps: dict[float, int] = {}
    for a, b in zip(starts, starts[1:], strict=False):
        secs = (b - a).total_seconds()
        if secs > 0:
            gaps[secs] = gaps.get(secs, 0) + 1
    default = (
        timedelta(seconds=max(gaps, key=lambda secs: gaps[secs])) if gaps else timedelta(minutes=30)
    )

    periods: list[SolarPeriod] = []
    for i, (start, power_kw) in enumerate(parsed):
        if i + 1 < len(parsed) and parsed[i + 1][0] == start:
            continue  # duplicate start: keep the last, which ends the next one
        if power_kw is None:
            continue
        end = starts[i + 1] if i + 1 < len(starts) else start + default
        periods.append(SolarPeriod(start=start, end=end, power_kw=power_kw))
    return periods


def merge_solar(*period_lists: list[SolarPeriod]) -> list[SolarPeriod]:
    """Join forecast windows without counting their overlap twice."""
    by_start: dict[datetime, SolarPeriod] = {}
    for periods in period_lists:
        for period in periods:
            by_start.setdefault(period.start, period)
    merged: list[SolarPeriod] = []
    for period in sorted(by_start.values(), key=lambda p: p.start):
        start = max(period.start, merged[-1].end) if merged else period.start
        if start < period.end:
            merged.append(replace(period, start=start))
    return merged


def available_kwh_by_slot(
    periods: list[SolarPeriod], slots: list[Slot], *, max_power_kw: float | None = None
) -> dict[datetime, float]:
    """Energy (kWh) forecast to be produced during each slot, by slot start.

    Integrates each overlapping forecast period's power across the slot. Both
    lists are swept in start order, so this is linear rather than slots ×
    periods (it runs on every refresh over a multi-day horizon). Cap each
    overlap to the load's draw when pricing a run: excess from a brief PV pulse
    cannot cover imports elsewhere in the slot.
    """
    ordered = sorted(periods, key=lambda p: p.start)
    result: dict[datetime, float] = {}
    lo = 0
    for slot in sorted(slots, key=lambda s: s.start):
        # Periods that ended before this slot can't overlap any later slot.
        while lo < len(ordered) and ordered[lo].end <= slot.start:
            lo += 1
        energy = 0.0
        j = lo
        while j < len(ordered) and ordered[j].start < slot.end:
            p = ordered[j]
            overlap = (min(slot.end, p.end) - max(slot.start, p.start)).total_seconds()
            if overlap > 0:
                power = p.power_kw if max_power_kw is None else min(p.power_kw, max_power_kw)
                energy += power * (overlap / 3600.0)
            j += 1
        result[slot.start] = energy
    return result


def interval_parts(
    start: datetime, end: datetime, boundaries: list[datetime]
) -> Iterator[tuple[datetime, datetime]]:
    """Split an interval at the strictly interior edges in a sorted timeline."""
    if start < end:
        left = bisect_right(boundaries, start)
        right = bisect_left(boundaries, end)
        yield from pairwise([start, *boundaries[left:right], end])


def slots_for_plan(
    slots: list[Slot], quarters: list[Slot], surplus: list[SolarPeriod], params: LoadParams
) -> list[Slot]:
    """Price the load's legal candidates against the remaining solar timeline."""
    non_sequential = params.mode is ScheduleMode.NON_SEQUENTIAL
    # When only min_off is set, the engine derives the size of a run from
    # the native price slots. Keep their geometry even at window edges.
    preserve_unit = non_sequential and params.min_off_minutes and not params.min_run_minutes
    if non_sequential and not (params.min_off_minutes or params.min_run_minutes):
        # A solar edge inside a quarter changes its price, never its run length.
        slots = quarters
    elif not non_sequential:
        edges = {t for period in surplus for t in (period.start, period.end)}
        for left, right in pairwise(surplus):
            if left.end == right.start and left.power_kw == right.power_kw:
                edges.discard(right.start)
        boundaries = sorted(edges)
        slots = [
            replace(slot, start=start, end=end)
            for slot in slots
            for start, end in interval_parts(slot.start, slot.end, boundaries)
        ]
    clipped = _window_slots(slots, params.window)
    excess = available_kwh_by_slot(surplus, clipped, max_power_kw=params.draw_kw)
    if not preserve_unit:
        return [replace(slot, excess_kwh=excess[slot.start]) for slot in clipped]

    # The engine will clip these original slots to the window. Invert that
    # uniform scaling so the clipped candidate gets exactly its own surplus.
    window_start, window_end = (edge.astimezone(UTC) for edge in params.window)
    return [
        replace(
            slot,
            excess_kwh=excess[start] * ((slot.end - slot.start) / (end - start)),
        )
        for slot in slots
        if (start := max(window_start, slot.start)) < (end := min(window_end, slot.end))
    ]
