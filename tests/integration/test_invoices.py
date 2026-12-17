from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from reportr.billing.invoices import InvoiceError, compute_bill, finalize, generate_drafts
from reportr.core.models import Sample
from reportr.db.pool import Database
from reportr.db.timeseries import write_samples

TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture
async def db(migrated_url):
    database = Database(migrated_url)
    await database.open()
    yield database
    await database.close()


async def add_point(db, device_id, name, kind):
    row = await db.fetchone(
        "INSERT INTO points (device_id, node_id, key, display_name, kind) VALUES (%s, %s, %s, %s, %s) RETURNING id, key",
        (device_id, f"ns=2;s={name}", f"LINX|ns=2;s={name}", name, kind),
    )
    return row


async def test_monthly_bill_for_tenant_with_two_meters(db):
    device = await db.fetchone("INSERT INTO devices (name, endpoint) VALUES ('LINX', 'opc.tcp://x:4840') RETURNING id")
    kwh_a = await add_point(db, device["id"], "A.nvoPowerSumNR", "energy_counter")
    kwh_b = await add_point(db, device["id"], "B.nvoPowerSumNR", "energy_counter")
    watts_a = await add_point(db, device["id"], "A.nvoPowerSum", "power")
    tenant = await db.fetchone("INSERT INTO tenants (name) VALUES ('Suite 101') RETURNING id")
    await db.execute(
        "INSERT INTO tenant_meters (tenant_id, name, kwh_point_id, power_point_id) VALUES (%s, 'Panel A', %s, %s)",
        (tenant["id"], kwh_a["id"], watts_a["id"]))
    await db.execute(
        "INSERT INTO tenant_meters (tenant_id, name, kwh_point_id, kwh_scale) VALUES (%s, 'Panel B', %s, 0.001)",
        (tenant["id"], kwh_b["id"]))  # meter B counts Wh

    with pytest.raises(InvoiceError, match="No rate"):
        await compute_bill(db, tenant["id"], 2026, 11, TZ)
    await db.execute("INSERT INTO rates (price_per_kwh, effective_from) VALUES (0.21, '2026-01-01')")

    start = datetime(2026, 11, 1, tzinfo=TZ).astimezone(timezone.utc) - timedelta(hours=1)
    hours = 24 * 30 + 3  # November 2026 has 721 hours in Pacific time (DST ends)
    samples = []
    for hour in range(hours):
        at = start + timedelta(hours=hour)
        samples.append(Sample(kwh_a["key"], 100.0 + 2.0 * hour, at, at, "Good"))
        samples.append(Sample(kwh_b["key"], 5_000_000.0 + 500.0 * hour, at, at, "Good"))
        samples.append(Sample(watts_a["key"], 2000.0 + (hour % 24) * 10, at, at, "Good"))
    await write_samples(db, samples)

    bill = await compute_bill(db, tenant["id"], 2026, 11, TZ)

    a, b = bill.meters
    assert a.kwh == Decimal("1442.000")      # 721 h x 2 kWh
    assert b.kwh == Decimal("360.500")       # 721 h x 500 Wh
    assert bill.kwh == Decimal("1802.500")
    assert bill.amount == Decimal("378.53")  # 1802.5 x 0.21 = 378.525 -> half-up
    assert a.peak_kw == 2.23 and len(a.daily) == 30 and a.daily[0] == ("2026-11-01", 50.0)
    assert not bill.needs_review

    outcome = await generate_drafts(db, 2026, 11, TZ)
    assert outcome == {"Suite 101": "draft"}
    invoice = await db.fetchone("SELECT id, amount, status FROM invoices")
    assert invoice["amount"] == Decimal("378.53")
    assert await finalize(db, invoice["id"], "admin")

    # A new rate after finalizing does not change the final invoice.
    await db.execute("UPDATE rates SET price_per_kwh = 0.99")
    assert await generate_drafts(db, 2026, 11, TZ) == {"Suite 101": "already final"}
    assert (await db.fetchone("SELECT amount FROM invoices"))["amount"] == Decimal("378.53")
