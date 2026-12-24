"""One-shot flexible service. All planning inputs are snapshots, including for previews."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta

from . import engine, reserve
from .engine import Period
from .models import LoadConfig


def supported(cfg: LoadConfig) -> bool:
    """Only enable where extra quarters respect the appliance's cycle constraints."""
    return bool(
        cfg.controlled_entity
        and cfg.mode == engine.ScheduleMode.NON_SEQUENTIAL
        and not cfg.min_run_minutes
        and not cfg.min_off_minutes
    )


def overlap(periods, start, end):
    return sum(
        max(0, (min(end, p.end) - max(start, p.start)).total_seconds() / 60) for p in periods
    )


@dataclass(frozen=True)
class Request:
    created: datetime
    deadline: datetime
    baseline: float
    minutes: int | None
    charge_pct: float | None
    override_cap: bool = False
    delivered: float = 0
    measured_until: float = 0
    counter: float = 0
    counter_day: str = ""
    outcome: str | None = None
    final_pct: float | None = None

    @property
    def owed(self):
        return max(0, self.baseline + (self.minutes or 0) - self.delivered)

    def save(self):
        return {
            **asdict(self),
            "created": self.created.isoformat(),
            "deadline": self.deadline.isoformat(),
        }

    @classmethod
    def restore(cls, raw):
        if not raw:
            return None
        try:
            request = cls(
                **{**raw, **{k: datetime.fromisoformat(raw[k]) for k in ("created", "deadline")}}
            )
            if request.created.tzinfo and request.deadline.tzinfo:
                request.validate()
                return request
        except TypeError, ValueError, KeyError, OverflowError:
            pass
        return None

    def validate(self):
        if not self.created < self.deadline <= self.created + timedelta(hours=72):
            raise ValueError("Choose a future deadline within 72 hours")
        if (self.minutes is None) == (self.charge_pct is None):
            raise ValueError("Choose either extra minutes or a tank charge percentage")
        if self.minutes is not None and not (15 <= self.minutes <= 1440 and self.minutes % 15 == 0):
            raise ValueError("Choose 15 to 1440 extra minutes in 15-minute steps")
        if self.charge_pct is not None and not 0 < self.charge_pct <= 100:
            raise ValueError("Charge must be above 0 and at most 100%")
        if not all(
            math.isfinite(v) and v >= 0
            for v in (self.delivered, self.baseline, self.counter, self.measured_until)
        ):
            raise ValueError("Invalid runtime measurement")

    def record_counter(self, today, value):
        """Explicit delivered-today sensors reset at local midnight."""
        delta = value - self.counter if self.counter_day == today else value
        return replace(
            self, delivered=self.delivered + max(0, delta), counter=value, counter_day=today
        )


@dataclass(frozen=True)
class Inputs:
    cfg: LoadConfig
    now: datetime
    slots: list[engine.Slot]
    params: engine.LoadParams | None
    ordinary: list[Period]
    forecast: reserve.Forecast | None
    instant: datetime | None
    enabled: bool
    committed: datetime | None = None


def change(ctx, previous, now, counter, today, data, adjust=False):
    """Validate before committing anything, even for an area or device group."""
    if not supported(ctx.cfg):
        raise ValueError("Scheduled boost requires a controlled, flexible quarter-hour load")
    active = previous and not previous.outcome and previous.deadline > now
    if adjust or (active and not data.get("replace")):
        if not active or not previous.minutes or "minutes" not in data:
            raise ValueError("Replace the current goal or adjust an active runtime request")
        if "within_hours" in data or (
            data.get("deadline") and data["deadline"] != previous.deadline
        ):
            raise ValueError("Use replace to change the deadline")
        req = replace(
            previous,
            minutes=previous.minutes + data["minutes"],
            override_cap=data.get("override_cap", previous.override_cap),
        )
    else:
        deadline = data.get("deadline") or now + timedelta(hours=data.get("within_hours", 24))
        if deadline.tzinfo is None:
            raise ValueError("Include a timezone offset in the deadline")
        deadline = deadline.astimezone(UTC)
        if "charge_pct" in data and not ctx.forecast:
            raise ValueError("Charge needs an enabled, current tank forecast")
        req = Request(
            now,
            deadline,
            overlap(ctx.ordinary, now, deadline),
            data.get("minutes"),
            data.get("charge_pct"),
            data.get("override_cap", False),
            counter=counter,
            counter_day=today,
        )
    req.validate()
    return replace(req, minutes=int(req.minutes)) if req.minutes else req


def _extra(ctx, req):
    """Minimize energy plus starts for additional whole quarters around fixed runs."""
    p = ctx.params
    start, end = p.window
    # A midnight service deadline is an accounting boundary. For loads
    # without a restricted start, the next daily window begins directly.
    if not ctx.cfg.earliest:
        end = req.deadline
        if ctx.cfg.horizon_hours:
            end = min(end, ctx.now + timedelta(hours=ctx.cfg.horizon_hours))
    end = min(end, req.deadline)
    remaining = req.owed - overlap(ctx.ordinary, ctx.now, req.deadline)
    fixed = list(ctx.ordinary)
    extra = []
    pool = []
    for s in engine._window_slots(engine._quarter_slots(ctx.slots), (start, end)):
        if overlap(ctx.ordinary, s.start, s.end):
            continue
        price = engine.effective_cost(s, p.draw_kw, p.solar_enabled)
        period = Period(s.start, s.end, engine._slot_source(s, p.draw_kw, p.solar_enabled), price)
        if ctx.committed == s.end and s.start <= ctx.now and req.created < s.start:
            extra.append(period)
            fixed.append(period)
            remaining -= s.minutes
        elif (
            s.start > req.created
            and s.start >= ctx.now
            and s.minutes >= 15 - engine._EPS
            and (req.override_cap or p.cap is None or price <= p.cap)
        ):
            pool.append(period)
    if remaining < engine.TAIL_DEADBAND_MINUTES:
        return extra
    count = min(len(pool), math.ceil((remaining - engine._EPS) / 15))
    if not count:
        return extra
    starts = {s.start for s in fixed}
    ends = {s.end for s in fixed}
    penalty = p.split_cost if p.draw_kw else 0
    # Paths compare cost and then prefer earlier quarters on a tie. Joining a
    # following fixed period saves one start, bridging two saves one overall.
    paths = {(0, False): (0.0, 0)}
    prev = None
    for i, slot in enumerate(pool):
        nxt: dict[tuple[int, bool], tuple[float, int]] = {}
        for (used, on), (cost, bits) in paths.items():
            for take in (True, False):
                n = used + take
                if n > count or n + len(pool) - i - 1 < count:
                    continue
                total = cost
                if take:
                    joined = (on and prev == slot.start) or slot.start in ends
                    price = math.inf if slot.avg_cost is None else slot.avg_cost
                    total += price * (p.draw_kw or 1) / 4
                    total += penalty * (int(not joined) - int(slot.end in starts))
                key = (n, take)
                value = (total, 2 * bits - int(take))
                if key not in nxt or value < nxt[key]:
                    nxt[key] = value
        paths = nxt
        prev = slot.end
    mask = -min(paths.values())[1]
    return extra + [p for i, p in enumerate(reversed(pool)) if mask & (1 << i)]


def _difference(periods, ordinary, start, end):
    """Actual additions, including any parts touching a normal run."""
    result = []
    for p in periods:
        cursor, stop = max(start, p.start), min(end, p.end)
        for b in ordinary:
            if b.end <= cursor or b.start >= stop:
                continue
            if b.start > cursor:
                result.append(Period(cursor, b.start))
            cursor = max(cursor, b.end)
        if cursor < stop:
            result.append(Period(cursor, stop))
    return result


def _bill(periods, draw):
    values = [p.estimated_cost(draw) for p in periods]
    return None if None in values or not draw else sum(values)


def solve(ctx, req):
    """Return a merged plan, the small card response and any revised tank diagnostics."""
    periods = ctx.ordinary
    info = {}
    status = req.outcome
    baseline_pct = None
    projected = req.final_pct
    if not status:
        if not ctx.enabled or not supported(ctx.cfg):
            status = "paused"
        elif (
            not ctx.slots
            or not ctx.params
            or (
                not ctx.forecast
                and (req.charge_pct or (ctx.cfg.reserve_active and ctx.cfg.reserve_entity))
            )
        ):
            status = "waiting"
        elif ctx.forecast:
            periods, info = reserve.evaluate(
                ctx.forecast,
                ctx.slots,
                ctx.params,
                ctx.cfg.policy,
                ctx.now,
                ctx.instant,
                deadline=req.deadline,
                charge_pct=req.charge_pct,
                required_minutes=req.owed if req.minutes else None,
                override_cap=req.override_cap,
                allow_current=bool(ctx.committed),
                baseline_periods=ctx.ordinary,
            )
            baseline_pct = info.get("deadline_baseline_pct")
            projected = info.get("deadline_pct")
            if projected is None:
                status = "waiting"
                periods, info = ctx.ordinary, {}
        else:
            periods = engine.merge_periods(ctx.ordinary + _extra(ctx, req))
    extra = _difference(periods, ctx.ordinary, max(ctx.now, req.created), req.deadline)
    planned = sum(p.minutes for p in extra)
    remaining = min(req.minutes, req.owed) if req.minutes else None
    if status == "complete" and req.minutes:
        remaining = 0
    shortfall = info.get("deadline_shortfall_minutes")
    if req.minutes:
        shortfall = max(0, min(req.minutes, req.owed - overlap(periods, ctx.now, req.deadline)))
        if shortfall < engine.TAIL_DEADBAND_MINUTES:
            shortfall = 0
    if status == "complete":
        shortfall = 0
    if not status:
        status = "partial" if shortfall and shortfall > 0.01 else "scheduled"
    before, after = (_bill(ps, ctx.cfg.draw_kw) for ps in (ctx.ordinary, periods))
    cost = round(after - before, 4) if None not in (before, after) else None
    return (
        periods,
        {
            "status": status,
            "deadline": req.deadline.isoformat(),
            "minutes": req.minutes,
            "charge_pct": req.charge_pct,
            "override_cap": req.override_cap,
            "remaining_minutes": round(remaining, 2) if remaining is not None else None,
            "planned_minutes": round(planned, 2),
            "shortfall_minutes": round(shortfall, 2) if shortfall is not None else None,
            "baseline_pct": baseline_pct,
            "projected_pct": projected,
            "extra_cost": cost
            if status not in ("waiting", "paused", "expired", "complete")
            else None,
            "periods": [{"start": p.start.isoformat(), "end": p.end.isoformat()} for p in extra],
        },
        info,
    )


def marked_minutes(summary, period):
    if not summary:
        return 0
    return round(
        sum(
            overlap([period], datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"]))
            for p in summary["periods"]
        ),
        2,
    )
