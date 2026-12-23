# reportr

Trending, scheduled reports and **tenant energy billing** for LOYTEC LINX controllers (and any other OPC UA server).

reportr runs as an always-on service. It records the LINX datapoints you pick into PostgreSQL/TimescaleDB, shows them as trends in the browser, emails PDF + CSV reports on a schedule, and works out each tenant's monthly electricity bill from WattNode kWh counters × your $/kWh rate.

It reuses the OPC UA client, certificate handling and anomaly detector of **OPC-AD** (copied into `src/reportr/core`). reportr **only reads** from devices.

## What it does

| | |
|---|---|
| **Collect** | Any variable on a LINX: browse the device, tick points, pick a kind (analog, binary, multistate, energy counter, power, text). Subscriptions with automatic reconnect; energy counters are also read every 15 min. |
| **Trend** | Up to 12 pens, zoom, any range from 1 h to years (raw ≤ 6 h, 5-minute averages ≤ 10 days, hourly beyond), CSV export, saved views. |
| **Report** | Daily / weekly / monthly PDF + CSV: charts, min/max/avg/last, runtime hours and starts for binary points, data availability, anomalies, and kWh × rate for the energy counters you pick. Emailed by SMTP, kept for download. |
| **Bill tenants** | Per tenant: one or more meters (kWh counter, optional power and device monthly-kWh points), scale (Wh→kWh), CT multiplier. Monthly drafts on the 1st, review, finalize (locks the bill), email the tenant a PDF. |

### How a bill is calculated
- **kWh** = counter at local midnight on the 1st of next month − counter at local midnight on the 1st, × scale × multiplier, summed over the tenant's meters. DST months are handled.
- A boundary reading is the last good sample within 60 min before midnight. If the counter didn't move across a gap, that reading is still exact. Otherwise it is **interpolated** and the bill is marked *estimated*. If logging started mid-month, the bill is marked *partial*; a starting reading can be entered by hand.
- A counter that goes backwards (meter replaced) is counted from zero and flagged. A single bad reading is ignored and flagged. An impossible jump is skipped and flagged. Flagged bills say **review** in the list.
- **Amount** = kWh × the rate in effect on the 1st of the month, rounded half-up to the cent. Adding a new rate never changes earlier bills, and final bills never change.
- If the meter's own monthly kWh point (e.g. `historicFilter-CurrentUsage`) is configured, the bill shows it next to the computed value and notes differences over 2 %.

## Install: Docker (Linux server, NAS, VM)

```bash
cd deploy/docker
cp .env.example .env        # set DB_PASSWORD and SITE_TIMEZONE
docker compose up -d        # or: podman-compose up -d
docker compose logs reportr # shows where the first admin password was saved
```
Open `http://<host>:8080`. Data lives in two volumes: `db-data` (PostgreSQL + TimescaleDB) and `reportr-data` (client certificate, secret key, report files). **Back up both.**

Test email without a real mail server: `docker compose --profile mailtest up -d`. Mailpit's UI is on `:8025`; in Settings use server `mailpit`, port `1025`, security `none`.

## Install: Windows service

Build on a Windows PC with Python 3.11, 3.12 or 3.13 from python.org (and Inno Setup 6 for the installer):
```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\build.ps1
```
The script uses the newest supported Python it finds. To choose one, add `-Python "C:\path\to\python.exe"`.
Run `dist\reportr-setup.exe`. It asks where the data goes:
- **Install PostgreSQL 16 + TimescaleDB on this PC** (default). This downloads both and installs them as a Windows service, creates a `reportr` database and user with a random password, and writes it into `reportr.toml`.
- **Use an existing PostgreSQL server**: enter host, port, database, user and password. Without TimescaleDB, reportr works on plain PostgreSQL. Trends then aggregate on the fly, which is fine for a few hundred points.

reportr is installed as the `reportr` service (WinSW). It starts at boot and restarts on failure. Logs are in `C:\Program Files\reportr\logs`, data in `C:\ProgramData\reportr`, and the UI at `http://localhost:8080`. Configuration lives in `C:\Program Files\reportr\reportr.toml` (see `deploy/windows/reportr.example.toml`); restart the service after editing it.

### Updating the Windows service
Run `build.ps1` again, then the new `dist\reportr-setup.exe` on each PC. It stops the service, replaces the program and starts it again; `reportr.toml`, the database and `C:\ProgramData\reportr` are kept, and database migrations run at start-up. Back up the database first.

## First steps
1. Sign in as `admin` with the generated password (in `initial-admin-password.txt` in the data folder). Change it under Settings, then delete the file.
2. **Settings**: enter the SMTP server and send a test email.
3. **Devices → Add**: name (fixed later, it keys the stored data) and `opc.tcp://<linx-ip>:4840`.
   - **Fetch server cert**, and compare the fingerprint with the LINX web UI.
   - Trust reportr's client certificate on the LINX: its fingerprint is shown on the Devices page; download `client_cert.der` and upload it to the LINX OPC UA trusted list if it does not appear under "rejected".
   - Use a read-only OPC UA user on the LINX if you can.
4. **Browse points**, filter, tick what to record, check the kind. For WattNodes, use `nvoPowerSumNR` → **energy_counter** and `nvoPowerSum` → **power**. Check on the Points page that values arrive.
5. **Rates**: add the $/kWh with its effective date. **Tenants**: add each tenant, then its meter(s). Set *Counter → kWh* to `0.001` if the counter is in Wh, and *Multiplier* for CT ratios.
6. **Reports**: add a trend report (points, daily/weekly/monthly, recipients) and a *Tenant energy billing* report for the property manager. Use **Run now** to try them.
   - To show cost in a trend report, tick the counters under *Energy cost* and pick a rate schedule. The summary table then shows kWh used, rate and cost, using the rate in effect on the first day of the report's period. Only points of kind **energy_counter** are listed. A counter that is a tenant meter uses that meter's scale and multiplier; otherwise its unit on the Points page (Wh, kWh, MWh) is used, and any other unit counts as kWh.

### Monthly billing routine
On the 1st at 02:00 (site time) draft bills for the previous month are calculated. On **Bills**, check flagged rows, open the PDFs, **Finalize**, then **Email tenant**. The billing report definition, if you made one, emails the summary PDF + CSV on its day.

## Configuration
Every setting is in `reportr.toml` or an environment variable `REPORTR_<SECTION>_<KEY>`:

| Setting | Default | |
|---|---|---|
| `database.url` | `postgresql://reportr:reportr@localhost:5432/reportr` | URL or `key=value` form |
| `site.timezone` | `UTC` | IANA zone; billing months and report days use it |
| `site.retention_days` | `730` | raw samples kept (0 = forever); with TimescaleDB the hourly aggregates are kept beyond it |
| `http.host` / `http.port` | `127.0.0.1` / `8080` | Docker uses `0.0.0.0` |
| `http.secure_cookies` | `false` | `true` behind an HTTPS reverse proxy |
| `paths.data_dir` | `./data` | PKI, secret key, report files |
| `security.secret_key` | (file in data_dir) | Fernet key for stored device/SMTP passwords |
| `collector.browse_max_nodes` | `20000` | raise for very large devices |

## Development
```bash
uv venv -p 3.12 .venv && uv pip install -p .venv -e ".[dev]"
.venv/bin/pytest -q          # starts throwaway TimescaleDB/PostgreSQL containers with podman or docker
.venv/bin/reportr --config my.toml
```
Design: [Plans/TDD.md](Plans/TDD.md). Progress and open items: [Plans/TASKS.md](Plans/TASKS.md).

Third-party: uPlot (MIT, `src/reportr/web/static/uPlot.LICENSE`).
