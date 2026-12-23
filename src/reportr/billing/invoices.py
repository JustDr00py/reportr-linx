"""Monthly tenant bills from the database: usage per meter, rate lookup, draft/final invoices."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from reportr.billing.calculate import (
    CounterSample,
    Rate,
    amount_for,
    day_bounds,
    month_bounds,
    rate_for,
    to_kwh,
    usage_between,
)
from reportr.db.pool import Database
from reportr.db.timeseries import counter_samples

REVIEW_FLAGS = {"estimated", "partial", "counter_reset", "glitch_ignored", "implausible_jump", "no_data"}


class InvoiceError(Exception):
    pass


@dataclass
class MeterBill:
    meter_id: int
    name: str
    kwh: Decimal
    start: dict | None
    end: dict | None
    flags: list[str]
    daily: list[tuple[str, float]] = field(default_factory=list)
    peak_kw: float | None = None
    avg_kw: float | None = None
    check_kwh: float | None = None   # the device's own monthly figure, if configured

    def as_json(self) -> dict:
        return {
            "meter_id": self.meter_id, "name": self.name, "kwh": str(self.kwh),
            "start": self.start, "end": self.end, "flags": self.flags, "daily": self.daily,
            "peak_kw": self.peak_kw, "avg_kw": self.avg_kw, "check_kwh": self.check_kwh,
        }


@dataclass
class TenantBill:
    tenant_id: int
    tenant: str
    period_start: date
    period_end: date          # exclusive
    kwh: Decimal
    rate: Decimal
    currency: str
    amount: Decimal
    meters: list[MeterBill]

    @property
    def needs_review(self) -> bool:
        return any(set(meter.flags) & REVIEW_FLAGS for meter in self.meters)


def _reading_json(reading, tz: ZoneInfo) -> dict | None:
    if reading is None:
        return None
    return {
        "at": reading.at.astimezone(tz).isoformat(),
        "value": round(reading.value, 6),
        "method": reading.method,
        "source_at": reading.source_at.astimezone(tz).isoformat() if reading.source_at else None,
    }


UNIT_KWH = {"wh": Decimal("0.001"), "kwh": Decimal(1), "mwh": Decimal(1000)}


def unit_scale(unit: str) -> Decimal:
    """Counter units -> kWh from the point's unit text; anything unknown counts as kWh."""
    return UNIT_KWH.get(re.sub(r"[^a-z]", "", unit.lower()), Decimal(1))


@dataclass
class PointCost:
    kwh: Decimal | None        # None = no readings in the period
    rate: Decimal | None       # None = no rate in effect
    currency: str
    amount: Decimal | None
    flags: list[str]


async def point_costs(db: Database, points: list[dict], schedule: str, start: datetime,
                      end: datetime, tz: ZoneInfo) -> dict[int, PointCost]:
    """kWh used x rate per energy counter (point id -> cost), for report tables.

    Same calculation as a bill, with the rate in effect on the first day of the period. A
    counter that is a tenant meter uses that meter's scale, multiplier and manual readings;
    other counters are converted by their unit.
    """
    rates = [
        Rate(row["price_per_kwh"], row["effective_from"], row["currency"])
        for row in await db.fetch("SELECT * FROM rates WHERE schedule = %s", (schedule,))
    ]
    rate = rate_for(rates, start.astimezone(tz).date())
    costs = {}
    for point in points:
        meters = await db.fetch(
            "SELECT id, kwh_scale, multiplier FROM tenant_meters WHERE kwh_point_id = %s ORDER BY id",
            (point["id"],))
        if len({meter["kwh_scale"] * meter["multiplier"] for meter in meters}) == 1:
            scale, multiplier = meters[0]["kwh_scale"], meters[0]["multiplier"]
            samples = await _counter_with_manual(
                db, {"id": meters[0]["id"], "kwh_key": point["key"]}, start, end)
        else:  # not a tenant meter, or shared by meters that disagree
            scale, multiplier = unit_scale(point["unit"]), Decimal(1)
            samples = [CounterSample(at, value)
                       for at, value in await counter_samples(db, point["key"], start, end)]
        usage = usage_between(samples, start, end, kwh_per_unit=float(scale * multiplier))
        kwh = to_kwh(usage.raw_delta, scale, multiplier) if usage.available else None
        costs[point["id"]] = PointCost(
            kwh, rate.price_per_kwh if rate else None, rate.currency if rate else "",
            amount_for(kwh, rate.price_per_kwh) if rate and kwh is not None else None, usage.flags)
    return costs


async def _counter_with_manual(db: Database, meter: dict, start: datetime, end: datetime) -> list[CounterSample]:
    rows = await counter_samples(db, meter["kwh_key"], start, end)
    samples = [CounterSample(at, value) for at, value in rows]
    manual = await db.fetch(
        "SELECT at, reading FROM manual_readings WHERE meter_id = %s AND at BETWEEN %s AND %s",
        (meter["id"], start - timedelta(days=40), end + timedelta(days=40)),
    )
    samples += [CounterSample(row["at"], row["reading"], manual=True) for row in manual]
    return sorted(samples, key=lambda sample: sample.at)


async def _power_stats(db: Database, key: str, start: datetime, end: datetime) -> tuple[float | None, float | None]:
    row = await db.fetchone(
        "SELECT max(numeric_value) AS peak, avg(numeric_value) AS mean FROM samples "
        "WHERE node_id = %s AND timestamp >= %s AND timestamp < %s AND quality = 'Good'",
        (key, start, end),
    )
    return (row["peak"], row["mean"]) if row else (None, None)


async def _check_value(db: Database, key: str, end: datetime) -> float | None:
    """The device's own month-to-date kWh just before the period ends."""
    row = await db.fetchone(
        "SELECT numeric_value FROM samples WHERE node_id = %s AND timestamp < %s "
        "AND timestamp > %s AND quality = 'Good' AND numeric_value IS NOT NULL "
        "ORDER BY timestamp DESC LIMIT 1",
        (key, end, end - timedelta(hours=6)),
    )
    return row["numeric_value"] if row else None


async def compute_bill(db: Database, tenant_id: int, year: int, month: int, tz: ZoneInfo) -> TenantBill:
    tenant = await db.fetchone("SELECT * FROM tenants WHERE id = %s", (tenant_id,))
    if tenant is None:
        raise InvoiceError("Unknown tenant")
    start, end = month_bounds(year, month, tz)
    period_start = date(year, month, 1)
    period_end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    rates = [
        Rate(row["price_per_kwh"], row["effective_from"], row["currency"])
        for row in await db.fetch("SELECT * FROM rates WHERE schedule = %s", (tenant["rate_schedule"],))
    ]
    rate = rate_for(rates, period_start)
    if rate is None:
        raise InvoiceError(
            f"No rate in schedule '{tenant['rate_schedule']}' is effective on {period_start}. "
            "Add one on the Rates page."
        )
    meters = await db.fetch(
        "SELECT m.*, k.key AS kwh_key, p.key AS power_key, c.key AS check_key "
        "FROM tenant_meters m JOIN points k ON k.id = m.kwh_point_id "
        "LEFT JOIN points p ON p.id = m.power_point_id "
        "LEFT JOIN points c ON c.id = m.check_point_id "
        "WHERE m.tenant_id = %s AND (m.active_from IS NULL OR m.active_from < %s) "
        "AND (m.active_to IS NULL OR m.active_to >= %s) ORDER BY m.name",
        (tenant_id, period_end, period_start),
    )
    bills: list[MeterBill] = []
    for meter in meters:
        # A meter that starts or ends inside the month is billed for its active part only.
        meter_start = max(start, day_bounds(meter["active_from"], tz)[0]) if meter["active_from"] else start
        meter_end = min(end, day_bounds(meter["active_to"], tz)[1]) if meter["active_to"] else end
        samples = await _counter_with_manual(db, meter, meter_start, meter_end)
        kwh_scale, multiplier = meter["kwh_scale"], meter["multiplier"]
        per_unit = float(kwh_scale * multiplier)
        usage = usage_between(samples, meter_start, meter_end, kwh_per_unit=per_unit)
        kwh = to_kwh(usage.raw_delta, kwh_scale, multiplier) if usage.available else Decimal("0.000")
        daily = []
        day = meter_start.astimezone(tz).date()
        while True:
            day_start, day_end = day_bounds(day, tz)
            if day_start >= meter_end:
                break
            part = usage_between(samples, day_start, min(day_end, meter_end), kwh_per_unit=per_unit)
            daily.append((day.isoformat(),
                          float(to_kwh(part.raw_delta, kwh_scale, multiplier)) if part.available else 0.0))
            day += timedelta(days=1)
        bill = MeterBill(meter["id"], meter["name"], kwh, _reading_json(usage.start, tz),
                         _reading_json(usage.end, tz), usage.flags, daily)
        if meter["power_key"]:
            peak, mean = await _power_stats(db, meter["power_key"], meter_start, meter_end)
            scale = float(meter["power_scale"] * multiplier)
            bill.peak_kw = round(peak * scale, 3) if peak is not None else None
            bill.avg_kw = round(mean * scale, 3) if mean is not None else None
        if meter["check_key"]:
            value = await _check_value(db, meter["check_key"], meter_end)
            bill.check_kwh = round(value * per_unit, 3) if value is not None else None
        bills.append(bill)
    total = sum((bill.kwh for bill in bills), Decimal("0.000"))
    return TenantBill(tenant_id, tenant["name"], period_start, period_end, total,
                      rate.price_per_kwh, rate.currency, amount_for(total, rate.price_per_kwh), bills)


async def save_draft(db: Database, bill: TenantBill) -> int | None:
    """Create or refresh the draft invoice. Final invoices are never changed (returns None)."""
    details = {"meters": [meter.as_json() for meter in bill.meters], "needs_review": bill.needs_review}
    row = await db.fetchone(
        "INSERT INTO invoices (tenant_id, period_start, period_end, kwh, rate, amount, currency, details) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, period_start) DO UPDATE SET period_end = EXCLUDED.period_end, "
        "kwh = EXCLUDED.kwh, rate = EXCLUDED.rate, amount = EXCLUDED.amount, "
        "currency = EXCLUDED.currency, details = EXCLUDED.details, created_at = now() "
        "WHERE invoices.status = 'draft' RETURNING id",
        (bill.tenant_id, bill.period_start, bill.period_end, bill.kwh, bill.rate, bill.amount,
         bill.currency, json.dumps(details)),
    )
    return row["id"] if row else None


async def generate_drafts(db: Database, year: int, month: int, tz: ZoneInfo,
                          tenant_ids: list[int] | None = None) -> dict[str, str]:
    """Draft invoices for every active tenant (or the given ones). Returns name -> outcome."""
    tenants = await db.fetch(
        "SELECT id, name FROM tenants WHERE active AND (%s::bigint[] IS NULL OR id = ANY(%s)) ORDER BY name",
        (tenant_ids or None, tenant_ids or None),
    )
    outcome = {}
    for tenant in tenants:
        try:
            bill = await compute_bill(db, tenant["id"], year, month, tz)
        except InvoiceError as error:
            outcome[tenant["name"]] = f"error: {error}"
            continue
        saved = await save_draft(db, bill)
        outcome[tenant["name"]] = "draft" if saved else "already final"
    return outcome


async def finalize(db: Database, invoice_id: int, user: str) -> bool:
    return await db.execute(
        "UPDATE invoices SET status = 'final', finalized_at = now(), finalized_by = %s "
        "WHERE id = %s AND status = 'draft'",
        (user, invoice_id),
    ) == 1


async def reopen(db: Database, invoice_id: int) -> bool:
    """Back to draft (admin correction); the next generation recomputes it."""
    return await db.execute(
        "UPDATE invoices SET status = 'draft', finalized_at = NULL, finalized_by = NULL "
        "WHERE id = %s AND status = 'final'",
        (invoice_id,),
    ) == 1


def previous_month(today: date) -> tuple[int, int]:
    first = today.replace(day=1) - timedelta(days=1)
    return first.year, first.month
