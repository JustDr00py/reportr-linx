# reportr task list

Design: [TDD.md](TDD.md) (the approved plan). Venv: `uv venv -p 3.12 .venv && uv pip install -p .venv -e ".[dev]"`.
Tests: `.venv/bin/pytest -q`. DB tests need Podman images timescale/timescaledb:latest-pg16 and postgres:16-alpine (pulled).

## Decisions made during the build
- APScheduler dropped: a 60 s loop compares each report definition's `last_run_for` with its latest
  scheduled time (catches up after downtime, no job tables).
- Collector also READS energy_counter points every 15 min (subscriptions only report changes, so a
  flat overnight counter would otherwise look like a comms gap at a billing boundary).
- Booleans are stored with numeric_value 0/1 (OPC-AD stored NULL) so binary points trend.
- Daily aggregates dropped: trends use samples_5m / samples_1h (UTC buckets); billing reads raw samples.
- Billing period bounds are UTC instants (same-zone datetime arithmetic in Python ignores DST).
- Plain-Postgres fallback: no caggs; trend queries aggregate raw rows with date_bin().
- Point key = "<device name>|<NodeId>"; device names are immutable (they key the samples).
- OPC UA client ApplicationUri changed to urn:reportr:client.

## Done
- [x] Scaffold, pyproject, config.py (toml + REPORTR_<SECTION>_<KEY> env)
- [x] Vendored OPC-AD core (src/reportr/core) + 108 ported tests passing
- [x] Migrations 0001_core.sql, 0002_timeseries.{timescale,plain}.sql, db/migrate.py
- [x] billing/calculate.py + tests (resets, glitches, interpolation, DST, rounding, rates)

## Next
- [ ] tests/integration/test_db.py: migrate on TimescaleDB and on plain Postgres containers
- [ ] db/pool.py (AsyncConnectionPool), repos (devices, points, samples, tenants, rates, invoices, reports, users, settings)
- [ ] secrets.py (Fernet), auth (argon2, sessions, CSRF), initial admin
- [ ] collector: session.py (asyncio port of OPC-AD worker, describe_connect_failure w/ contextvar log capture),
      manager.py, writer.py (COPY batches, detector, 15-min counter reads)
- [ ] billing/invoices.py (draft generation from DB, finalize lock), trend/stats queries
- [ ] reports: charts.py (matplotlib OO API), pdf.py (ReportLab), csv_export.py, builder.py, scheduler.py, mailer.py
- [ ] web: FastAPI + Jinja2 + HTMX pages (devices/browse, points, trends w/ uPlot, tenants, rates, bills, reports, settings, health)
- [ ] __main__.py (migrate, start pool, collector, scheduler, uvicorn)
- [ ] deploy/docker (Dockerfile, compose with timescaledb + mailpit profile), deploy/windows (PyInstaller, WinSW, Inno Setup)
- [ ] README + operator guide; E2E with simulated WattNode server
