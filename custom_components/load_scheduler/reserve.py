"""Plan one stored-energy trajectory using a linked loss forecast."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import engine


def _instant(value: str) -> datetime:
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError("reserve times must be offset-aware")
    return when.astimezone(UTC)


def _number(value, maximum=100.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= maximum:
        raise ValueError("invalid reserve value")
    return float(value)


@dataclass(frozen=True)
class Policy:
    """User-adjustable preferences. Percentages describe the whole tank."""

    emergency_pct: float = 20
    comfort_pct: float = 30
    full_pct: float = 100
    calibration_days: float = 7
    split_cost: float = 0.05
    tank_steps_per_quarter: float = 8

    @classmethod
    def from_config(cls, data):
        return cls(**{name: float(data[name]) for name in cls.__annotations__ if name in data})

    def valid(self):
        return (
            0 < self.emergency_pct < self.comfort_pct <= self.full_pct <= 100
            and 1 <= self.calibration_days <= 30
            and 0 <= self.split_cost <= 5
            and 2 <= self.tank_steps_per_quarter <= 16
            and self.tank_steps_per_quarter % 1 == 0
        )


@dataclass(frozen=True)
class Forecast:
    generated: datetime
    charge: float
    capacity: float
    floor: float
    showers: int
    shower_kwh: float
    anchor_age: float
    quality: str
    away: bool
    occupied: datetime | None
    losses: tuple[tuple[datetime, float], ...]

    def occupied_at(self, when):
        return not self.away or (self.occupied is not None and when >= self.occupied)

    def loss_at(self, when):
        start, previous = self.losses[0]
        for end, loss in self.losses[1:]:
            if end > when:
                return previous + (loss - previous) * max(0, (when - start) / (end - start))
            start, previous = end, loss
        return previous


def parse(data, target: str | None, now: datetime) -> Forecast | None:
    """Reject the entire snapshot on a bad timestamp, link, unit or value."""
    try:
        if not target or data["version"] != 2 or data["target_entity"] != target:
            return None
        stamp = _instant(data["generated_at"])
        if not -60 <= (now - stamp).total_seconds() <= 300:
            return None
        if data["quality"] not in ("normal", "degraded") or not isinstance(data["away"], bool):
            return None
        capacity = _number(data["capacity_kwh"], 100000)
        showers = _number(data["showers"], 100)
        if capacity <= 0 or not showers.is_integer() or not 2 <= len(data["losses"]) <= 300:
            return None
        losses = tuple(
            (_instant(row["by"]), _number(row["kwh"], capacity * 10)) for row in data["losses"]
        )
        if losses[0] != (stamp, 0) or not now < losses[-1][0] <= stamp + timedelta(hours=72):
            return None
        if any(b <= a or y < x for (a, x), (b, y) in zip(losses, losses[1:], strict=False)):
            return None
        return Forecast(
            stamp,
            _number(data["charge_pct"]),
            capacity,
            _number(data["floor_pct"]),
            int(showers),
            _number(data["shower_kwh"]),
            _number(data["anchor_age_hours"], 1_000_000),
            data["quality"],
            data["away"],
            _instant(data["occupied_at"]) if data["occupied_at"] is not None else None,
            losses,
        )
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
        return None


# Cost of spending one hour one kWh below the preferred buffer. Waiting five
# hours for a 5 cent/kWh discount is worthwhile while comfort is protected.
_BUFFER_COST = 0.009
_COMFORT_COST = 1.0
_QUARTER = timedelta(minutes=15)


@dataclass(frozen=True)
class Step:
    start: datetime
    end: datetime
    cost: float | None
    buy: float | None
    source: engine.RunSource
    loss: float
    forced: bool

    @property
    def hours(self):
        return (self.end - self.start).total_seconds() / 3600


def _steps(f, slots, params, now, boost_until):
    """Include unknown prices explicitly. Only forced or emergency time can use them."""
    end = min(params.window[1], f.losses[-1][0])
    priced = engine._window_slots(engine._quarter_slots(slots), (now, end))
    if priced:
        end = min(end, priced[-1].end)
    else:
        end = min(end, now + _QUARTER)
    cursor = now
    i = 0
    loss = f.loss_at(now)
    while cursor < end:
        while i < len(priced) and priced[i].end <= cursor:
            i += 1
        slot = priced[i] if i < len(priced) else None
        if slot and slot.start <= cursor:
            until = min(end, slot.end)
            cost = engine.effective_cost(slot, params.draw_kw, params.solar_enabled)
            source = engine._slot_source(slot, params.draw_kw, params.solar_enabled)
        else:
            until = min(cursor + _QUARTER, slot.start if slot else end)
            cost, source = None, engine.RunSource.GRID
        forced = bool(
            params.running_minutes
            and params.finish_quarter_until
            and cursor < params.finish_quarter_until
        )
        if boost_until and cursor < boost_until:
            until = min(until, boost_until)
            forced = True
        total = f.loss_at(until)
        yield Step(
            cursor,
            until,
            cost,
            slot.buy if cost is not None else None,
            source,
            total - loss,
            forced,
        )
        loss = total
        cursor = until


def _choose(steps, params, policy, f, ready, due, initial):
    """Shortest path over time, stored kWh, relay state and calibration.

    Group nearby energy levels at a fraction of a purchased quarter.
    Coarse grouping can hide useful energy left after thermostat clipping.
    Keep the actual energy (including clipped starts and thermostat saturation)
    on each path. The bit mask reconstructs the one winning schedule.
    """
    draw = params.draw_kw
    bins_per_kwh = 4 * policy.tank_steps_per_quarter / draw
    unit = f.capacity / 100
    emergency = policy.emergency_pct * unit
    comfort = policy.comfort_pct * unit
    full = policy.full_pct * unit
    running = params.running_minutes > 0
    floor = (
        params.min_service_minutes
        if params.min_service_minutes >= engine.TAIL_DEADBAND_MINUTES
        else 0
    )
    midnight = params.min_service_by or steps[-1].end
    calibrate = due <= steps[-1].end
    # A deadline in the middle of a tariff interval uses the last complete
    # interval before it. If already overdue, recover at the first opportunity.
    deadline = max((s.end for s in steps if s.end <= due), default=steps[0].end)

    # A full tank can spend an entire quarter powered without delivering
    # a minute of heat. Defer that service while there are enough *priced*
    # minutes before the deadline. Gaps cannot make a later start feasible.
    def service_minutes(step):
        minutes = step.hours * 60
        if step.end > midnight or step.cost is None or minutes < engine.TAIL_DEADBAND_MINUTES:
            return 0
        return minutes

    later_minutes = sum(map(service_minutes, steps)) if floor else 0
    quarter_kwh = draw * engine.QUANTUM_MINUTES / 60
    # (score, energy, minutes still owed today, selected intervals)
    paths = {(0, running, False, floor): (0.0, initial, floor, 0)}
    for index, s in enumerate(steps):
        hours = s.hours
        energy = hours * draw
        occupied = f.occupied_at(s.end)
        price = s.cost
        eligible = price is not None and (
            (index == 0 and running)
            or hours * 60
            >= (engine.TAIL_DEADBAND_MINUTES if index else 15 - engine.TAIL_DEADBAND_MINUTES)
        )
        if floor:
            later_minutes -= service_minutes(s)
        next_paths = {}
        for (_, was_on, calibrated, _), (score, stored, owed, mask) in paths.items():
            urgent = occupied and stored <= emergency
            forced = s.forced or urgent
            needs_anchor = calibrate and not calibrated
            for on in (True,) if forced else (False, True):
                amount = stored - s.loss
                value = score
                remaining = owed
                if on:
                    if not forced and not (eligible and (stored < full or owed or needs_anchor)):
                        continue
                    if (
                        not forced
                        and params.cap is not None
                        and price > params.cap
                        and not owed
                        and not (occupied and amount < comfort)
                        and not needs_anchor
                    ):
                        continue
                    if (
                        owed
                        and not forced
                        and not needs_anchor
                        and amount >= ready
                        and f.capacity - stored < quarter_kwh
                        and later_minutes >= owed
                    ):
                        continue
                    amount += energy
                    remaining = max(0, owed - hours * 60)
                    value += (price or 0) * energy
                    if not was_on:
                        value += policy.split_cost
                # Allow two minutes at the thermostat for confirmation.
                hit = calibrated or (on and amount >= f.capacity + draw / 30)
                # Daily service and a due calibration outrank savings. Using a
                # penalty retains the best feasible path when time is short.
                if remaining and s.end >= midnight:
                    value += remaining * 100
                    remaining = 0
                if needs_anchor and not hit and s.end >= deadline:
                    value += 100 * max(0, f.capacity + draw / 30 - amount)
                amount = min(f.capacity, max(0, amount))
                if occupied:
                    value += hours * (
                        _COMFORT_COST * max(0, comfort - amount)
                        + _BUFFER_COST * max(0, ready - amount)
                    )
                key = (round(amount * bins_per_kwh), on, hit and calibrate, round(remaining, 3))
                if key not in next_paths or value < next_paths[key][0]:
                    next_paths[key] = (value, amount, remaining, mask | (int(on) << index))
        paths = next_paths
    # Give usable heat remaining at the horizon a conservative replacement
    # value. Avoid draining at the edge or buying a whole tank at the last tick.
    prices = sorted(s.cost for s in steps if s.cost is not None)
    replacement = max(0, prices[len(prices) // 4]) if prices else 0

    def final(path):
        value, amount, owed, _ = path
        # Credit additional stored heat only at a discount to the cheaper
        # quartile, leaving headroom when another cheap window is likely.
        credit = min(amount, ready) + 0.75 * max(0, min(amount, full) - ready)
        return value + owed * 100 - replacement * credit

    return min(paths.values(), key=final)[3]


def evaluate(f: Forecast, slots, params, policy, now, boost_until=None):
    """Plan directly from the tank balance. Delivered time only offsets daily service."""
    steps = list(_steps(f, slots, params, now, boost_until))
    unit = f.capacity / 100
    ready = min(
        policy.full_pct * unit,
        max(policy.comfort_pct * unit, f.floor * unit + f.showers * f.shower_kwh),
    )
    due = f.generated + timedelta(hours=24 * policy.calibration_days - f.anchor_age)
    stored = max(0, f.charge * unit - f.loss_at(now))
    mask = _choose(steps, params, policy, f, ready, due, stored)
    points = []
    periods = []
    low = stored
    shortfall = 0
    for i, s in enumerate(steps):
        on = bool(mask & (1 << i))
        points.append(
            {
                "at": s.start.isoformat(),
                "charge_pct": round(stored / unit, 1),
                "buy": s.buy,
                "heating": on,
            }
        )
        if not periods:
            low = min(low, stored)
        if on:
            periods.append(engine.Period(s.start, s.end, s.source, s.cost))
        stored = max(0, min(f.capacity, stored - s.loss + (s.hours * params.draw_kw if on else 0)))
        if f.occupied_at(s.end):
            shortfall = max(shortfall, policy.comfort_pct * unit - stored)
    points.append(
        {
            "at": steps[-1].end.isoformat(),
            "charge_pct": round(stored / unit, 1),
            "buy": None,
            "heating": False,
        }
    )
    if not periods:
        low = min(low, stored)
    critical = f.occupied_at(now) and f.charge <= policy.emergency_pct
    reason = (
        "recovery"
        if critical or low < policy.comfort_pct * unit
        else "reserve"
        if low < ready
        else "calibration"
        if due <= steps[-1].end
        else "economy"
    )
    return engine.merge_periods(periods), {
        "status": "critical" if critical else "shortfall" if shortfall > 0 else "ok",
        "quality": f.quality,
        "anchor_age_hours": f.anchor_age,
        "charge_pct": round(f.charge, 1),
        "ready_pct": round(ready / unit, 1),
        "floor_pct": f.floor,
        "showers": f.showers,
        "shower_use_pct": round(f.showers * f.shower_kwh / unit, 1),
        "full_pct": policy.full_pct,
        "calibration_days": policy.calibration_days,
        "comfort_pct": policy.comfort_pct,
        "emergency_pct": policy.emergency_pct,
        "split_cost": policy.split_cost,
        "tank_steps_per_quarter": policy.tank_steps_per_quarter,
        "after_showers_pct": round(max(0, f.charge - f.showers * f.shower_kwh / unit), 1),
        "projected_low_pct": round(low / unit, 1),
        "reason": reason,
        "next_deadline": None,
        "calibration_due": due.isoformat(),
        "shortfall_minutes": round(shortfall * 60 / params.draw_kw, 1),
        "explanation": {
            "recovery": "Restoring comfort first. Later quarters use the price forecast.",
            "reserve": "Balancing the shower reserve against cheaper heating later.",
            "calibration": "Allowing a full charge before the next calibration is due.",
            "economy": "The estimated reserve allows waiting for lower prices.",
        }[reason],
        "projection": points,
    }
