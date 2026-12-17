"""Validate and evaluate a storage forecast without ever controlling a switch."""

from __future__ import annotations

from dataclasses import dataclass, replace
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
class Forecast:
    """All requirements are cumulative additional kWh, never daily targets."""

    charge: float
    capacity: float
    ready: float
    floor: float
    showers: int
    shower_kwh: float
    anchor_age: float | None
    quality: str
    away: bool
    urgent: bool
    requirements: tuple[tuple[datetime, float, str], ...]
    losses: tuple[tuple[datetime, float], ...]

    def loss_at(self, now, when):
        start, previous = now, 0.0
        for end, loss in self.losses:
            if end > when:
                return previous + (loss - previous) * max(0, (when - start) / (end - start))
            start, previous = end, loss
        return previous


def parse(data, target: str | None, now: datetime) -> Forecast | None:
    """Reject the entire snapshot on a bad timestamp, link, unit or value."""
    try:
        if not target or data["version"] != 1 or data["target_entity"] != target:
            return None
        stamp = _instant(data["generated_at"])
        if not -60 <= (now - stamp).total_seconds() <= 300:
            return None
        if data["quality"] not in ("normal", "degraded"):
            return None
        if not all(isinstance(data[key], bool) for key in ("away", "urgent")):
            return None
        capacity = _number(data["capacity_kwh"], 100000)
        floor, ready = _number(data["floor_pct"]), _number(data["ready_pct"])
        showers = _number(data["showers"], 100)
        age = data.get("anchor_age_hours")
        if capacity <= 0 or ready < floor or not showers.is_integer():
            return None
        if len(data["requirements"]) > 300 or not 0 < len(data["losses"]) <= 300:
            return None
        needs = []
        for point in data["requirements"]:
            by = _instant(point["by"])
            reason = point["reason"]
            if reason not in ("recovery", "calibration", "reserve"):
                return None
            if by > stamp + timedelta(hours=96) or (by < stamp and reason != "recovery"):
                return None
            amount = _number(point["kwh"], capacity * 10)
            if needs and (by < needs[-1][0] or amount < needs[-1][1]):
                return None
            if amount:
                needs.append((by, amount, reason))
        if data["urgent"] and not any(r == "recovery" for _, _, r in needs):
            return None
        losses = tuple(
            (_instant(row["by"]), _number(row["kwh"], capacity * 10)) for row in data["losses"]
        )
        if any(b <= a or y < x for (a, x), (b, y) in zip(losses, losses[1:], strict=False)):
            return None
        return Forecast(
            _number(data["charge_pct"]),
            capacity,
            ready,
            floor,
            int(showers),
            _number(data["shower_kwh"]),
            None if age is None else _number(age, 1_000_000),
            data["quality"],
            data["away"],
            data["urgent"],
            tuple(sorted(needs)),
            losses,
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        return None


def _cost(periods, draw):
    amounts = [p.estimated_cost(draw) for p in periods]
    return None if None in amounts else sum(amounts)


def _minutes(periods, now, by):
    return sum(max(0, (min(p.end, by) - max(now, p.start)).total_seconds() / 60) for p in periods)


def _fill_gap(periods, now, by, missing):
    """Fill the latest uncovered time, counting each earlier reservation once."""
    additions = []
    end = by
    for p in reversed(periods):
        if p.start >= end:
            continue
        if p.end < end:
            start = max(p.end, now, end - timedelta(minutes=missing))
            if start < end:
                additions.append(engine.Period(start, end, avg_cost=None))
                missing -= (end - start).total_seconds() / 60
        end = min(end, p.start)
        if missing <= 1e-6 or end <= now:
            break
    if missing > 1e-6 and end > now:
        additions.append(
            engine.Period(max(now, end - timedelta(minutes=missing)), end, avg_cost=None)
        )
    return engine.merge_periods([*periods, *additions])


def evaluate(forecast: Forecast, slots, params, baseline, now, boost_until=None):
    """Plan a separate candidate, including physical recovery when tariffs have gaps.

    Prior heating is in the tank balance. Only the normal daily target and floor
    use delivered-today. Never subtract it a second time from the reserve.
    """
    f = forecast
    draw = params.draw_kw
    # Reject implausibly tiny draw values at the conversion boundary.
    if not draw or draw < 0.001:
        return baseline, {"status": "unsupported"}
    end = params.window[1]
    requirements = [
        (by, kwh * 60 / draw, reason)
        for by, kwh, reason in f.requirements
        if by <= end or (f.urgent and reason == "recovery")
    ]
    urgent = next((minutes for _, minutes, why in requirements if why == "recovery"), 0)
    forced = now + timedelta(minutes=min(urgent, f.capacity * 60 / draw)) if f.urgent else now
    if boost_until:
        forced = max(forced, boost_until)
    forced = min(end, forced)
    deadlines = tuple((by, minutes) for by, minutes, _ in requirements)
    # Account for an explicit boost once in each comparison.
    reference = (
        engine.merge_periods([*baseline, engine.Period(now, boost_until)])
        if boost_until
        else baseline
    )
    candidate = baseline
    if deadlines and slots:
        candidate = engine.compute_plan(
            slots,
            replace(
                params, service_deadlines=deadlines, force_until=forced if forced > now else None
            ),
        )
    # A deadline whose remaining slack is exhausted may span a missing
    # tariff. Buy only the required part of the gap, never discretionary time.
    # Preserve the normal failsafe when the entire price feed disappears.
    if deadlines:
        for by, minutes in deadlines:
            if (by - now).total_seconds() <= minutes * 60:
                forced = max(
                    forced, now + timedelta(minutes=min(minutes, (end - now).total_seconds() / 60))
                )
        if (
            forced > now
            and _minutes(candidate, now, forced) + 1e-6 < (forced - now).total_seconds() / 60
        ):
            candidate = engine.merge_periods(
                [*candidate, engine.Period(now, forced, avg_cost=None)]
            )
        for by, minutes in deadlines:
            missing = minutes - _minutes(candidate, now, by)
            if missing > 1e-6 and now < by <= end:
                candidate = _fill_gap(candidate, now, by, missing)

    short = max([0.0] + [n - _minutes(candidate, now, by) for by, n in deadlines])
    status = "critical" if f.charge < f.floor else "shortfall" if short > 0.01 else "ok"
    by, _, reason = requirements[0] if requirements else (None, None, None)
    projected = next((max(now, p.start) for p in candidate if p.end > now), end)
    before, after = _cost(baseline, draw), _cost(candidate, draw)
    if boost_until:
        before = None  # forced runtime is priced separately when boosts are merged
    real_start = next((max(now, p.start) for p in baseline if p.end > now), end)
    if boost_until:
        real_start = now
    return candidate, {
        "status": status,
        "quality": f.quality,
        "anchor_age_hours": f.anchor_age,
        "charge_pct": round(f.charge, 1),
        "ready_pct": f.ready,
        "floor_pct": f.floor,
        "showers": f.showers,
        "after_showers_pct": round(
            max(0, f.charge - 100 * f.showers * f.shower_kwh / f.capacity), 1
        ),
        "projected_low_pct": round(
            max(0, f.charge - 100 * f.loss_at(now, projected) / f.capacity), 1
        ),
        "baseline_low_pct": round(
            max(0, f.charge - 100 * f.loss_at(now, real_start) / f.capacity), 1
        ),
        "baseline_shortfall_minutes": round(
            max([0.0] + [n - _minutes(reference, now, due) for due, n in deadlines]), 1
        ),
        "next_deadline": by.isoformat() if by else None,
        "reason": reason,
        "extra_cost": None if before is None or after is None else round(after - before, 4),
        "shortfall_minutes": round(short, 1),
        "periods": [{"start": p.start.isoformat(), "end": p.end.isoformat()} for p in candidate],
    }
