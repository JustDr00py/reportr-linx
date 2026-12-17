"""Trend viewer, CSV export, saved views, and the Health page."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from reportr.db.timeseries import trend_series
from reportr.reports.builder import load_points, point_label
from reportr.web.deps import admin, back, checked_form, ctx, render, user

router = APIRouter()
RANGES = {"1h": timedelta(hours=1), "6h": timedelta(hours=6), "24h": timedelta(days=1),
          "7d": timedelta(days=7), "30d": timedelta(days=30), "90d": timedelta(days=90),
          "365d": timedelta(days=365)}
MAX_PENS = 12


def _parse_ids(text: str) -> list[int]:
    return [int(part) for part in text.split(",") if part.strip().isdigit()][:MAX_PENS]


def _window(range_name: str, start: str | None, end: str | None, tz) -> tuple[datetime, datetime]:
    if start and end:
        begin = datetime.fromisoformat(start)
        finish = datetime.fromisoformat(end)
        begin = begin if begin.tzinfo else begin.replace(tzinfo=tz)
        finish = finish if finish.tzinfo else finish.replace(tzinfo=tz)
        if finish <= begin:
            raise ValueError("The end must be after the start")
        return begin.astimezone(timezone.utc), finish.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    return now - RANGES.get(range_name, RANGES["24h"]), now


@router.get("/trends")
async def trends_page(request: Request, current=Depends(user)):
    context = ctx(request)
    points = await context.db.fetch(
        "SELECT p.id, p.display_name, p.path, p.unit, p.kind, d.name AS device FROM points p "
        "JOIN devices d ON d.id = p.device_id WHERE p.kind <> 'text' ORDER BY d.name, p.path")
    views = await context.db.fetch("SELECT * FROM trend_views ORDER BY name")
    return render(request, "trends.html", current, points=points, views=views,
                  ranges=list(RANGES), max_pens=MAX_PENS)


@router.get("/api/trend")
async def trend_data(request: Request, points: str = Query(""), range: str = "24h",
                     start: str | None = None, end: str | None = None, current=Depends(user)):
    context = ctx(request)
    try:
        begin, finish = _window(range, start, end, context.config.tz)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    rows = await load_points(context.db, _parse_ids(points))
    resolution, series = await trend_series(context.db, [row["key"] for row in rows], begin, finish)
    return {
        "resolution": resolution,
        "start": begin.timestamp(),
        "end": finish.timestamp(),
        "series": [
            {"id": row["id"], "label": point_label(row), "unit": row["unit"], "kind": row["kind"],
             "t": [item.at.timestamp() for item in series[row["key"]]],
             "v": [item.avg for item in series[row["key"]]],
             "min": [item.min for item in series[row["key"]]],
             "max": [item.max for item in series[row["key"]]]}
            for row in rows
        ],
    }


@router.get("/trends.csv")
async def trend_csv(request: Request, points: str = Query(""), range: str = "24h",
                    start: str | None = None, end: str | None = None, current=Depends(user)):
    context = ctx(request)
    tz = context.config.tz
    begin, finish = _window(range, start, end, tz)
    rows = await load_points(context.db, _parse_ids(points))
    resolution, series = await trend_series(context.db, [row["key"] for row in rows], begin, finish)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["timestamp", "device", "point", "unit", "avg", "min", "max", "resolution"])
    for row in rows:
        for item in series[row["key"]]:
            writer.writerow([item.at.astimezone(tz).isoformat(), row["device"], row["display_name"],
                             row["unit"], item.avg, item.min, item.max, resolution])
    name = f"trend_{begin.astimezone(tz):%Y%m%d%H%M}-{finish.astimezone(tz):%Y%m%d%H%M}.csv"
    return StreamingResponse(iter([buffer.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/trends/views")
async def save_view(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    name = str(form.get("name", "")).strip()
    ids = _parse_ids(str(form.get("points", "")))
    if name and ids:
        await ctx(request).db.execute(
            "INSERT INTO trend_views (name, point_ids, range_name) VALUES (%s, %s, %s) "
            "ON CONFLICT (name) DO UPDATE SET point_ids = EXCLUDED.point_ids, range_name = EXCLUDED.range_name",
            (name, ids, str(form.get("range", "24h"))))
    return back("/trends")


@router.post("/trends/views/{view_id}/delete")
async def delete_view(view_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    await ctx(request).db.execute("DELETE FROM trend_views WHERE id = %s", (view_id,))
    return back("/trends")


async def _health(request: Request) -> dict:
    context = ctx(request)
    collector = context.collector.status() if context.collector else {"writer": {}, "devices": {}}
    counts = await context.db.fetchone(
        "SELECT (SELECT count(*) FROM devices) AS devices, (SELECT count(*) FROM points) AS points, "
        "(SELECT count(*) FROM points WHERE enabled) AS recording")
    newest = await context.db.fetchone(
        "SELECT max(timestamp) AS at FROM samples WHERE timestamp > now() - INTERVAL '1 day'")
    failed = await context.db.fetch(
        "SELECT name, started_at, error FROM report_runs WHERE status = 'failed' "
        "AND started_at > now() - INTERVAL '7 days' ORDER BY started_at DESC LIMIT 5")
    return {"timescale": context.db.timescale, "counts": counts, "newest_sample": newest["at"],
            "collector": collector, "failed_reports": failed}


@router.get("/health")
async def health_page(request: Request, current=Depends(user)):
    return render(request, "health.html", current, health=await _health(request))


@router.get("/api/health")
async def health_api(request: Request):
    """Unauthenticated liveness probe for Docker/WinSW: database reachable, collector state."""
    context = ctx(request)
    try:
        await context.db.fetchone("SELECT 1 AS ok")
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "database": False}, status_code=503)
    devices = context.collector.status()["devices"] if context.collector else {}
    return {"ok": True, "database": True,
            "devices_connected": sum(1 for item in devices.values() if item["state"] == "connected"),
            "devices": len(devices)}
