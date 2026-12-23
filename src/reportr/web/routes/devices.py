"""Devices (LINX OPC UA servers), browsing their address space, and the recorded points."""

from __future__ import annotations

import time

import psycopg
from fastapi import APIRouter, Depends, Request

from reportr.collector.session import describe_connect_failure
from reportr.core.models import DataPoint
from reportr.core.opcua.client import validate_endpoint
from reportr.db.timeseries import latest_values
from reportr.web.deps import admin, back, checked_form, ctx, flash, render, user

router = APIRouter()
KINDS = ["analog", "binary", "multistate", "energy_counter", "power", "text"]
TEXT_TYPES = {"string", "localizedtext", "bytestring", "datetime", "guid", "xmlelement"}
_browse_cache: dict[int, tuple[float, list[DataPoint]]] = {}
BROWSE_CACHE_SECONDS = 30 * 60


def guess_kind(point: DataPoint) -> str:
    """A first guess from the data type and the name (WattNode/LINX naming); editable later."""
    name = f"{point.path}/{point.display_name}".lower()
    data_type = point.data_type.lower()
    if data_type == "boolean":
        return "binary"
    if data_type in TEXT_TYPES:
        return "text"
    if "powersumnr" in name or "kwh" in name or "energy" in name:
        return "energy_counter"
    if "powersum" in name or "watts" in name or name.endswith("power"):
        return "power"
    return "analog"


def _new_folder(name: str) -> dict:
    return {"name": name, "folders": {}, "rows": [], "total": 0, "recorded": 0, "open": False}


def browse_tree(rows: list[dict]) -> dict:
    """Nest the browse rows into the device's folders, following each point's path."""
    root = _new_folder("")
    for row in rows:
        *parents, leaf = row["point"].path.split("/")
        row["name"] = leaf or row["point"].display_name
        folder = root
        for name in [None, *parents]:
            if name is not None:
                folder = folder["folders"].setdefault(name, _new_folder(name))
            folder["total"] += 1
            folder["recorded"] += bool(row["recorded"])
        folder["rows"].append(row)
    # Start with the top level open, through folders that hold nothing but one folder.
    folder = root
    while len(folder["folders"]) == 1 and not folder["rows"]:
        folder = next(iter(folder["folders"].values()))
        folder["open"] = True
    return root


def _device_form(form) -> dict:
    name = str(form.get("name", "")).strip()
    endpoint = str(form.get("endpoint", "")).strip()
    if not name or "|" in name or "/" in name:
        raise ValueError("The name is required and may not contain | or /")
    validate_endpoint(endpoint)
    security_mode = "none" if form.get("security_mode") == "none" else "sign_encrypt"
    sampling = int(form.get("sampling_ms") or 1000)
    if sampling < 100:
        raise ValueError("Sampling interval must be at least 100 ms")
    return {"name": name, "endpoint": endpoint, "security_mode": security_mode,
            "username": str(form.get("username", "")).strip(), "sampling_ms": sampling,
            "enabled": form.get("enabled") == "on"}


async def _reload(request: Request) -> None:
    collector = ctx(request).collector
    if collector is not None:
        await collector.reload()


@router.get("/devices")
async def devices_page(request: Request, current=Depends(user)):
    context = ctx(request)
    devices = await context.db.fetch(
        "SELECT d.*, count(p.id) AS points FROM devices d LEFT JOIN points p ON p.device_id = d.id "
        "GROUP BY d.id ORDER BY d.name")
    status = context.collector.status()["devices"] if context.collector else {}
    fingerprint = context.collector.client_fingerprint if context.collector else ""
    return render(request, "devices.html", current, devices=devices, status=status,
                  fingerprint=fingerprint)


@router.post("/devices")
async def create_device(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    context = ctx(request)
    try:
        values = _device_form(form)
        await context.db.execute(
            "INSERT INTO devices (name, endpoint, security_mode, username, password_enc, sampling_ms, enabled) "
            "VALUES (%(name)s, %(endpoint)s, %(security_mode)s, %(username)s, %(password)s, "
            "%(sampling_ms)s, %(enabled)s)",
            {**values, "password": context.secrets.encrypt(str(form.get("password", "")))},
        )
    except (ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Could not add the device: {error}", "error")
        return back("/devices")
    flash(request, f"Added {values['name']}. Fetch its server certificate, then browse its points.")
    await _reload(request)
    return back("/devices")


@router.post("/devices/{device_id}")
async def update_device(device_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    context = ctx(request)
    existing = await context.db.fetchone("SELECT name FROM devices WHERE id = %s", (device_id,))
    if existing is None:
        return back("/devices")
    try:
        # The name keys the stored samples, so it never changes after creation.
        values = _device_form({**dict(form), "name": existing["name"]})
    except ValueError as error:
        flash(request, str(error), "error")
        return back("/devices")
    await context.db.execute(
        "UPDATE devices SET endpoint = %(endpoint)s, security_mode = %(security_mode)s, "
        "username = %(username)s, sampling_ms = %(sampling_ms)s, enabled = %(enabled)s WHERE id = %(id)s",
        {**values, "id": device_id})
    if form.get("password"):
        await context.db.execute("UPDATE devices SET password_enc = %s WHERE id = %s",
                                 (context.secrets.encrypt(str(form["password"])), device_id))
    if form.get("clear_password") == "on":
        await context.db.execute("UPDATE devices SET password_enc = '' WHERE id = %s", (device_id,))
    flash(request, "Device saved.")
    await _reload(request)
    return back("/devices")


@router.post("/devices/{device_id}/delete")
async def delete_device(device_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    context = ctx(request)
    row = await context.db.fetchone("SELECT name FROM devices WHERE id = %s", (device_id,))
    if row is None:
        return back("/devices")
    try:
        await context.db.execute("DELETE FROM devices WHERE id = %s", (device_id,))
    except psycopg.errors.ForeignKeyViolation:
        flash(request, "A tenant meter uses a point of this device; remove the meter first.", "error")
        return back("/devices")
    if form.get("delete_data") == "on":
        await context.db.execute("DELETE FROM samples WHERE starts_with(node_id, %s)", (row["name"] + "|",))
    flash(request, f"Removed {row['name']}.")
    await _reload(request)
    return back("/devices")


def _reason(error: Exception) -> str:
    """A readable cause, also for exceptions without text (asyncua timeouts have none)."""
    if isinstance(error, ValueError) and str(error):
        return str(error)
    return describe_connect_failure(error, set())


@router.post("/devices/{device_id}/certificate")
async def fetch_certificate(device_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    try:
        fingerprint = await ctx(request).collector.fetch_server_certificate(device_id)
    except Exception as error:  # noqa: BLE001 - shown to the user
        flash(request, f"Could not fetch the server certificate. {_reason(error)}", "error")
        return back("/devices")
    flash(request, f"Saved the device certificate. Compare its fingerprint with the device: {fingerprint}")
    await _reload(request)
    return back("/devices")


@router.get("/devices/{device_id}/browse")
async def browse(device_id: int, request: Request, refresh: int = 0, current=Depends(admin)):
    context = ctx(request)
    device = await context.db.fetchone("SELECT * FROM devices WHERE id = %s", (device_id,))
    if device is None:
        return back("/devices")
    cached = _browse_cache.get(device_id)
    if refresh or cached is None or time.monotonic() - cached[0] > BROWSE_CACHE_SECONDS:
        try:
            points = await context.collector.browse(device_id)
        except Exception as error:  # noqa: BLE001 - shown to the user
            flash(request, f"Browse failed. {_reason(error)}", "error")
            return back("/devices")
        _browse_cache[device_id] = (time.monotonic(), points)
    else:
        points = cached[1]
    recorded = {row["node_id"] for row in await context.db.fetch(
        "SELECT node_id FROM points WHERE device_id = %s", (device_id,))}
    rows = [{"point": point, "kind": guess_kind(point), "recorded": point.node_id in recorded}
            for point in sorted(points, key=lambda p: p.path.casefold())]
    return render(request, "browse.html", current, device=device, rows=rows,
                  tree=browse_tree(rows), kinds=KINDS)


@router.post("/devices/{device_id}/points")
async def add_points(device_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request, per_point=True)
    context = ctx(request)
    device = await context.db.fetchone("SELECT name FROM devices WHERE id = %s", (device_id,))
    cached = _browse_cache.get(device_id)
    if device is None or cached is None:
        flash(request, "Browse the device again before adding points.", "error")
        return back(f"/devices/{device_id}/browse")
    by_id = {point.node_id: point for point in cached[1]}
    added = 0
    for node_id in form.getlist("node_id"):
        point = by_id.get(str(node_id))
        if point is None:
            continue
        kind = str(form.get(f"kind:{node_id}", "")) or guess_kind(point)
        kind = kind if kind in KINDS else "analog"
        added += await context.db.execute(
            "INSERT INTO points (device_id, node_id, key, path, display_name, data_type, unit, kind) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (device_id, node_id) DO NOTHING",
            (device_id, point.node_id, f"{device['name']}|{point.node_id}", point.path,
             point.display_name, point.data_type, point.unit, kind))
    flash(request, f"Recording {added} new point(s).")
    await _reload(request)
    return back("/points")


@router.get("/points")
async def points_page(request: Request, current=Depends(user)):
    context = ctx(request)
    points = await context.db.fetch(
        "SELECT p.*, d.name AS device FROM points p JOIN devices d ON d.id = p.device_id "
        "ORDER BY d.name, p.path, p.display_name")
    latest = await latest_values(context.db, [point["key"] for point in points])
    return render(request, "points.html", current, points=points, latest=latest, kinds=KINDS)


@router.post("/points/{point_id}")
async def update_point(point_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    kind = str(form.get("kind", "analog"))
    await ctx(request).db.execute(
        "UPDATE points SET kind = %s, unit = %s, display_name = %s, enabled = %s WHERE id = %s",
        (kind if kind in KINDS else "analog", str(form.get("unit", "")).strip(),
         str(form.get("display_name", "")).strip() or "point", form.get("enabled") == "on", point_id))
    await _reload(request)
    return back("/points")


@router.post("/points/{point_id}/delete")
async def delete_point(point_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    try:
        await ctx(request).db.execute("DELETE FROM points WHERE id = %s", (point_id,))
        flash(request, "Stopped recording the point. Its stored samples are kept.")
    except psycopg.errors.ForeignKeyViolation:
        flash(request, "A tenant meter uses this point; remove the meter first.", "error")
    await _reload(request)
    return back("/points")
