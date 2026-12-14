"""Unit tests for the price-source normalisation (pure, no Home Assistant)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

_PS_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "load_scheduler"
    / "price_source.py"
)
_spec = importlib.util.spec_from_file_location("ls_price_source", _PS_PATH)
ps = importlib.util.module_from_spec(_spec)
sys.modules["ls_price_source"] = ps
_spec.loader.exec_module(ps)

FI = timezone(timedelta(hours=3))  # Europe/Helsinki summer (EEST), like the live data


# --------------------------------------------------------------------------- #
# user's day-ahead format: data_today / data_tomorrow with buy + sell
# --------------------------------------------------------------------------- #


def test_user_day_ahead_buy_sell_string_starts():
    t0 = datetime(2026, 5, 28, 22, 0, tzinfo=FI)
    today = [
        {
            "start": (t0 + timedelta(minutes=15 * i)).isoformat(),
            "end": (t0 + timedelta(minutes=15 * (i + 1))).isoformat(),
            "buy": 0.05 + i * 0.01,
            "sell": 0.002 + i * 0.001,
        }
        for i in range(4)
    ]
    attrs = {"data_today": today, "data_tomorrow": [], "tomorrow_valid": False}

    slots = ps.normalize(attrs)
    assert len(slots) == 4
    assert slots[0].buy == pytest.approx(0.05)
    assert slots[0].sell == pytest.approx(0.002)
    assert slots[0].end - slots[0].start == timedelta(minutes=15)
    # time-ordered
    assert [s.start for s in slots] == sorted(s.start for s in slots)


def test_user_day_ahead_concatenates_tomorrow():
    t0 = datetime(2026, 5, 28, 22, 0, tzinfo=FI)
    today = [{"start": t0, "end": t0 + timedelta(minutes=15), "buy": 0.05, "sell": 0.002}]
    t1 = datetime(2026, 5, 29, 0, 0, tzinfo=FI)
    tomorrow = [{"start": t1, "end": t1 + timedelta(minutes=15), "buy": 0.10, "sell": 0.01}]
    attrs = {"data_today": today, "data_tomorrow": tomorrow}
    slots = ps.normalize(attrs)  # datetime objects, not strings
    assert len(slots) == 2
    assert slots[1].buy == pytest.approx(0.10)


# --------------------------------------------------------------------------- #
# market-day-anchored feeds: the previous day's list
# --------------------------------------------------------------------------- #


def _quarter_hours(t0: datetime, count: int, buy: float = 0.10) -> list[dict]:
    """``count`` contiguous 15-min items in the live day-ahead shape."""
    return [
        {
            "start": (t0 + timedelta(minutes=15 * i)).isoformat(),
            "end": (t0 + timedelta(minutes=15 * (i + 1))).isoformat(),
            "buy": buy,
            "sell": buy / 2,
        }
        for i in range(count)
    ]


def test_reads_previous_market_day_list():
    # Nord Pool's delivery day is CET/CEST, so in Helsinki `data_today` starts at
    # 01:00 and the 00:00-01:00 slots stay in `data_yesterday`.
    y0 = datetime(2026, 8, 20, 1, 0, tzinfo=FI)
    t0 = datetime(2026, 8, 21, 1, 0, tzinfo=FI)
    attrs = {
        "data_yesterday": _quarter_hours(y0, 96, buy=0.20),
        "data_today": _quarter_hours(t0, 96, buy=0.30),
        "data_tomorrow": [],
        "tomorrow_valid": False,
    }
    slots = ps.normalize(attrs)
    assert len(slots) == 192
    starts = [s.start for s in slots]
    assert starts == sorted(starts)  # chronological across the seam
    # The 00:45-01:00 local slot — the one the scheduler used to be blind to.
    cheap = datetime(2026, 8, 21, 0, 45, tzinfo=FI)
    assert any(s.start == cheap.astimezone(UTC) for s in slots)
    # No fabricated gap or overlap where yesterday hands over to today.
    gaps = [b.start - a.start for a, b in zip(slots, slots[1:], strict=False)]
    assert all(g == timedelta(minutes=15) for g in gaps)


def test_format_detected_from_yesterday_when_today_is_empty():
    # A feed can briefly empty `data_today` at its own rollover; the format is
    # still discoverable and yesterday's slots must survive.
    y0 = datetime(2026, 8, 20, 1, 0, tzinfo=FI)
    attrs = {"data_yesterday": _quarter_hours(y0, 4), "data_today": [], "data_tomorrow": []}
    slots = ps.normalize(attrs)
    assert len(slots) == 4


def test_previous_day_absent_is_still_fine():
    t0 = datetime(2026, 8, 21, 1, 0, tzinfo=FI)
    slots = ps.normalize({"data_today": _quarter_hours(t0, 4)})
    assert len(slots) == 4


def test_previous_day_overlap_is_deduped():
    t0 = datetime(2026, 8, 21, 1, 0, tzinfo=FI)
    shared = _quarter_hours(t0, 2, buy=0.20)
    attrs = {"data_yesterday": shared, "data_today": _quarter_hours(t0, 4, buy=0.30)}
    slots = ps.normalize(attrs)
    assert len(slots) == 4
    assert slots[0].buy == pytest.approx(0.20)  # first wins, as documented


# --------------------------------------------------------------------------- #
# Nord Pool raw_today / raw_tomorrow with {start, end, value}
# --------------------------------------------------------------------------- #


def test_nordpool_raw_value_no_sell():
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    today = [
        {
            "start": t0 + timedelta(hours=i),
            "end": t0 + timedelta(hours=i + 1),
            "value": float(i),
        }
        for i in range(3)
    ]
    slots = ps.normalize({"raw_today": today, "raw_tomorrow": []})
    assert len(slots) == 3
    assert slots[0].buy == 0.0
    assert slots[0].sell is None
    assert slots[0].end - slots[0].start == timedelta(hours=1)


# --------------------------------------------------------------------------- #
# ENTSO-e: single 'prices' list, string time, no end => inferred
# --------------------------------------------------------------------------- #


def test_entsoe_prices_infers_end_from_next_start():
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    prices = [{"time": (t0 + timedelta(hours=i)).isoformat(), "price": 0.1 + i} for i in range(3)]
    slots = ps.normalize({"prices": prices})
    assert len(slots) == 3
    # end inferred from the next start...
    assert slots[0].end == slots[1].start
    # ...and the last slot falls back to the inferred slot length (1h).
    assert slots[-1].end - slots[-1].start == timedelta(hours=1)


# --------------------------------------------------------------------------- #
# generic + edge cases
# --------------------------------------------------------------------------- #


def test_dedupes_overlapping_starts():
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    today = [{"start": t0, "end": t0 + timedelta(minutes=15), "value": 1.0}]
    # tomorrow list repeats the same start (overlapping tail) — must be dropped.
    tomorrow = [{"start": t0, "end": t0 + timedelta(minutes=15), "value": 9.0}]
    slots = ps.normalize({"raw_today": today, "raw_tomorrow": tomorrow})
    assert len(slots) == 1
    assert slots[0].buy == 1.0  # first one kept


def test_merge_sell_from_separate_entity():
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    buy = ps.normalize(
        {"raw_today": [{"start": t0, "end": t0 + timedelta(hours=1), "value": 0.20}]}
    )
    sell = ps.normalize(
        {"raw_today": [{"start": t0, "end": t0 + timedelta(hours=1), "value": 0.05}]}
    )
    merged = ps.merge_sell(buy, sell)
    assert merged[0].buy == pytest.approx(0.20)
    assert merged[0].sell == pytest.approx(0.05)


def test_detect_format_raises_on_unknown():
    with pytest.raises(ps.PriceFormatError):
        ps.normalize({"state": "nonsense", "unrelated": 5})


def test_naive_datetime_rejected():
    naive = datetime(2026, 1, 1, 0, 0)  # no tzinfo
    with pytest.raises(ps.PriceFormatError):
        ps.normalize({"prices": [{"time": naive.isoformat(), "price": 1.0}]})


def test_normalises_to_utc_across_dst_spring_forward():
    # Real day-ahead ISO data straddling spring-forward: 02:45+02:00 and
    # 04:00+03:00 are 15 *real* minutes apart. After UTC normalisation the slots
    # must stay uniformly 15 min apart — no spurious 1h15m wall-clock gap.
    prices = [
        {"time": "2026-03-29T02:30:00+02:00", "price": 1.0},
        {"time": "2026-03-29T02:45:00+02:00", "price": 2.0},
        {"time": "2026-03-29T04:00:00+03:00", "price": 3.0},
        {"time": "2026-03-29T04:15:00+03:00", "price": 4.0},
    ]
    slots = ps.normalize({"prices": prices})
    assert all(s.start.utcoffset() == timedelta(0) for s in slots)  # all UTC now
    gaps = [b.start - a.start for a, b in zip(slots, slots[1:], strict=False)]
    assert all(g == timedelta(minutes=15) for g in gaps)


# --------------------------------------------------------------------------- #
# robustness: malformed items, ordering, units, mixed-resolution sell
# --------------------------------------------------------------------------- #


def test_null_and_malformed_items_are_skipped_not_fatal():
    # Nord Pool publishes raw_tomorrow with null values before the auction; one
    # bad item must not throw away the whole (valid) forecast.
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    raw_today = [
        {"start": t0.isoformat(), "end": (t0 + timedelta(hours=1)).isoformat(), "value": 0.1},
        {"start": "not-a-date", "value": 0.2},
        {"start": (t0 + timedelta(hours=1)).isoformat(), "value": None},
        {"value": 0.3},  # no start at all
        "garbage",
    ]
    slots = ps.normalize({"raw_today": raw_today, "raw_tomorrow": [{"start": None, "value": None}]})
    assert [(s.start, s.buy) for s in slots] == [(t0, 0.1)]


def test_all_items_unusable_raises_format_error():
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    with pytest.raises(ps.PriceFormatError):
        ps.normalize({"prices": [{"start": t0.isoformat(), "price": None}]})


def test_unordered_items_infer_ends_after_sorting():
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    order = [15, 0, 30]
    items = [{"start": (t0 + timedelta(minutes=m)).isoformat(), "price": 0.1} for m in order]
    slots = ps.normalize({"prices": items})
    assert [s.start for s in slots] == [t0 + timedelta(minutes=m) for m in (0, 15, 30)]
    assert all(s.end - s.start == timedelta(minutes=15) for s in slots)


def test_cent_denominated_key_is_scaled_to_eur():
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    items = [{"start": t0.isoformat(), "price_ct_per_kwh": 12.5}]
    assert ps.normalize({"prices": items})[0].buy == pytest.approx(0.125)


def test_merge_sell_hourly_sell_covers_quarter_hour_buy():
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    buy = [
        ps.ForecastSlot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), 0.2)
        for i in range(5)
    ]
    sell = [ps.ForecastSlot(t0, t0 + timedelta(hours=1), 0.03)]
    merged = ps.merge_sell(buy, sell)
    assert [s.sell for s in merged] == [0.03, 0.03, 0.03, 0.03, None]


def test_null_price_leaves_a_gap_instead_of_stretching_the_previous_slot():
    t0 = datetime(2026, 5, 28, 0, 0, tzinfo=UTC)
    items = [
        {"start": t0.isoformat(), "price": 0.01},
        {"start": (t0 + timedelta(minutes=15)).isoformat(), "price": None},
        {"start": (t0 + timedelta(minutes=30)).isoformat(), "price": 0.50},
    ]
    slots = ps.normalize({"prices": items})
    assert [(s.start, s.end) for s in slots] == [
        (t0, t0 + timedelta(minutes=15)),
        (t0 + timedelta(minutes=30), t0 + timedelta(minutes=45)),
    ]


def test_invalid_prices_preserve_gaps_and_finite_negatives():
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    prices = [
        {"start": t0 + timedelta(minutes=15 * index), "buy": buy, "sell": sell}
        for index, (buy, sell) in enumerate(
            [("-0.02", "-0.03"), ("nan", 0.1), (float("inf"), 0.1), (0.0, "-inf"), (True, 0.1)]
        )
    ]

    assert ps.normalize({"prices": prices}) == [
        ps.ForecastSlot(t0, t0 + timedelta(minutes=15), -0.02, -0.03),
        ps.ForecastSlot(t0 + timedelta(minutes=45), t0 + timedelta(hours=1), 0.0),
    ]


def test_completely_missing_price_row_leaves_gap():
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    items = [
        {"start": t0 + timedelta(minutes=minute), "price": price}
        for minute, price in [(0, 0.01), (30, 0.50), (45, 0.60)]
    ]
    slots = ps.normalize({"prices": items})

    assert slots[0].end == t0 + timedelta(minutes=15)
    assert ps.buy_price_at(slots, t0 + timedelta(minutes=15)) is None
    assert ps.buy_price_at(slots, t0 + timedelta(minutes=30)) == 0.50


def test_format_detection_skips_bad_leading_rows_and_keeps_known_boundaries():
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    quarter = timedelta(minutes=15)
    prices = [
        None,
        {"start": t0},
        {"start": t0 + quarter, "buy": 0.2},
        {"start": t0 + 2 * quarter, "end": "broken", "buy": 0.1},
        {"start": t0 + 3 * quarter, "end": t0 + 2 * quarter, "buy": 0.3},
        {"start": t0 + 4 * quarter, "end": t0 + 5 * quarter, "buy": 0.4, "sell": 0.05},
    ]

    assert ps.normalize({"prices": prices}) == [
        ps.ForecastSlot(t0 + quarter, t0 + 2 * quarter, 0.2),
        ps.ForecastSlot(t0 + 4 * quarter, t0 + 5 * quarter, 0.4, 0.05),
    ]


def test_overlapping_explicit_intervals_are_ambiguous():
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    attrs = {
        "raw_today": [{"start": t0, "end": t0 + timedelta(hours=1), "value": 0.2}],
        "raw_tomorrow": [
            {
                "start": t0 + timedelta(minutes=15),
                "end": t0 + timedelta(minutes=30),
                "value": 0.1,
            }
        ],
    }

    with pytest.raises(ps.PriceFormatError, match="overlapping price intervals"):
        ps.normalize(attrs)


@pytest.mark.parametrize("embedded_sell", [None, 0.01])
def test_merge_finer_sell_slots_splits_buy_at_each_boundary_and_keeps_gaps(embedded_sell):
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    quarter = timedelta(minutes=15)
    buy = [ps.ForecastSlot(t0, t0 + 4 * quarter, 0.2, embedded_sell)]
    sell = [
        ps.ForecastSlot(t0 + 2 * quarter, t0 + 3 * quarter, 0.04),
        ps.ForecastSlot(t0 - quarter, t0 + quarter, -0.03),
    ]

    assert ps.merge_sell(buy, sell) == [
        ps.ForecastSlot(t0, t0 + quarter, 0.2, -0.03),
        ps.ForecastSlot(t0 + quarter, t0 + 2 * quarter, 0.2, embedded_sell),
        ps.ForecastSlot(t0 + 2 * quarter, t0 + 3 * quarter, 0.2, 0.04),
        ps.ForecastSlot(t0 + 3 * quarter, t0 + 4 * quarter, 0.2, embedded_sell),
    ]


@pytest.mark.parametrize(
    ("state", "stale", "error"),
    [
        ("unknown", False, "unknown"),
        ("unavailable", False, "unavailable"),
        ("0.10", True, "stale"),
        ("0.10", "true", "stale"),
    ],
)
def test_state_rejects_retained_forecast_data_when_unusable(state, stale, error):
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    attrs = {"data_today": _quarter_hours(t0, 1), "stale": stale}

    with pytest.raises(ps.PriceFormatError, match=error):
        ps.slots_from_state(SimpleNamespace(state=state, attributes=attrs))


def test_state_accepts_attribute_only_object_and_ignores_false_stale_flag():
    t0 = datetime(2026, 5, 28, tzinfo=UTC)
    attrs = {"data_today": _quarter_hours(t0, 1), "stale": "false"}

    assert ps.slots_from_state(SimpleNamespace(attributes=attrs)) == ps.normalize(attrs)


@pytest.mark.parametrize(
    ("buy", "threshold", "expected"),
    [
        (0.05, 0.05, True),
        (0.049, 0.05, True),
        (0.051, 0.05, False),
        (0, 0, True),
        (-0.02, -0.01, True),
        (0, -0.01, False),
        (0, None, False),
        (None, 0.05, False),
        (float("nan"), 0.05, False),
        (float("-inf"), 0.05, False),
        (0, float("inf"), False),
        (0, float("nan"), False),
    ],
)
def test_keep_on_price_is_optional_inclusive_and_finite(buy, threshold, expected):
    assert ps.keep_on_at_price(buy, threshold) is expected


def test_buy_price_at_uses_only_current_interval_not_sell_or_future():
    now = datetime(2026, 10, 23, 12, tzinfo=UTC)
    slots = [
        ps.ForecastSlot(now, now + timedelta(minutes=15), 0.2, -0.1),
        ps.ForecastSlot(now + timedelta(minutes=30), now + timedelta(hours=1), -0.1),
    ]
    assert ps.buy_price_at(slots, now) == 0.2
    assert ps.buy_price_at(slots, now - timedelta(seconds=1)) is None
    assert ps.buy_price_at(slots, now + timedelta(minutes=15)) is None
    assert ps.buy_price_at(slots, now + timedelta(minutes=30)) == -0.1
    assert ps.buy_price_at(slots, now + timedelta(hours=1)) is None
    assert (
        ps.buy_price_at([ps.ForecastSlot(now, now + timedelta(hours=1), float("nan"))], now) is None
    )
