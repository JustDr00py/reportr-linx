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
- [x] Migrations (TimescaleDB and plain-Postgres variants), runner with advisory lock; tests on both backends
- [x] db/pool.py, db/timeseries.py (resolution choice, trend series, stats, counter samples, retention)
- [x] secrets_store.py (Fernet), auth (argon2, sessions, CSRF), initial admin (generated password file, 0600)
- [x] collector: DeviceSession (reconnect/backoff, 15-min counter polls), SampleWriter, CollectorManager; integration test with simulated WattNode
- [x] billing: calculate.py (resets, glitches, interpolation, DST, rounding, rates) and invoices.py (drafts, finalize lock)
- [x] reports: charts, trend + billing PDF/CSV, SMTP mailer, 60 s scheduler with catch-up, monthly drafts on the 1st
- [x] web: Jinja pages (health, devices/browse, points, trends with uPlot, tenants, rates, bills, reports, settings); end-to-end web test
- [x] __main__.py (migrate with DB wait, collector, scheduler, uvicorn)
- [x] Read-only guard test (no OPC UA write/call methods anywhere in the package)
- [x] deploy/docker (Dockerfile, compose with TimescaleDB, optional mailpit profile, .env.example)
- [x] deploy/windows (PyInstaller spec, WinSW xml, build.ps1, Inno Setup with local-DB-install / existing-server choice, install-database.ps1)
- [x] README with install, first steps and monthly billing routine

## Next
- [ ] Windows: build and install on a real Windows PC (not testable from Linux); check the service survives a reboot
- [ ] Live, read-only: connect to the LINX, confirm WattNode paths and nvoPowerSumNR unit (kWh vs Wh), compare a computed day with CurrentUsage(Today)
- [ ] Confirm with the customer: site time zone, billing day (1st assumed), fixed fee / tax lines (not in v1)
- [ ] Optional: HTMX niceties, per-user time zone, demand charges / TOU rates
