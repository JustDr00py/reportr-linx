"""Tenants, their meters, rates, and the monthly bills (draft -> review -> final -> email)."""

from __future__ import annotations

import shutil
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from reportr.billing.invoices import finalize, generate_drafts, previous_month, reopen
from reportr.reports.builder import build_billing_report
from reportr.reports.mailer import load_smtp, send_mail
from reportr.web.deps import admin, back, checked_form, ctx, flash, render, user

router = APIRouter()


def _decimal(text, default: str | None = None) -> Decimal:
    try:
        value = Decimal(str(text if text is not None else "").strip() or (default or ""))
    except InvalidOperation as error:
        raise ValueError(f"Not a number: {text!r}") from error
    if not value.is_finite() or value < 0:
        raise ValueError(f"Not a valid amount: {text!r}")
    return value


def _date_or_none(text) -> date | None:
    text = str(text or "").strip()
    return date.fromisoformat(text) if text else None


def _emails(text) -> list[str]:
    emails = [part.strip() for part in str(text or "").replace(";", ",").split(",") if part.strip()]
    for email in emails:
        if "@" not in email or " " in email:
            raise ValueError(f"Not an email address: {email}")
    return emails


def _month(text: str | None) -> tuple[int, int]:
    if text:
        year, month = text.split("-")
        return int(year), int(month)
    return previous_month(datetime.now(timezone.utc).date())


@router.get("/tenants")
async def tenants_page(request: Request, current=Depends(user)):
    db = ctx(request).db
    tenants = await db.fetch(
        "SELECT t.*, count(m.id) AS meters FROM tenants t LEFT JOIN tenant_meters m ON m.tenant_id = t.id "
        "GROUP BY t.id ORDER BY t.name")
    schedules = [row["schedule"] for row in await db.fetch("SELECT DISTINCT schedule FROM rates ORDER BY 1")]
    return render(request, "tenants.html", current, tenants=tenants, schedules=schedules or ["default"])


@router.post("/tenants")
async def save_tenant(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    tenant_id = str(form.get("id", "")).strip()
    try:
        values = (str(form.get("name", "")).strip(), _emails(form.get("emails")),
                  str(form.get("rate_schedule", "default")).strip() or "default",
                  str(form.get("notes", "")).strip(), form.get("active", "on") == "on")
        if not values[0]:
            raise ValueError("A name is required")
        if tenant_id:
            await ctx(request).db.execute(
                "UPDATE tenants SET name = %s, emails = %s, rate_schedule = %s, notes = %s, active = %s "
                "WHERE id = %s", (*values, int(tenant_id)))
            flash(request, "Tenant saved.")
        else:
            row = await ctx(request).db.fetchone(
                "INSERT INTO tenants (name, emails, rate_schedule, notes, active) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id", values)
            flash(request, "Tenant added. Now add its meter(s).")
            return back(f"/tenants/{row['id']}")
    except (ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Not saved: {error}", "error")
    return back(f"/tenants/{tenant_id}" if tenant_id else "/tenants")


@router.get("/tenants/{tenant_id}")
async def tenant_page(tenant_id: int, request: Request, current=Depends(user)):
    db = ctx(request).db
    tenant = await db.fetchone("SELECT * FROM tenants WHERE id = %s", (tenant_id,))
    if tenant is None:
        return back("/tenants")
    meters = await db.fetch(
        "SELECT m.*, k.display_name AS kwh_name, k.unit AS kwh_unit, kd.name AS kwh_device, "
        "p.display_name AS power_name, c.display_name AS check_name "
        "FROM tenant_meters m JOIN points k ON k.id = m.kwh_point_id JOIN devices kd ON kd.id = k.device_id "
        "LEFT JOIN points p ON p.id = m.power_point_id LEFT JOIN points c ON c.id = m.check_point_id "
        "WHERE m.tenant_id = %s ORDER BY m.name", (tenant_id,))
    readings = await db.fetch(
        "SELECT r.*, m.name AS meter FROM manual_readings r JOIN tenant_meters m ON m.id = r.meter_id "
        "WHERE m.tenant_id = %s ORDER BY r.at DESC", (tenant_id,))
    points = await db.fetch(
        "SELECT p.id, p.display_name, p.path, p.kind, p.unit, d.name AS device FROM points p "
        "JOIN devices d ON d.id = p.device_id WHERE p.kind IN ('energy_counter', 'power', 'analog') "
        "ORDER BY d.name, p.path")
    invoices = await db.fetch(
        "SELECT * FROM invoices WHERE tenant_id = %s ORDER BY period_start DESC LIMIT 24", (tenant_id,))
    return render(request, "tenant.html", current, tenant=tenant, meters=meters, readings=readings,
                  points=points, invoices=invoices)


@router.post("/tenants/{tenant_id}/delete")
async def delete_tenant(tenant_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    try:
        await ctx(request).db.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))
    except psycopg.errors.ForeignKeyViolation:
        flash(request, "This tenant has invoices; mark it inactive instead.", "error")
        return back(f"/tenants/{tenant_id}")
    return back("/tenants")


@router.post("/tenants/{tenant_id}/meters")
async def save_meter(tenant_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)

    def optional_point(name):
        value = str(form.get(name, "")).strip()
        return int(value) if value else None

    try:
        values = {
            "tenant_id": tenant_id,
            "name": str(form.get("name", "")).strip() or "Meter",
            "kwh": int(form["kwh_point_id"]),
            "power": optional_point("power_point_id"),
            "check": optional_point("check_point_id"),
            "kwh_scale": _decimal(form.get("kwh_scale"), "1"),
            "power_scale": _decimal(form.get("power_scale"), "0.001"),
            "multiplier": _decimal(form.get("multiplier"), "1"),
            "active_from": _date_or_none(form.get("active_from")),
            "active_to": _date_or_none(form.get("active_to")),
        }
        if form.get("meter_id"):
            values["id"] = int(form["meter_id"])
            await ctx(request).db.execute(
                "UPDATE tenant_meters SET name = %(name)s, kwh_point_id = %(kwh)s, power_point_id = %(power)s, "
                "check_point_id = %(check)s, kwh_scale = %(kwh_scale)s, power_scale = %(power_scale)s, "
                "multiplier = %(multiplier)s, active_from = %(active_from)s, active_to = %(active_to)s "
                "WHERE id = %(id)s AND tenant_id = %(tenant_id)s", values)
        else:
            await ctx(request).db.execute(
                "INSERT INTO tenant_meters (tenant_id, name, kwh_point_id, power_point_id, check_point_id, "
                "kwh_scale, power_scale, multiplier, active_from, active_to) VALUES (%(tenant_id)s, %(name)s, "
                "%(kwh)s, %(power)s, %(check)s, %(kwh_scale)s, %(power_scale)s, %(multiplier)s, "
                "%(active_from)s, %(active_to)s)", values)
        flash(request, "Meter saved.")
    except (KeyError, ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Meter not saved: {error}", "error")
    return back(f"/tenants/{tenant_id}")


@router.post("/tenants/{tenant_id}/meters/{meter_id}/delete")
async def delete_meter(tenant_id: int, meter_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    await ctx(request).db.execute("DELETE FROM tenant_meters WHERE id = %s AND tenant_id = %s",
                                  (meter_id, tenant_id))
    return back(f"/tenants/{tenant_id}")


@router.post("/tenants/{tenant_id}/readings")
async def add_reading(tenant_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    tz = ctx(request).config.tz
    try:
        at = datetime.fromisoformat(str(form["at"]))
        at = at if at.tzinfo else at.replace(tzinfo=tz)
        added = await ctx(request).db.execute(
            "INSERT INTO manual_readings (meter_id, at, reading, note) SELECT %s, %s, %s, %s "
            "WHERE EXISTS (SELECT 1 FROM tenant_meters WHERE id = %s AND tenant_id = %s)",
            (int(form["meter_id"]), at, float(form["reading"]), str(form.get("note", "")),
             int(form["meter_id"]), tenant_id))
        flash(request, "Reading saved." if added else "Unknown meter.", "ok" if added else "error")
    except (KeyError, ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Reading not saved: {error}", "error")
    return back(f"/tenants/{tenant_id}")


@router.post("/tenants/{tenant_id}/readings/{reading_id}/delete")
async def delete_reading(tenant_id: int, reading_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    await ctx(request).db.execute(
        "DELETE FROM manual_readings r USING tenant_meters m WHERE r.id = %s AND m.id = r.meter_id "
        "AND m.tenant_id = %s", (reading_id, tenant_id))
    return back(f"/tenants/{tenant_id}")


@router.get("/rates")
async def rates_page(request: Request, current=Depends(user)):
    rates = await ctx(request).db.fetch("SELECT * FROM rates ORDER BY schedule, effective_from DESC")
    return render(request, "rates.html", current, rates=rates)


@router.post("/rates")
async def add_rate(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    try:
        await ctx(request).db.execute(
            "INSERT INTO rates (schedule, price_per_kwh, currency, effective_from, note) "
            "VALUES (%s, %s, %s, %s, %s)",
            (str(form.get("schedule", "default")).strip() or "default", _decimal(form.get("price_per_kwh")),
             (str(form.get("currency", "USD")).strip() or "USD").upper()[:3],
             date.fromisoformat(str(form.get("effective_from"))), str(form.get("note", "")).strip()))
        flash(request, "Rate added. It applies to bills whose month starts on or after its date.")
    except (ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"Rate not added: {error}", "error")
    return back("/rates")


@router.post("/rates/{rate_id}/delete")
async def delete_rate(rate_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    await ctx(request).db.execute("DELETE FROM rates WHERE id = %s", (rate_id,))
    return back("/rates")


@router.get("/bills")
async def bills_page(request: Request, month: str | None = None, current=Depends(user)):
    year, month_number = _month(month)
    invoices = await ctx(request).db.fetch(
        "SELECT i.*, t.name AS tenant, t.emails FROM invoices i JOIN tenants t ON t.id = i.tenant_id "
        "WHERE i.period_start = %s ORDER BY t.name", (date(year, month_number, 1),))
    total = sum((invoice["amount"] for invoice in invoices), Decimal(0))
    return render(request, "bills.html", current, invoices=invoices, month=f"{year}-{month_number:02d}",
                  total=total)


@router.post("/bills/generate")
async def generate(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    year, month = _month(str(form.get("month", "")) or None)
    outcome = await generate_drafts(ctx(request).db, year, month, ctx(request).config.tz)
    errors = {name: result for name, result in outcome.items() if result.startswith("error")}
    flash(request, f"Calculated {len(outcome) - len(errors)} bill(s) for {year}-{month:02d}.")
    for name, result in errors.items():
        flash(request, f"{name}: {result}", "error")
    return back(f"/bills?month={year}-{month:02d}")


@router.post("/bills/{invoice_id}/finalize")
async def finalize_bill(invoice_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    if await finalize(ctx(request).db, invoice_id, current["username"]):
        flash(request, "Bill finalized; it will not change any more.")
    return back(f"/bills?month={form.get('month', '')}")


@router.post("/bills/{invoice_id}/reopen")
async def reopen_bill(invoice_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    if await reopen(ctx(request).db, invoice_id):
        flash(request, "Bill reopened as a draft. Recalculate to update it.")
    return back(f"/bills?month={form.get('month', '')}")


async def _single_bill_pdf(request: Request, invoice: dict, directory: Path) -> Path:
    files = await build_billing_report(
        ctx(request).db, ctx(request).config.tz, invoice["period_start"].year,
        invoice["period_start"].month, [invoice["tenant_id"]], directory, ["pdf"],
        title=f"Energy bill {invoice['tenant']}")
    return files[0]


@router.get("/bills/{invoice_id}.pdf")
async def bill_pdf(invoice_id: int, request: Request, current=Depends(user)):
    invoice = await ctx(request).db.fetchone(
        "SELECT i.*, t.name AS tenant FROM invoices i JOIN tenants t ON t.id = i.tenant_id WHERE i.id = %s",
        (invoice_id,))
    if invoice is None:
        return back("/bills")
    directory = Path(tempfile.mkdtemp(prefix="reportr-bill-"))
    try:
        path = await _single_bill_pdf(request, invoice, directory)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return FileResponse(path, media_type="application/pdf", filename=path.name,
                        background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True))


@router.post("/bills/{invoice_id}/email")
async def email_bill(invoice_id: int, request: Request, current=Depends(admin)):
    form = await checked_form(request)
    context = ctx(request)
    invoice = await context.db.fetchone(
        "SELECT i.*, t.name AS tenant, t.emails FROM invoices i JOIN tenants t ON t.id = i.tenant_id "
        "WHERE i.id = %s", (invoice_id,))
    month = form.get("month", "")
    if invoice is None or invoice["status"] != "final":
        flash(request, "Only finalized bills can be emailed to a tenant.", "error")
        return back(f"/bills?month={month}")
    if not invoice["emails"]:
        flash(request, f"{invoice['tenant']} has no email address.", "error")
        return back(f"/bills?month={month}")
    with tempfile.TemporaryDirectory(prefix="reportr-bill-") as directory:
        path = await _single_bill_pdf(request, invoice, Path(directory))
        try:
            await send_mail(await load_smtp(context.db, context.secrets), list(invoice["emails"]),
                            f"Energy bill {invoice['period_start']:%B %Y} — {invoice['tenant']}",
                            f"Please find attached your energy bill for {invoice['period_start']:%B %Y}: "
                            f"{invoice['kwh']:,.3f} kWh, amount {invoice['amount']:,.2f} {invoice['currency']}.",
                            [path])
        except Exception as error:  # noqa: BLE001 - shown to the user
            flash(request, f"Email failed: {error}", "error")
            return back(f"/bills?month={month}")
    await context.db.execute("UPDATE invoices SET emailed_at = now() WHERE id = %s", (invoice_id,))
    flash(request, f"Emailed the bill to {', '.join(invoice['emails'])}.")
    return back(f"/bills?month={month}")
