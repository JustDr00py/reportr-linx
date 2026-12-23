"""Shared web plumbing: app context, login, roles, CSRF-checked forms, templates."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from reportr.config import Config
from reportr.db.pool import Database
from reportr.secrets_store import SecretBox

hasher = PasswordHasher()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@dataclass
class AppContext:
    config: Config
    db: Database
    secrets: SecretBox
    session_secret: str = ""   # signs the session cookie (derived from the secret key)
    collector: Any = None      # CollectorManager when this process collects
    scheduler: Any = None      # ReportScheduler


class LoginRequired(Exception):
    pass


class Forbidden(Exception):
    pass


def ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("Passwords need at least 8 characters")
    return hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:  # noqa: BLE001 - malformed hash
        return False


async def user(request: Request) -> dict:
    user_id = request.session.get("user_id")
    if not user_id:
        raise LoginRequired()
    row = await ctx(request).db.fetchone(
        "SELECT id, username, role FROM users WHERE id = %s", (user_id,))
    if row is None:
        request.session.clear()
        raise LoginRequired()
    return row


async def admin(request: Request) -> dict:
    current = await user(request)
    if current["role"] != "admin":
        raise Forbidden()
    return current


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def checked_form(request: Request, *, per_point: bool = False) -> FormData:
    """The submitted form, after checking its CSRF token against the session.

    Forms that list points (``per_point``) send up to two fields for each one, which passes
    Starlette's default limit of 1000 on larger devices. Only use it on admin routes.
    """
    max_fields = 1000
    if per_point:
        max_fields += 2 * ctx(request).config.collector.browse_max_nodes
    form = await request.form(max_fields=max_fields)
    expected = request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(str(form.get("csrf", "")), expected):
        raise Forbidden()
    return form


def flash(request: Request, message: str, kind: str = "ok") -> None:
    # Reassign (not append) so the session middleware sees the change and saves the cookie.
    request.session["flash"] = [*request.session.get("flash", []), [kind, message]]


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def render(request: Request, template: str, current: dict | None = None, **values) -> Any:
    tz = ctx(request).config.tz
    messages = request.session.pop("flash", [])

    def local(moment: datetime | None, pattern: str = "%Y-%m-%d %H:%M") -> str:
        return moment.astimezone(tz).strftime(pattern) if moment else "–"

    def number(value, digits: int = 2) -> str:
        if value is None:
            return "–"
        if isinstance(value, Decimal):
            return f"{value:,.{digits}f}"
        return f"{float(value):,.{digits}f}"

    return templates.TemplateResponse(
        request,
        template,
        {"user": current, "csrf": csrf_token(request), "messages": messages, "local": local,
         "number": number, "tz": tz.key, **values},
    )
