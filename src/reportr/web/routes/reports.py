"""Report definitions, "Run now", run history and file downloads."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from reportr.reports.scheduler import latest_scheduled, period_for
from reportr.web.deps import admin, back, checked_form, ctx, flash, render, user
from reportr.web.routes.billing import _emails

router = APIRouter()
PERIODS = ["daily", "weekly", "monthly"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@router.get("/reports")
async def reports_page(request: Request, edit: int | None = None, current=Depends(user)):
    db = ctx(request).db
    definitions = await db.fetch("SELECT * FROM report_definitions ORDER BY name")
    runs = await db.fetch("SELECT * FROM report_runs ORDER BY started_at DESC LIMIT 50")
    points = await db.fetch(
        "SELECT p.id, p.display_name, p.path, p.kind, d.name AS device FROM points p "
        "JOIN devices d ON d.id = p.device_id WHERE p.kind <> 'text' ORDER BY d.name, p.path")
    tenants = await db.fetch("SELECT id, name FROM tenants WHERE active ORDER BY name")
    schedules = {row["schedule"] for row in await db.fetch("SELECT DISTINCT schedule FROM rates")}
    editing = next((item for item in definitions if item["id"] == edit), None)
    schedules |= {"default"} | ({editing["cost_schedule"]} if editing else set())
    return render(request, "reports.html", current, schedules=sorted(schedules), definitions=definitions, runs=runs, points=points,
                  tenants=tenants, editing=editing, periods=PERIODS, weekdays=WEEKDAYS,
                  file_name=lambda path: Path(path).name)


@router.post("/reports")
async def save_definition(request: Request, current=Depends(admin)):
    form = await checked_form(request, per_point=True)
    try:
        kind = "billing" if form.get("kind") == "billing" else "trend"
        period = "monthly" if kind == "billing" else str(form.get("period", "daily"))
        if period not in PERIODS:
            raise ValueError("Unknown period")
        values = {
            "name": str(form.get("name", "")).strip(),
            "kind": kind,
            "point_ids": [int(value) for value in form.getlist("point_ids")],
            "cost_point_ids": [int(value) for value in form.getlist("cost_point_ids")],
            "cost_schedule": str(form.get("cost_schedule", "")).strip() or "default",
            "tenant_ids": [int(value) for value in form.getlist("tenant_ids")],
            "period": period,
            "send_hour": max(0, min(23, int(form.get("send_hour") or 6))),
            "send_day": int(form.get("send_day") or (0 if period == "weekly" else 1)),
            "recipients": _emails(form.get("recipients")),
            "formats": [value for value in form.getlist("formats") if value in ("pdf", "csv")] or ["pdf"],
            "include_anomalies": form.get("include_anomalies") == "on",
            "enabled": form.get("enabled") == "on",
        }
        if not values["name"]:
            raise ValueError("A name is required")
        if kind == "trend" and not (values["point_ids"] or values["cost_point_ids"]):
            raise ValueError("Pick at least one point")
        if form.get("id"):
            values["id"] = int(form["id"])
            await ctx(request).db.execute(
                "UPDATE report_definitions SET name = %(name)s, kind = %(kind)s, point_ids = %(point_ids)s, "
                "cost_point_ids = %(cost_point_ids)s, cost_schedule = %(cost_schedule)s, "
                "tenant_ids = %(tenant_ids)s, period = %(period)s, send_hour = %(send_hour)s, "
                "send_day = %(send_day)s, recipients = %(recipients)s, formats = %(formats)s, "
                "include_anomalies = %(include_anomalies)s, enabled = %(enabled)s, last_run_for = NULL "
                "WHERE id = %(id)s", values)
        else:
            await ctx(request).db.execute(
                "INSERT INTO report_definitions (name, kind, point_ids, cost_point_ids, cost_schedule, tenant_ids, period, send_hour, "
                "send_day, recipients, formats, include_anomalies, enabled) VALUES (%(name)s, %(kind)s, "
                "%(point_ids)s, %(cost_point_ids)s, %(cost_schedule)s, %(tenant_ids)s, %(period)s, %(send_hour)s, %(send_day)s, %(recipients)s, "
                "%(formats)s, %(include_anomalies)s, %(enabled)s)", values)
        flash(request, "Report saved. It runs at its next scheduled time; use Run now to test it.")
    except (ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Report not saved: {error}", "error")
        return back(f"/reports?edit={form.get('id')}" if form.get("id") else "/reports")
    return back("/reports")


@router.post("/reports/{definition_id}/delete")
async def delete_definition(definition_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    await ctx(request).db.execute("DELETE FROM report_definitions WHERE id = %s", (definition_id,))
    return back("/reports")


@router.post("/reports/{definition_id}/run")
async def run_now(definition_id: int, request: Request, current=Depends(admin)):
    """Run for the most recent completed period; email only if asked."""
    form = await checked_form(request)
    context = ctx(request)
    definition = await context.db.fetchone("SELECT * FROM report_definitions WHERE id = %s", (definition_id,))
    if definition is None or context.scheduler is None:
        return back("/reports")
    tz = context.config.tz
    now = datetime.now(timezone.utc)
    if definition["period"] == "monthly":
        # Any instant in this month gives the month that just finished.
        scheduled = now.astimezone(tz).replace(day=1, hour=12).astimezone(timezone.utc)
    elif definition["period"] == "daily":
        scheduled = now  # yesterday
    else:
        scheduled = latest_scheduled(definition, now, tz)
    start, end = period_for(definition, scheduled, tz)
    run = await context.scheduler.run_definition(definition, start, end, email=form.get("email") == "on")
    if run["status"] == "ok":
        flash(request, f"Report built ({len(run['files'])} file(s))"
              + (f" and emailed to {', '.join(run['emailed_to'])}." if run["emailed_to"] else "."))
    else:
        flash(request, f"Report failed: {run['error']}", "error")
    return back("/reports")


@router.get("/runs/{run_id}/file/{index}")
async def download(run_id: int, index: int, request: Request, current=Depends(user)):
    run = await ctx(request).db.fetchone("SELECT files FROM report_runs WHERE id = %s", (run_id,))
    if run is None or not 0 <= index < len(run["files"]):
        return back("/reports")
    path = Path(run["files"][index])
    reports_dir = (ctx(request).config.data_dir / "reports").resolve()
    if not path.resolve().is_relative_to(reports_dir) or not path.exists():
        flash(request, "That file is no longer available.", "error")
        return back("/reports")
    media = "application/pdf" if path.suffix == ".pdf" else "text/csv"
    return FileResponse(path, media_type=media, filename=path.name)

