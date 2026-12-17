from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet

from reportr.core.models import Sample
from reportr.db.pool import Database
from reportr.db.timeseries import write_samples
from reportr.reports import scheduler as scheduler_module
from reportr.reports.scheduler import ReportScheduler
from reportr.secrets_store import SecretBox

TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture
async def db(migrated_url):
    database = Database(migrated_url)
    await database.open()
    yield database
    await database.close()


async def seed(db):
    device = await db.fetchone("INSERT INTO devices (name, endpoint) VALUES ('LINX', 'opc.tcp://x:4840') RETURNING id")
    points = {}
    for name, kind, unit in (("SAT", "analog", "°F"), ("Fan", "binary", ""), ("kWh", "energy_counter", "kWh")):
        points[name] = await db.fetchone(
            "INSERT INTO points (device_id, node_id, key, display_name, kind, unit) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, key",
            (device["id"], f"ns=2;s={name}", f"LINX|ns=2;s={name}", name, kind, unit))
    start = datetime(2026, 11, 1, tzinfo=TZ).astimezone(timezone.utc) - timedelta(hours=1)
    samples = []
    for step in range(0, (24 * 31) * 4):
        at = start + timedelta(minutes=15 * step)
        samples.append(Sample(points["SAT"]["key"], 55.0 + (step % 96) / 10, at, at, "Good"))
        samples.append(Sample(points["kWh"]["key"], 1000.0 + step * 0.5, at, at, "Good"))
        if step % 16 == 0:
            samples.append(Sample(points["Fan"]["key"], (step // 16) % 2 == 0, at, at, "Good"))
    await write_samples(db, samples)
    tenant = await db.fetchone("INSERT INTO tenants (name, emails) VALUES ('Suite 200', '{t@example.invalid}') RETURNING id")
    await db.execute("INSERT INTO tenant_meters (tenant_id, name, kwh_point_id) VALUES (%s, 'Main', %s)",
                     (tenant["id"], points["kWh"]["id"]))
    await db.execute("INSERT INTO rates (price_per_kwh, effective_from) VALUES (0.2, '2026-01-01')")
    return points


async def test_trend_and_billing_reports_are_built_and_emailed(db, tmp_path, monkeypatch):
    points = await seed(db)
    sent = []

    async def fake_send(settings, recipients, subject, body, attachments):
        sent.append((recipients, subject, [path.name for path in attachments]))

    monkeypatch.setattr(scheduler_module, "send_mail", fake_send)
    trend = await db.fetchone(
        "INSERT INTO report_definitions (name, kind, point_ids, period, recipients) "
        "VALUES ('AHU daily', 'trend', %s, 'daily', '{ops@example.invalid}') RETURNING *",
        ([points["SAT"]["id"], points["Fan"]["id"]],))
    billing = await db.fetchone(
        "INSERT INTO report_definitions (name, kind, period, send_day, recipients) "
        "VALUES ('Tenant billing', 'billing', 'monthly', 2, '{pm@example.invalid}') RETURNING *")
    scheduler = ReportScheduler(db, SecretBox(Fernet.generate_key()), TZ, tmp_path)

    # The first tick only arms new definitions; the next scheduled time triggers a run.
    await scheduler.tick(datetime(2026, 11, 20, 12, tzinfo=TZ))
    assert sent == []
    await scheduler.tick(datetime(2026, 12, 2, 7, tzinfo=TZ))

    runs = await db.fetch("SELECT name, status, error, files FROM report_runs ORDER BY name")
    assert [(run["name"], run["status"], run["error"]) for run in runs] == [
        ("AHU daily", "ok", ""), ("Tenant billing", "ok", "")]
    for run in runs:
        for path in run["files"]:
            data = open(path, "rb").read()
            assert len(data) > 100
            if path.endswith(".pdf"):
                assert data.startswith(b"%PDF")
    billing_csv = next(p for p in runs[1]["files"] if p.endswith(".csv"))
    rows = open(billing_csv, encoding="utf-8").read().splitlines()
    assert rows[1].startswith("Suite 200,Main,2026-11-01,2026-12-01")
    # 721 local hours in November x 2 kWh/h (0.5 per 15 min)
    assert ",1442.000,0.200000,USD,288.40,draft," in rows[1]
    assert {subject.split(" — ")[0] for _, subject, _ in sent} == {"AHU daily", "Tenant billing"}

    # Ran once for that schedule; the same tick does nothing more.
    await scheduler.tick(datetime(2026, 12, 2, 7, 5, tzinfo=TZ))
    assert len(await db.fetch("SELECT id FROM report_runs")) == 2
