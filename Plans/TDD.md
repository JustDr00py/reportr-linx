# reportr — LINX OPC UA trending, reporting and tenant energy billing

## Context
OPC-AD (`/home/sysadmin/Documents/OPC-AD`) is a PySide6 desktop app. It connects to LOYTEC LINX OPC UA servers, stores samples in SQLite/PostgreSQL, shows a live trend and runs rolling-MAD, stale and cycling anomaly detection. It can't produce long-range trends from the database (its own TASKS.md lists this as an open item), and it has no reports, scheduling or email. Because it is a desktop app, it records only while someone has it open.

**reportr** is a new always-on, headless service. It reuses OPC-AD's Qt-free code, collects LINX points into PostgreSQL + TimescaleDB, serves a browser UI for trends, and emails scheduled PDF + CSV reports. A customer also needs a **monthly tenant energy bill**: kWh from WattNode meters (on the LINX) × a flat $/kWh rate.

Decisions so far: a new service that reuses OPC-AD code · TimescaleDB · scheduled email with PDF and CSV · reports contain trend charts, a stats table and tenant billing · two deployment options: **Docker Compose** or a **Windows service**.

## Stack
- Python 3.12, one package `reportr` (src layout, hatchling, matching OPC-AD conventions).
- OPC UA: `asyncua` (pure asyncio, no Qt).
- DB: PostgreSQL 16 + TimescaleDB, accessed with `psycopg` 3 and a connection pool. Migrations are plain SQL files applied in order by a small runner. If the Timescale extension is missing (for example, a plain Postgres install on Windows), reportr falls back to ordinary tables and materialized views.
- Web: FastAPI + Jinja2 + HTMX. There is no Node build, which keeps Windows packaging simple. Browser charts use vendored **uPlot**, which handles very long time ranges quickly.
- Reports: matplotlib draws the charts as PNG, ReportLab builds the PDF and the stdlib `csv` module writes the CSV. All of these are pure-wheel libraries that install on Windows without GTK.
- Scheduling: APScheduler 3 with jobs stored in Postgres. Email goes through `aiosmtplib` (SMTP with STARTTLS or TLS).
- Auth: local users with argon2 password hashes and a session cookie, in two roles: admin and viewer.

## Reuse from OPC-AD (copy into `src/reportr/core/`, keep tests, note the origin in each file header)
These files have no Qt imports (checked):
- `opc_ad/opcua/client.py`: `OpcUaClient`, `validate_endpoint`, browsing, subscriptions, EngineeringUnits, `ServerCertificateMismatch`.
- `opc_ad/opcua/certificates.py`: client cert creation, server cert fetch, fingerprints.
- `opc_ad/domain/models.py`: `DataPoint`, `Sample`, `Anomaly`.
- `opc_ad/pipeline/rolling_mad.py` and `explain.py`: the detector (outlier, stale, cycling, suppression, min change) and plain-language explanations.
- `opc_ad/storage/serialization.py`, plus `postgres.py` as the base for the samples, anomalies and points tables. reportr keeps the same table names and columns, so OPC-AD can still point at the same DB.
- **Ported, not copied:** `opc_ad/opcua/worker.py` (reconnect and backoff logic, and `describe_connect_failure`) becomes a pure-asyncio `DeviceSession`. The QThread and signals are dropped.
- Also reuse the LINX preset `preset_files/loytec_linx_uhc400.json` and OPC-AD's known LINX findings: never write device tags (the trend `Purge` tag erases the log), and the device refuses an unknown client cert silently.

OPC-AD itself is not changed.

## Architecture
```
reportr (one process; two optional roles: --collector, --web, default both)
 ├─ collector: DeviceManager → DeviceSession per LINX (asyncua subscribe, reconnect)
 │     → bounded queue → batch writer (COPY) → samples hypertable
 │     → RollingMad detector → anomalies
 ├─ web: FastAPI UI + JSON API (devices, points, trends, reports, tenants, settings)
 └─ scheduler: APScheduler → ReportBuilder → PDF/CSV → SMTP; history in report_runs
PostgreSQL + TimescaleDB
```

## Data model (new SQL migrations in `src/reportr/db/migrations/`)
- `devices`: name, endpoint, security policy/mode, username, cert paths, enabled. Passwords are stored outside this table (see Security).
- `points`: device_id, node_id, path, display_name, data_type, unit, enabled, sampling_ms, deadband, and `kind` (`analog`, `binary`, `energy_counter`, `power`).
- `samples`: a hypertable on `timestamp` with 7-day chunks, compression after 7 days and a retention policy (default 2 years, configurable). Columns follow OPC-AD's layout. The key is `node_id = "<device>|<NodeId>"`, the same as OPC-AD.
- Continuous aggregates `samples_5m`, `samples_1h` and `samples_1d` hold min, max, avg, last, count and good_count. Trends choose a resolution from the requested range, so a 1-year chart reads about 8,760 hourly rows.
- `anomalies`: same as OPC-AD.
- `tenants` (name, contact emails, notes) and `tenant_meters` (tenant_id, kWh point_id, optional kW point_id, multiplier, active from/to). A tenant can have several meters, for example one per subpanel.
- `rates` (name, $/kWh, currency, `effective_from`). A bill uses the rate in effect for its billing period, so editing a rate never changes past bills. The table also has room for later fixed fees, tax % and TOU or demand rates.
- `billing_periods` / `invoices`: tenant, period start/end, start and end readings with their timestamps, kWh, rate, amount, status (`draft`, `final`), and a JSON note of any gaps or meter resets.
- `report_definitions` (name, type `trend`/`billing`, points or tenants, period `daily`/`weekly`/`monthly`, cron, timezone, recipients, formats) and `report_runs` (time, status, file paths, error).
- `users`, `smtp_settings`, `app_settings`.

## Tenant energy billing (main new logic: `src/reportr/billing/`)
- **Billing source: `nvoPowerSumNR`**, the non-resettable cumulative kWh counter. For each meter and period, kWh = reading at the period end − reading at the period start.
  - A reading at a boundary is the last good sample at or before that instant. Boundaries are local midnight in the site timezone, which handles DST correctly.
  - If there is no sample within ±N minutes of a boundary (configurable, default 60), interpolate linearly between the samples on each side and mark the bill "estimated".
  - If the counter goes down (meter replaced or reset), split the period into segments, add up the positive deltas and flag the bill for review.
  - Totals are multiplied by the meter's multiplier, then summed across all of the tenant's meters.
- **Cross-check:** the `historicFilter-CurrentUsage (Monthly-kWh)` point is recorded as well. When it is present, the bill's detail shows the device's own monthly figure and the difference between the two. It never drives the amount.
- `nvoPowerSum` (W) gives the peak and average kW shown on the bill. The model is ready for a later demand charge.
- The amount is `kWh × rate`, computed with Python `Decimal` and rounded half-up to cents.
- **Workflow:** on the 1st of each month a job creates **draft** invoices for the previous month. An admin reviews them in the UI and finalizes them, which locks the readings. Finalizing, or an optional auto-finalize, triggers the email.
- The PDF has one page per tenant: meter readings table, kWh, rate, amount due, daily kWh bar chart and any data-quality notes. There is also a summary page listing all tenants. The CSV has one row per tenant and meter.
- **Backfill gap:** a meter that was not logged before reportr started has no reading for the start of the first month. The first bill uses the first reading reportr recorded and is labelled "partial period". As an option, the starting reading can be entered by hand.

## Any datapoint can be trended and reported
- Any OPC UA variable the LINX exposes can be selected in the Devices → Browse tree, from any port (CEA-709, BACnet, Modbus, M-Bus, user registers and so on).
- Numeric, boolean and multistate/enum points can be trended and reported. Their kind is guessed from the data type and can be changed in the Points page.
- Text and structured values are stored and shown in a value/event table, but they can't be charted.
- The browse limits inherited from OPC-AD (5,000 nodes, depth 10) become settings, so large devices can be browsed fully.
- Any recorded point can be added to any report definition, so trend reports aren't tied to fixed point lists.

## Trend and stats reports (`src/reportr/reports/`)
- Trend charts per point, or grouped with several pens on a shared time axis and one y-axis per unit, drawn from the right aggregate resolution.
- The stats table has min, max, avg and last for analog points; runtime hours, starts and % on for binary points; and the % of expected samples that are good, which shows data availability.
- Reports can include an anomaly summary from the detector. This costs little because the detector already runs.

## Web UI pages
Devices (add, test connection, fetch server cert, browse and select points, reusing OPC-AD's browse) · Points (kind, unit, sampling) · Trends (pick points and a range, zoom, export CSV, saved views) · Tenants & Meters · Rates · Bills (drafts → review → finalize → resend) · Reports (definitions, run now, history, download) · Settings (SMTP + test email, timezone, retention, users) · Health (device status, queue depth, dropped samples, last sample age).

## Deployment (both options are supported)
1. **Docker Compose** (`deploy/docker/`): `timescale/timescaledb:latest-pg16` and a `reportr` image (python:3.12-slim). Volumes hold the DB, PKI and reports. A `.env` file holds secrets. Run with `docker compose up -d`.
2. **Windows service** (`deploy/windows/`): the app is built into `reportr.exe` with PyInstaller (the OPC-AD build scripts are the pattern) and installed as a service with **WinSW**. The UI runs at `http://localhost:8080`. The Inno Setup installer offers two database choices:
   - **"Install local database" (default):** installs PostgreSQL 16 and the TimescaleDB extension silently as their own Windows service. It creates a `reportr` database and a least-privilege user with a generated password, and writes the DSN into `reportr.toml`.
   - **"Use an existing PostgreSQL server":** asks for host, port, database, user and password, and runs a connection test. If that server lacks TimescaleDB, reportr uses its plain-Postgres fallback.

**Database (same in both options):** reportr always uses PostgreSQL, with TimescaleDB where it's available. On first start it creates and migrates its own tables, so no manual SQL is needed. Docker runs the database in a container. On Windows it's either the local install or an existing server. A Windows install can also point at a database running in Docker on another machine.

The same config works in both: a `reportr.toml` file, with any value overridable by `REPORTR_*` environment variables.

## Security
- reportr is read-only toward devices. The OPC UA client exposes no write path at all, and a test asserts that no `write_value`/`write_attribute` call exists.
- The device and SMTP passwords are encrypted in the DB with Fernet. The key comes from the `REPORTR_SECRET_KEY` env var or a key file readable only by the service account.
- The secure policy defaults to `Basic256Sha256` with `SignAndEncrypt`. Each install creates its own client certificate, and the UI shows its fingerprint so it can be trusted on the LINX.
- The UI requires a login, sets CSRF protection on forms and binds to localhost by default.

## Project layout
```
reportr/
  pyproject.toml  README.md  Plans/{TDD.md,TASKS.md,AGENTS.md}
  src/reportr/{__main__.py,config.py}
  src/reportr/core/        (vendored OPC-AD modules)
  src/reportr/collector/   (session.py, manager.py, writer.py)
  src/reportr/db/          (pool.py, migrate.py, migrations/*.sql, repos/*.py)
  src/reportr/billing/     (readings.py, calculate.py, invoices.py)
  src/reportr/reports/     (charts.py, pdf.py, csv_export.py, builder.py, scheduler.py, mailer.py)
  src/reportr/web/         (app.py, auth.py, routes/*.py, templates/, static/uplot)
  deploy/docker/  deploy/windows/
  tests/{unit,integration,e2e}
```

## Build order
1. Scaffold: pyproject, config, the vendored core with its OPC-AD tests passing, and the migration runner with the initial schema.
2. Collector: DeviceSession with reconnect, the batch writer and the detector, tested against an asyncua test server (the same pattern as OPC-AD's integration tests).
3. Web: auth, devices and points (browse/select), and Health.
4. Trends: API reads from the aggregates, plus the uPlot page.
5. Billing: readings, calculation, invoices, and the UI for tenants, rates and bills.
6. Reports: PDF/CSV builder, scheduler, mailer and report definitions.
7. Packaging: Docker Compose, then the Windows exe, WinSW and installer.
8. Docs: README, operator guide (trusting the cert on the LINX, adding a tenant, monthly billing workflow).

## Verification
- **Unit tests** (pytest, coverage ≥ 80% like OPC-AD):
  - Billing math: normal month; missing boundary sample leading to interpolation; meter reset; DST month; multi-meter tenant; rate change effective mid-history; Decimal rounding.
  - Aggregate resolution choice, stats (runtime, starts, availability) and cron/period boundaries.
- **Integration tests:** testcontainers `timescale/timescaledb` for migrations, the aggregates and the fallback without Timescale. An asyncua test server publishes a simulated WattNode (incrementing kWh counter and W) and AHU points. The collector stores them, and a billing run over a synthetic month gives the expected kWh and $.
- **E2E:** `docker compose up`, add the simulated device in the UI, select points, view a trend, create a monthly billing report, "Run now", and check that the PDF and CSV arrive in a MailHog/Mailpit container.
- **Live (read-only):** connect to the LINX at `opc.tcp://192.168.25.224:4840`. Confirm the WattNode node paths (`nvoPowerSumNR`, `nvoPowerSum`, `historicFilter-CurrentUsage`) and the units, Wh or kWh. Run a few days, then compare a computed daily kWh with the device's `CurrentUsage (Today)`.
- **Windows:** build the exe, install the service, check that it survives a reboot, and send a report email.

## Open items to confirm during the build
- The exact unit and scaling of `nvoPowerSumNR` on these WattNodes (kWh or Wh), and whether the LINX scales it.
- The site timezone and billing day (the 1st of the month is assumed).
- Whether bills need a fixed monthly fee or tax line. The model leaves room for both; neither ships in v1.
