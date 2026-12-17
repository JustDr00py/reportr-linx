from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from reportr.billing.calculate import (
    ACTUAL,
    ESTIMATED,
    MANUAL,
    PARTIAL,
    CounterSample,
    Rate,
    amount_for,
    month_bounds,
    rate_for,
    reading_at,
    to_kwh,
    usage_between,
)

UTC = timezone.utc
PACIFIC = ZoneInfo("America/Los_Angeles")


def hourly(start: datetime, hours: int, first: float, per_hour: float) -> list[CounterSample]:
    return [
        CounterSample(start + timedelta(hours=index), first + per_hour * index)
        for index in range(hours + 1)
    ]


def test_normal_month_is_end_minus_start():
    start, end = month_bounds(2026, 11, UTC)
    samples = hourly(start - timedelta(hours=2), 24 * 30 + 4, 1000.0, 2.0)

    usage = usage_between(samples, start, end)

    assert usage.start.method == ACTUAL and usage.end.method == ACTUAL
    assert usage.raw_delta == 24 * 30 * 2.0
    assert usage.flags == []


def test_missing_boundary_sample_is_interpolated_and_flagged():
    at = datetime(2026, 12, 1, tzinfo=UTC)
    samples = [CounterSample(at - timedelta(hours=3), 100.0), CounterSample(at + timedelta(hours=1), 140.0)]

    reading = reading_at(samples, at)

    assert reading.method == ESTIMATED
    assert reading.value == 130.0


def test_unchanged_counter_across_a_gap_is_an_actual_reading():
    at = datetime(2026, 12, 1, tzinfo=UTC)
    samples = [CounterSample(at - timedelta(hours=8), 500.0), CounterSample(at + timedelta(hours=2), 500.0)]

    assert reading_at(samples, at).method == ACTUAL


def test_manual_reading_is_labelled():
    at = datetime(2026, 12, 1, tzinfo=UTC)
    reading = reading_at([CounterSample(at, 42.0, manual=True)], at)
    assert reading.method == MANUAL and reading.value == 42.0


def test_logging_started_mid_period_gives_partial_bill():
    start, end = month_bounds(2026, 12, UTC)
    first = start + timedelta(days=10)
    samples = hourly(first, 24 * 21, 5000.0, 1.0)

    usage = usage_between(samples, start, end)

    assert usage.start.method == PARTIAL
    assert usage.raw_delta == 24 * 21 * 1.0
    assert "partial" in usage.flags


def test_period_before_any_data_has_no_usage():
    start, end = month_bounds(2026, 10, UTC)
    samples = hourly(datetime(2026, 12, 5, tzinfo=UTC), 10, 1.0, 1.0)

    usage = usage_between(samples, start, end)

    assert not usage.available and usage.flags == ["no_data"]


def test_counter_reset_counts_usage_since_zero_and_flags_review():
    start, end = month_bounds(2026, 11, UTC)
    samples = [
        CounterSample(start, 9000.0),
        CounterSample(start + timedelta(days=10), 9100.0),
        CounterSample(start + timedelta(days=11), 5.0),   # meter swapped
        CounterSample(end, 55.0),
    ]

    usage = usage_between(samples, start, end)

    assert usage.raw_delta == 100.0 + 5.0 + 50.0
    assert usage.flags == ["counter_reset"]


def test_single_bad_dip_is_ignored():
    start, end = month_bounds(2026, 11, UTC)
    samples = [
        CounterSample(start, 1000.0),
        CounterSample(start + timedelta(days=5), 0.0),     # comms glitch reading zero
        CounterSample(start + timedelta(days=6), 1100.0),
        CounterSample(end, 1200.0),
    ]

    usage = usage_between(samples, start, end)

    assert usage.raw_delta == 200.0
    assert usage.flags == ["glitch_ignored"]


def test_implausible_spike_is_skipped():
    start, end = month_bounds(2026, 11, UTC)
    samples = [
        CounterSample(start, 1000.0),
        CounterSample(start + timedelta(minutes=15), 900_000.0),  # garbage value
        CounterSample(start + timedelta(days=1), 1010.0),
        CounterSample(end, 1300.0),
    ]

    usage = usage_between(samples, start, end)

    assert usage.raw_delta == 300.0
    assert "implausible_jump" in usage.flags


def test_dst_month_uses_local_midnights():
    start, end = month_bounds(2026, 11, PACIFIC)  # DST ends 2026-11-01

    assert start.astimezone(PACIFIC).utcoffset() == timedelta(hours=-7)
    assert end.astimezone(PACIFIC).utcoffset() == timedelta(hours=-8)
    assert start.astimezone(PACIFIC).hour == 0 and end.astimezone(PACIFIC).hour == 0
    assert (end - start) == timedelta(days=30, hours=1)
    samples = hourly(start, 24 * 30 + 1, 0.0, 1.0)
    assert usage_between(samples, start, end).raw_delta == 24 * 30 + 1


def test_scaling_multiplier_and_cent_rounding():
    kwh = to_kwh(123_456.0, Decimal("0.001"), Decimal("2"))  # Wh counter, CT x2
    assert kwh == Decimal("246.912")
    assert amount_for(kwh, Decimal("0.1825")) == Decimal("45.06")
    assert amount_for(Decimal("1.000"), Decimal("0.125")) == Decimal("0.13")  # half-up


def test_rate_in_effect_on_period_start():
    rates = [
        Rate(Decimal("0.15"), date(2026, 1, 1)),
        Rate(Decimal("0.18"), date(2026, 7, 1)),
    ]
    assert rate_for(rates, date(2026, 6, 1)).price_per_kwh == Decimal("0.15")
    assert rate_for(rates, date(2026, 7, 1)).price_per_kwh == Decimal("0.18")
    assert rate_for(rates, date(2025, 12, 1)) is None
