"""Normalise heterogeneous price-forecast entities into a common slot list.

Different price integrations expose their forecast completely differently
(Nord Pool, ENTSO-e, the user's ``nordpool_fi_day_ahead`` template, …). This
module auto-detects the shape and returns a uniform list of :class:`ForecastSlot`
(tz-aware ``start``/``end`` + ``buy`` and optional ``sell``), which the
coordinator then turns into :class:`engine.Slot` (adding solar excess).

Design choice mirroring the engine: the parsing core is **pure** and operates on
a plain attributes ``dict`` (no Home Assistant import), so it is unit-testable in
isolation. The thin ``slots_from_state`` wrapper adapts an HA ``State``.

Supported attribute layouts (auto-detected, in order):

* combined buy+sell items under ``data_today`` / ``data_tomorrow``
  (the user's day-ahead template: ``{start, end, buy, sell}``);
* split today/tomorrow lists: ``raw_today``/``raw_tomorrow`` (Nord Pool),
  ``prices_today``/``prices_tomorrow``, ``today_interval_prices``/…;
* a single list under ``prices`` / ``data`` / ``forecast`` (ENTSO-e etc.).

A matching ``*_yesterday`` list is read too when present. Feeds anchored to the
*market* day rather than the local one (Nord Pool's delivery day is CET/CEST, so
in Helsinki it starts at 01:00) keep the slots covering the first local hour of
the day in that list; ignoring it left the scheduler blind from 00:00 to 01:00.

Per-item keys are detected from a small candidate set; ``start`` may be an ISO
string or a ``datetime``. An explicit ``end`` takes precedence. An inferred
end uses the feed's cadence and stops at the next known start at the latest.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any

# Attribute name triples: the *previous* day's list, the *today* list and the
# matching *tomorrow* list. The previous-day list matters because a feed can be
# anchored to a market day rather than the local one: Nord Pool's delivery day is
# CET/CEST-based, which in Helsinki starts at 01:00, so between local midnight
# and 01:00 the slots covering *now* still live in yesterday's list.
_SPLIT_ATTR_TRIPLES: list[tuple[str, str, str]] = [
    ("data_yesterday", "data_today", "data_tomorrow"),
    ("raw_yesterday", "raw_today", "raw_tomorrow"),
    ("prices_yesterday", "prices_today", "prices_tomorrow"),
    ("yesterday_interval_prices", "today_interval_prices", "tomorrow_interval_prices"),
]
# Attribute names that hold a single combined list (today + tomorrow together).
_SINGLE_ATTRS: list[str] = ["prices", "data", "forecast"]

_START_KEYS = ["start", "time", "hour", "start_time", "datetime", "period_start"]
_END_KEYS = ["end", "end_time"]
_BUY_KEYS = ["buy", "value", "price", "price_ct_per_kwh", "electricity_price"]
_SELL_KEYS = ["sell", "sell_price"]


@dataclass(frozen=True)
class ForecastSlot:
    """One normalised price slot. ``sell`` is ``None`` when not provided."""

    start: datetime
    end: datetime
    buy: float
    sell: float | None = None
    upside: float | None = None

    def margin(self, ceiling: float, risk_pct: float | None) -> float:
        """Use a share of the P90 upside, falling back to the fixed margin."""
        if risk_pct is None or self.upside is None:
            return ceiling
        return min(ceiling, self.upside * risk_pct / 100)


@dataclass(frozen=True)
class FormatSpec:
    """Detected layout of a price entity's attributes."""

    today_attr: str
    tomorrow_attr: str | None
    start_key: str
    buy_key: str
    sell_key: str | None
    end_key: str | None
    yesterday_attr: str | None = None


class PriceFormatError(ValueError):
    """Raised when a price entity's attributes can't be understood."""


def buy_price_at(slots: list[ForecastSlot], now: datetime) -> float | None:
    """Read the current interval only; never extend a cheap price into a gap."""
    return next((s.buy for s in slots if s.start <= now < s.end and isfinite(s.buy)), None)


def keep_on_at_price(buy: float | None, threshold: float | None) -> bool:
    """An optional inclusive buy-price override, independent of solar or targets."""
    return (
        buy is not None
        and threshold is not None
        and isfinite(buy)
        and isfinite(threshold)
        and buy <= threshold
    )


def _first_present(keys: list[str], item: dict) -> str | None:
    return next((k for k in keys if k in item), None)


def detect_format(attributes: dict) -> FormatSpec:
    """Work out where the forecast lives and which keys to read.

    Raises :class:`PriceFormatError` if no known layout matches.
    """
    today_attr: str | None = None
    tomorrow_attr: str | None = None
    yesterday_attr: str | None = None

    for yesterday, today, tomorrow in _SPLIT_ATTR_TRIPLES:
        if today in attributes:
            today_attr, tomorrow_attr = today, tomorrow
            yesterday_attr = yesterday if yesterday in attributes else None
            break
    if today_attr is None:
        today_attr = next((a for a in _SINGLE_ATTRS if a in attributes), None)
        tomorrow_attr = None

    if today_attr is None:
        raise PriceFormatError("no recognised forecast attribute found")

    # A missing or malformed first row should not blind a feed whose later
    # rows still describe its layout. Check yesterday first for market-day feeds.
    rows = _forecast_rows(attributes, (yesterday_attr, today_attr, tomorrow_attr))
    items = [item for item in rows if isinstance(item, dict)]
    for item in items:
        start_key = _first_present(_START_KEYS, item)
        buy_key = _first_present(_BUY_KEYS, item)
        if start_key is not None and buy_key is not None:
            break
    else:
        raise PriceFormatError("could not find start/value keys in forecast items")

    # Preserve the format's key precedence from the first matching row,
    # then look for optional fields it may have omitted.
    matching = [row for row in items if start_key in row]
    sell_key = next(
        (key for row in matching if (key := _first_present(_SELL_KEYS, row)) is not None), None
    )
    end_key = next(
        (key for row in matching if (key := _first_present(_END_KEYS, row)) is not None), None
    )
    return FormatSpec(
        today_attr=today_attr,
        tomorrow_attr=tomorrow_attr,
        start_key=start_key,
        buy_key=buy_key,
        sell_key=sell_key,
        end_key=end_key,
        yesterday_attr=yesterday_attr,
    )


def _forecast_rows(attributes: dict, attr_names: tuple[str | None, ...]) -> list[object]:
    """Combine the usable lists in source order without repeating a list."""
    rows: list[object] = []
    for attr in dict.fromkeys(attr_names):
        if attr is not None and isinstance(items := attributes.get(attr), (list, tuple)):
            rows.extend(items)
    return rows


def _parse_dt(value: object) -> datetime:
    """Parse an ISO string / pass through a ``datetime``, normalised to **UTC**.

    Normalising to UTC here is what keeps the engine DST-correct: all downstream
    arithmetic (``+timedelta``, subtraction) then runs in a zone without DST, so
    a slot that straddles a transition is still its true real-time length.
    Display/actuation converts back to local at the entity layer.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        raise PriceFormatError(f"unparseable start value: {value!r}")
    if dt.tzinfo is None:
        raise PriceFormatError(f"start time is not timezone-aware: {value!r}")
    return dt.astimezone(UTC)


def _infer_slot_length(starts: list[datetime], explicit_lengths: list[timedelta]) -> timedelta:
    """Use the dominant cadence, preferring shorter lengths on a tie.

    Known interval lengths provide extra evidence: a jump in starts can also
    mean that a row is absent and does not by itself prove a longer tariff.
    """
    lengths = Counter(explicit_lengths)
    lengths.update(b - a for a, b in zip(starts, starts[1:], strict=False))
    if not lengths:
        return timedelta(minutes=15)
    return min(lengths, key=lambda length: (-lengths[length], length))


# Buy keys whose values are in cents; the engine works in €/kWh, so a feed that
# says "ct" in its key is scaled rather than read 100× too expensive.
_CENT_KEYS = {"price_ct_per_kwh"}


def _to_float(value: Any) -> float | None:
    """A finite price as a float, or ``None`` for a missing/invalid value."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except TypeError, ValueError, OverflowError:
        return None
    return price if isfinite(price) else None


def _parse_list(items: list[object], spec: FormatSpec) -> list[ForecastSlot]:
    """Turn raw items into sorted, disjoint slots, leaving unpriced time uncovered."""
    scale = 0.01 if spec.buy_key in _CENT_KEYS else 1.0
    parsed: dict[datetime, tuple[datetime | None, float | None, float | None]] = {}
    upside: dict[datetime, float] = {}
    starts: set[datetime] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            start = _parse_dt(item.get(spec.start_key))
        except ValueError, OverflowError:
            continue
        starts.add(start)
        if start in parsed:
            continue  # keep the first copy, matching list order

        try:
            raw_end = item.get(spec.end_key) if spec.end_key else None
            end = _parse_dt(raw_end) if raw_end is not None else None
        except ValueError, OverflowError:
            continue
        if end is not None and end <= start:
            continue

        buy = _to_float(item.get(spec.buy_key))
        sell = _to_float(item.get(spec.sell_key)) if spec.sell_key else None
        lower, upper = _to_float(item.get("p10")), _to_float(item.get("p90"))
        if lower is not None and upper is not None and buy is not None and lower < buy < upper:
            upside[start] = (upper - buy) * scale
        parsed[start] = (end, None if buy is None else buy * scale, sell)

    # A row with a known start but no usable price or end still marks a tariff
    # boundary. Cap inferred ends at the feed's cadence so an entirely absent
    # row doesn't let the preceding (possibly cheap) price fill the hole.
    ordered_starts = sorted(starts)
    slot_len = _infer_slot_length(
        ordered_starts, [end - start for start, (end, _, _) in parsed.items() if end is not None]
    )
    slots: list[ForecastSlot] = []
    for i, start in enumerate(ordered_starts):
        end, buy, sell = parsed.get(start, (None, None, None))
        if buy is None:
            continue
        if end is None:
            next_start = ordered_starts[i + 1] if i + 1 < len(ordered_starts) else None
            duration = slot_len if next_start is None else min(slot_len, next_start - start)
            try:
                end = start + duration
            except OverflowError:
                continue
        if slots and start < slots[-1].end:
            raise PriceFormatError(f"overlapping price intervals at {start.isoformat()}")
        slots.append(
            ForecastSlot(start=start, end=end, buy=buy, sell=sell, upside=upside.get(start))
        )
    return slots


def normalize(attributes: dict, spec: FormatSpec | None = None) -> list[ForecastSlot]:
    """Normalise a price entity's attributes into time-ordered ForecastSlots.

    Concatenates the yesterday, today and tomorrow lists (either flank may be
    missing) and parses them; ``_parse_list`` sorts by start and drops
    exact-duplicate start times (keeping the first, in yesterday → tomorrow
    order), which guards against overlapping list tails.
    Yesterday's slots are kept rather than filtered here because the engine's
    window already discards anything that has fully elapsed — and dropping them
    eagerly is exactly what made a market-day-anchored feed invisible for the
    hour between local midnight and the market day's start.
    """
    spec = spec or detect_format(attributes)
    raw = _forecast_rows(attributes, (spec.yesterday_attr, spec.today_attr, spec.tomorrow_attr))
    slots = _parse_list(raw, spec)
    if raw and not slots:
        raise PriceFormatError("no usable items in the price forecast")
    return slots


def merge_sell(buy_slots: list[ForecastSlot], sell_slots: list[ForecastSlot]) -> list[ForecastSlot]:
    """Attach separate sell prices over their exact overlap with each buy slot.

    An hourly sell slot can cover several buy slots, and a quarter-hourly sell
    feed can split an hourly buy slot. Uncovered portions retain any sell price
    embedded in the buy feed.
    """
    ordered = sorted(sell_slots, key=lambda slot: slot.start)
    starts = [slot.start for slot in ordered]
    out: list[ForecastSlot] = []
    for buy in buy_slots:
        cursor = buy.start
        index = max(0, bisect_right(starts, cursor) - 1)
        while index < len(ordered) and ordered[index].start < buy.end:
            sell = ordered[index]
            index += 1
            start = max(cursor, sell.start)
            end = min(buy.end, sell.end)
            if start >= end:
                continue
            if cursor < start:
                out.append(ForecastSlot(cursor, start, buy.buy, buy.sell))
            out.append(ForecastSlot(start, end, buy.buy, sell.buy))
            cursor = end
        if cursor < buy.end:
            out.append(ForecastSlot(cursor, buy.end, buy.buy, buy.sell))
    return out


def slots_from_state(state) -> list[ForecastSlot]:
    """Normalize a usable HA State or a duck-typed object with attributes."""
    if state is None:
        raise PriceFormatError("price entity is unavailable (no state)")
    status = getattr(state, "state", None)
    if status in ("unknown", "unavailable"):
        raise PriceFormatError(f"price entity is {status}")
    attributes = dict(state.attributes)
    if str(attributes.get("stale", False)).strip().casefold() == "true":
        raise PriceFormatError("price forecast is marked stale")
    return normalize(attributes)
