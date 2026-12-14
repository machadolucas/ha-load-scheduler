"""Unit tests for the solar-forecast parser."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import _pure_imports  # noqa: F401 -- registers the isolated pure-module namespace
import pytest

# isort: split

from _load_scheduler_unit import solar_source as ss
from _load_scheduler_unit.engine import Slot


def _solcast(powers_kw: list[float | str], t0: datetime) -> dict:
    return {
        "detailedForecast": [
            {"period_start": (t0 + timedelta(minutes=30 * i)).isoformat(), "pv_estimate": p}
            for i, p in enumerate(powers_kw)
        ]
    }


def test_parse_solcast_treats_pv_estimate_as_kw_and_normalises_utc():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    periods = ss.parse_solar(_solcast([4.0, 2.0], t0))
    assert len(periods) == 2
    assert periods[0].power_kw == 4.0
    assert periods[0].end - periods[0].start == timedelta(minutes=30)
    assert periods[0].start.utcoffset() == timedelta(0)


def test_available_kwh_integrates_power_over_slots():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    periods = ss.parse_solar(_solcast([4.0], t0))  # one 30-min period at 4 kW
    slots = [
        Slot(t0, t0 + timedelta(minutes=15), buy=0.1),
        Slot(t0 + timedelta(minutes=15), t0 + timedelta(minutes=30), buy=0.1),
    ]
    kwh = ss.available_kwh_by_slot(periods, slots)
    # 4 kW for 15 min = 1 kWh in each of the two slots beneath the period.
    assert kwh[slots[0].start] == pytest.approx(1.0)
    assert kwh[slots[1].start] == pytest.approx(1.0)


def test_merge_dedups_overlapping_starts():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    today = ss.parse_solar(_solcast([4.0, 2.0], t0))
    other = ss.parse_solar(_solcast([9.0, 3.0], t0))  # same period starts
    merged = ss.merge_solar(today, other)
    assert len(merged) == 2
    assert merged[0].power_kw == 4.0  # first one kept


def test_generic_watts_converted_to_kw():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    periods = ss.parse_solar(
        {
            "forecast": [
                {"start": t0.isoformat(), "watts": 2000},
                {"start": (t0 + timedelta(minutes=30)).isoformat(), "watts": 1000},
            ]
        }
    )
    assert periods[0].power_kw == 2.0


def test_error_on_unknown_attributes():
    with pytest.raises(ss.SolarFormatError):
        ss.parse_solar({"foo": "bar"})


def test_malformed_items_are_skipped_not_fatal():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    attrs = {
        "detailedForecast": [
            {"period_start": t0.isoformat(), "pv_estimate": 4.0},
            {"period_start": (t0 + timedelta(minutes=30)).isoformat(), "pv_estimate": None},
            {"period_start": "bogus", "pv_estimate": 1.0},
            {"pv_estimate": 1.0},
            {"period_start": (t0 + timedelta(minutes=60)).isoformat(), "pv_estimate": 2.0},
        ]
    }
    periods = ss.parse_solar(attrs)
    assert [(p.start, p.power_kw) for p in periods] == [
        (t0, 4.0),
        (t0 + timedelta(minutes=60), 2.0),
    ]


def test_all_items_unusable_raises_format_error():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    with pytest.raises(ss.SolarFormatError):
        ss.parse_solar(
            {"detailedForecast": [{"period_start": t0.isoformat(), "pv_estimate": None}]}
        )


def test_available_kwh_sweep_matches_brute_force():
    t0 = datetime(2026, 6, 17, 6, 0, tzinfo=UTC)
    periods = ss.parse_solar(_solcast([0.5 * i for i in range(24)], t0))
    slots = [
        Slot(t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), 0.1)
        for i in range(40)
    ] + [Slot(t0 + timedelta(hours=10), t0 + timedelta(hours=13), 0.1)]  # hourly-ish tail
    got = ss.available_kwh_by_slot(periods, slots)
    for s in slots:
        want = (
            sum(
                p.power_kw * max(0.0, (min(s.end, p.end) - max(s.start, p.start)).total_seconds())
                for p in periods
            )
            / 3600.0
        )
        assert got[s.start] == pytest.approx(want)


def test_missing_estimate_is_a_gap_not_the_previous_period_stretched():
    t0 = datetime(2026, 6, 17, 9, 0, tzinfo=UTC)
    attrs = {
        "detailedForecast": [
            {"period_start": t0.isoformat(), "pv_estimate": 4.0},
            {"period_start": (t0 + timedelta(minutes=30)).isoformat(), "pv_estimate": None},
            {"period_start": (t0 + timedelta(minutes=60)).isoformat(), "pv_estimate": 2.0},
        ]
    }
    periods = ss.parse_solar(attrs)
    assert periods[0].end == t0 + timedelta(minutes=30)
    assert periods[1].start == t0 + timedelta(minutes=60)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf"), "NaN"])
def test_nonfinite_power_is_a_forecast_gap(invalid):
    t0 = datetime(2026, 6, 17, 9, tzinfo=UTC)
    periods = ss.parse_solar(_solcast([2.0, invalid, 3.0], t0))
    assert [(p.start, p.end, p.power_kw) for p in periods] == [
        (t0, t0 + timedelta(minutes=30), 2.0),
        (t0 + timedelta(minutes=60), t0 + timedelta(minutes=90), 3.0),
    ]


def test_merge_overlapping_forecast_windows_counts_production_once():
    t0 = datetime(2026, 6, 17, 9, tzinfo=UTC)
    today = ss.parse_solar(_solcast([2.0], t0))
    later = ss.parse_solar(_solcast([3.0], t0 + timedelta(minutes=15)))
    merged = ss.merge_solar(today, later)
    assert [(p.start, p.end, p.power_kw) for p in merged] == [
        (t0, t0 + timedelta(minutes=30), 2.0),
        (t0 + timedelta(minutes=30), t0 + timedelta(minutes=45), 3.0),
    ]
