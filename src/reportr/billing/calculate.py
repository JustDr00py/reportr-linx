"""Energy usage from a cumulative kWh counter (e.g. WattNode nvoPowerSumNR) and bill amounts.

Pure functions, no database: the caller passes the counter's good samples around a period.

Readings at a boundary instant ``t``:
  * the last sample at or before ``t`` if it is within ``tolerance``      -> "actual"
  * otherwise, if the samples on both sides have the same value, that value -> "actual"
    (the counter did not move, the gap only means no change was reported)
  * otherwise, linear interpolation between the samples on both sides       -> "estimated"
  * only an earlier sample (e.g. comms down at the period end)              -> "estimated"
  * only a later sample (logging started inside the period)                 -> "partial"
Usage inside the period sums positive steps between consecutive readings so a counter
reset (meter swap) does not produce a negative bill. A dip that is followed by values at
or above the pre-dip level is a glitch and is ignored; a lasting drop is a reset and the
new value is counted as usage since zero. Both are flagged for review.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

ACTUAL, ESTIMATED, PARTIAL, MANUAL = "actual", "estimated", "partial", "manual"
DEFAULT_TOLERANCE = timedelta(minutes=60)
# A single step implying more than this many kW is treated as a bad value, not usage.
DEFAULT_MAX_KW = 5000.0


@dataclass(frozen=True, slots=True)
class CounterSample:
    at: datetime
    value: float
    manual: bool = False


@dataclass(frozen=True, slots=True)
class Reading:
    at: datetime          # the boundary instant this reading stands for
    value: float          # raw counter value (device units)
    method: str           # actual / estimated / partial / manual
    source_at: datetime | None = None  # timestamp of the sample actually used


@dataclass
class Usage:
    start: Reading | None
    end: Reading | None
    raw_delta: float = 0.0              # counter units, before scale and multiplier
    flags: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.start is not None and self.end is not None


def reading_at(
    samples: list[CounterSample], at: datetime, tolerance: timedelta = DEFAULT_TOLERANCE
) -> Reading | None:
    """The counter value at instant ``at``. ``samples`` must be sorted by time."""
    before = None
    after = None
    for sample in samples:
        if sample.at <= at:
            before = sample
        else:
            after = sample
            break
    if before is not None and at - before.at <= tolerance:
        return Reading(at, before.value, MANUAL if before.manual else ACTUAL, before.at)
    if before is not None and after is not None:
        if after.value == before.value:
            return Reading(at, before.value, ACTUAL, before.at)
        span = (after.at - before.at).total_seconds()
        fraction = (at - before.at).total_seconds() / span
        value = before.value + (after.value - before.value) * fraction
        return Reading(at, value, ESTIMATED, before.at)
    if before is not None:
        return Reading(at, before.value, ESTIMATED, before.at)
    if after is not None:
        return Reading(at, after.value, PARTIAL, after.at)
    return None


def usage_between(
    samples: list[CounterSample],
    start: datetime,
    end: datetime,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    max_kw: float = DEFAULT_MAX_KW,
    kwh_per_unit: float = 1.0,
) -> Usage:
    """Counter movement between two instants (raw units), robust to resets and glitches."""
    samples = sorted(samples, key=lambda item: item.at)
    start_reading = reading_at(samples, start, tolerance)
    end_reading = reading_at(samples, end, tolerance)
    usage = Usage(start_reading, end_reading)
    if start_reading is None or end_reading is None:
        usage.flags.append("no_data")
        return usage
    if start_reading.method == PARTIAL and start_reading.source_at is not None and start_reading.source_at >= end:
        # The first sample ever is after this period: nothing to bill.
        usage.start = usage.end = None
        usage.flags.append("no_data")
        return usage
    for reading in (start_reading, end_reading):
        if reading.method in (ESTIMATED, PARTIAL):
            usage.flags.append(reading.method)
    # A partial start means the first known value is later than the period start.
    first_at = start_reading.source_at if start_reading.method == PARTIAL else start
    path = [(first_at, start_reading.value)]
    path += [(s.at, s.value) for s in samples if first_at < s.at < end]
    path.append((end, end_reading.value))

    # suffix_max[i] = highest value from i to the end, to tell glitches from resets.
    suffix_max = [0.0] * len(path)
    running = float("-inf")
    for index in range(len(path) - 1, -1, -1):
        running = max(running, path[index][1])
        suffix_max[index] = running

    total = 0.0
    last_at, last_value = path[0]
    for index in range(1, len(path)):
        at, value = path[index]
        if value >= last_value:
            step = value - last_value
            hours = max((at - last_at).total_seconds() / 3600.0, 1e-9)
            if step * kwh_per_unit / hours > max_kw and step * kwh_per_unit > 1.0:
                usage.flags.append("implausible_jump")
                continue  # skip this sample; keep comparing with the last good value
            total += step
            last_at, last_value = at, value
        elif suffix_max[index] >= last_value:
            usage.flags.append("glitch_ignored")
        else:
            usage.flags.append("counter_reset")
            total += value  # counter restarted from zero
            last_at, last_value = at, value
    usage.raw_delta = total
    usage.flags = sorted(set(usage.flags))
    return usage


def month_bounds(year: int, month: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Local midnight on the 1st to local midnight on the 1st of the next month, as UTC
    instants (same-zone datetime arithmetic in Python ignores DST shifts)."""
    start = datetime(year, month, 1, tzinfo=tz)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    return _utc(start), _utc(datetime(next_year, next_month, 1, tzinfo=tz))


def day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    return (
        _utc(datetime.combine(day, time(), tzinfo=tz)),
        _utc(datetime.combine(day + timedelta(days=1), time(), tzinfo=tz)),
    )


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc)


def to_kwh(raw_delta: float, kwh_scale: Decimal, multiplier: Decimal) -> Decimal:
    return (Decimal(repr(raw_delta)) * kwh_scale * multiplier).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    )


def amount_for(kwh: Decimal, rate: Decimal) -> Decimal:
    return (kwh * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class Rate:
    price_per_kwh: Decimal
    effective_from: date
    currency: str = "USD"


def rate_for(rates: list[Rate], on: date) -> Rate | None:
    """The rate in effect on ``on`` (latest effective_from that is not after it)."""
    candidates = [rate for rate in rates if rate.effective_from <= on]
    return max(candidates, key=lambda rate: rate.effective_from) if candidates else None
