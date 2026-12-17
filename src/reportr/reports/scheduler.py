"""Runs report definitions on their schedule and the monthly invoice drafts.

Every minute: for each enabled definition, the most recent scheduled time not after now is
compared with ``last_run_for``. If it is newer the report runs for the period that ends at
that schedule. A service that was down catches up once (it does not replay every missed run).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from reportr.billing.invoices import generate_drafts, previous_month
from reportr.db.pool import Database
from reportr.db.timeseries import apply_retention
from reportr.reports.builder import build_billing_report, build_trend_report
from reportr.reports.mailer import load_smtp, send_mail
from reportr.secrets_store import SecretBox

_logger = logging.getLogger(__name__)
DRAFT_HOUR = 2  # local time on the 1st: draft invoices for the previous month


def _local(day: date, hour: int, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=tz).astimezone(timezone.utc)


def latest_scheduled(definition: dict, now: datetime, tz: ZoneInfo) -> datetime:
    """The most recent scheduled instant (UTC) at or before ``now``."""
    hour = definition["send_hour"]
    today = now.astimezone(tz).date()
    period = definition["period"]
    for back in range(0, 62):
        day = today - timedelta(days=back)
        if period == "weekly" and day.weekday() != definition["send_day"] % 7:
            continue
        if period == "monthly" and day.day != max(1, min(definition["send_day"], 28)):
            continue
        moment = _local(day, hour, tz)
        if moment <= now:
            return moment
    raise ValueError("no schedule found")  # pragma: no cover - 62 days always contains one


def period_for(definition: dict, scheduled: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The reporting period that a run at ``scheduled`` covers, as UTC instants:
    daily = the previous day, weekly = the previous 7 days, monthly = the previous month."""
    day = scheduled.astimezone(tz).date()
    if definition["period"] == "monthly":
        end_day = day.replace(day=1)
        start_day = (end_day - timedelta(days=1)).replace(day=1)
    elif definition["period"] == "weekly":
        end_day, start_day = day, day - timedelta(days=7)
    else:
        end_day, start_day = day, day - timedelta(days=1)
    return _local(start_day, 0, tz), _local(end_day, 0, tz)


class ReportScheduler:
    def __init__(self, db: Database, secrets: SecretBox, tz: ZoneInfo, reports_dir: Path,
                 retention_days: int = 0) -> None:
        self._db = db
        self._secrets = secrets
        self._tz = tz
        self._reports_dir = reports_dir
        self._retention_days = retention_days
        self._task: asyncio.Task | None = None
        self._running: set[int] = set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="report-scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        last_housekeeping: date | None = None
        while True:
            try:
                await self.tick(datetime.now(timezone.utc))
                today = datetime.now(self._tz).date()
                if last_housekeeping != today:
                    last_housekeeping = today
                    await apply_retention(self._db, self._retention_days)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let the scheduler die
                _logger.exception("Scheduler tick failed")
            await asyncio.sleep(60)

    async def tick(self, now: datetime) -> None:
        await self._monthly_drafts(now)
        for definition in await self._db.fetch("SELECT * FROM report_definitions WHERE enabled"):
            scheduled = latest_scheduled(definition, now, self._tz)
            last = definition["last_run_for"]
            if last is None:
                # Newly created: start with the next schedule (use "Run now" for an immediate one).
                await self._db.execute("UPDATE report_definitions SET last_run_for = %s WHERE id = %s",
                                       (scheduled, definition["id"]))
                continue
            if scheduled > last and definition["id"] not in self._running:
                await self._db.execute("UPDATE report_definitions SET last_run_for = %s WHERE id = %s",
                                       (scheduled, definition["id"]))
                start, end = period_for(definition, scheduled, self._tz)
                await self.run_definition(definition, start, end, email=True)

    async def _monthly_drafts(self, now: datetime) -> None:
        local = now.astimezone(self._tz)
        if local.day != 1 or local.hour < DRAFT_HOUR:
            return
        year, month = previous_month(local.date())
        marker = f"{year}-{month:02d}"
        row = await self._db.fetchone("SELECT value FROM settings WHERE key = 'drafts_generated_for'")
        if row is not None and row["value"] == marker:
            return
        outcome = await generate_drafts(self._db, year, month, self._tz)
        _logger.info("Draft invoices for %s: %s", marker, outcome)
        await self._db.execute(
            "INSERT INTO settings (key, value) VALUES ('drafts_generated_for', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps(marker),),
        )

    async def run_definition(self, definition: dict, start: datetime, end: datetime,
                             email: bool = True, recipients: list[str] | None = None) -> dict:
        """Build the files, email them, and record the run. Returns the report_runs row."""
        self._running.add(definition["id"])
        run = await self._db.fetchone(
            "INSERT INTO report_runs (definition_id, name, period_start, period_end) "
            "VALUES (%s, %s, %s, %s) RETURNING *",
            (definition["id"], definition["name"], start, end),
        )
        files: list[Path] = []
        sent_to: list[str] = []
        try:
            out_dir = self._reports_dir / f"{start.astimezone(self._tz):%Y}"
            if definition["kind"] == "billing":
                local_start = start.astimezone(self._tz)
                year, month = local_start.year, local_start.month
                tenant_ids = list(definition["tenant_ids"]) or None
                # Drafts are (re)computed first; final invoices are left untouched.
                await generate_drafts(self._db, year, month, self._tz, tenant_ids)
                files = await build_billing_report(self._db, self._tz, year, month, tenant_ids,
                                                   out_dir, list(definition["formats"]),
                                                   title=definition["name"])
            else:
                files = await build_trend_report(self._db, self._tz, definition, start, end, out_dir)
            targets = recipients if recipients is not None else list(definition["recipients"])
            if email and targets:
                smtp = await load_smtp(self._db, self._secrets)
                period = (f"{start.astimezone(self._tz):%Y-%m-%d} to "
                          f"{(end - timedelta(seconds=1)).astimezone(self._tz):%Y-%m-%d}")
                await send_mail(smtp, targets, f"{definition['name']} — {period}",
                                f"Attached: {definition['name']} for {period}.\n\n"
                                "Sent automatically by reportr.", files)
                sent_to = targets
            run = await self._db.fetchone(
                "UPDATE report_runs SET status = 'ok', finished_at = now(), files = %s, emailed_to = %s "
                "WHERE id = %s RETURNING *",
                ([str(path) for path in files], sent_to, run["id"]),
            )
        except Exception as error:  # noqa: BLE001 - recorded on the run and shown in the UI
            _logger.exception("Report %s failed", definition["name"])
            run = await self._db.fetchone(
                "UPDATE report_runs SET status = 'failed', finished_at = now(), files = %s, error = %s "
                "WHERE id = %s RETURNING *",
                ([str(path) for path in files], f"{type(error).__name__}: {error}"[:1000], run["id"]),
            )
        finally:
            self._running.discard(definition["id"])
        return run
