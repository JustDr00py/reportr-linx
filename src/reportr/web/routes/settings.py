"""Settings: email (SMTP), users, password, and the client certificate download."""

from __future__ import annotations

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from reportr.reports.mailer import SmtpSettings, load_smtp, save_smtp, send_mail
from reportr.web.deps import admin, back, checked_form, ctx, flash, hash_password, render, user, verify_password

router = APIRouter()


@router.get("/settings")
async def settings_page(request: Request, current=Depends(user)):
    context = ctx(request)
    is_admin = current["role"] == "admin"
    smtp = await load_smtp(context.db, context.secrets) if is_admin else None
    users = await context.db.fetch(
        "SELECT id, username, role, last_login FROM users ORDER BY username") if is_admin else []
    return render(request, "settings.html", current, smtp=smtp, users=users, config=context.config,
                  fingerprint=context.collector.client_fingerprint if context.collector else "")


@router.post("/settings/smtp")
async def save_smtp_settings(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    context = ctx(request)
    previous = await load_smtp(context.db, context.secrets)
    security = str(form.get("security", "starttls"))
    settings = SmtpSettings(
        host=str(form.get("host", "")).strip(),
        port=int(form.get("port") or 587),
        security=security if security in ("starttls", "tls", "none") else "starttls",
        username=str(form.get("username", "")).strip(),
        # An empty password field keeps the stored one.
        password=str(form.get("password", "")) or previous.password,
        sender=str(form.get("sender", "")).strip(),
    )
    await save_smtp(context.db, context.secrets, settings)
    flash(request, "Email settings saved.")
    if form.get("test_to"):
        try:
            await send_mail(settings, [str(form["test_to"]).strip()], "reportr test email",
                            "Email from reportr works.")
            flash(request, f"Test email sent to {form['test_to']}.")
        except Exception as error:  # noqa: BLE001 - shown to the user
            flash(request, f"Test email failed: {type(error).__name__}: {error}", "error")
    return back("/settings")


@router.post("/settings/users")
async def add_user(request: Request, current=Depends(admin)):
    form = await checked_form(request)
    try:
        role = "admin" if form.get("role") == "admin" else "viewer"
        username = str(form.get("username", "")).strip()
        if not username:
            raise ValueError("A username is required")
        await ctx(request).db.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
            (username, hash_password(str(form.get("password", ""))), role))
        flash(request, "User added.")
    except (ValueError, psycopg.errors.UniqueViolation) as error:
        flash(request, f"User not added: {error}", "error")
    return back("/settings")


@router.post("/settings/users/{user_id}/delete")
async def delete_user(user_id: int, request: Request, current=Depends(admin)):
    await checked_form(request)
    if user_id == current["id"]:
        flash(request, "You cannot delete your own account.", "error")
        return back("/settings")
    await ctx(request).db.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return back("/settings")


@router.post("/settings/password")
async def change_password(request: Request, current=Depends(user)):
    form = await checked_form(request)
    db = ctx(request).db
    row = await db.fetchone("SELECT password_hash FROM users WHERE id = %s", (current["id"],))
    if not verify_password(row["password_hash"], str(form.get("current", ""))):
        flash(request, "The current password is wrong.", "error")
        return back("/settings")
    try:
        await db.execute("UPDATE users SET password_hash = %s WHERE id = %s",
                         (hash_password(str(form.get("new", ""))), current["id"]))
        flash(request, "Password changed.")
    except ValueError as error:
        flash(request, str(error), "error")
    return back("/settings")


@router.get("/settings/client-certificate")
async def client_certificate(request: Request, current=Depends(admin)):
    collector = ctx(request).collector
    if collector is None or collector.pki is None:
        return back("/settings")
    return FileResponse(collector.pki.certificate, media_type="application/pkix-cert",
                        filename="reportr_client_cert.der")
