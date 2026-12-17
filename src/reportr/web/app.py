"""FastAPI application: server-rendered pages plus a small JSON API for trends and health."""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from reportr.web.deps import (
    AppContext,
    Forbidden,
    LoginRequired,
    back,
    checked_form,
    ctx,
    flash,
    render,
    user,
    verify_password,
)


def create_app(context: AppContext) -> FastAPI:
    app = FastAPI(title="reportr", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = context
    app.add_middleware(
        SessionMiddleware,
        secret_key=context.session_secret,
        session_cookie="reportr_session",
        max_age=12 * 3600,
        same_site="lax",
        https_only=context.config.http.secure_cookies,
    )
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, _: LoginRequired):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "login required"}, status_code=401)
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    @app.exception_handler(Forbidden)
    async def forbidden(request: Request, _: Forbidden):
        return HTMLResponse("Forbidden: this needs an administrator, or the form expired "
                            "(reload the page and try again).", status_code=403)

    @app.get("/login")
    async def login_page(request: Request, next: str = "/"):
        safe = next if next.startswith("/") and not next.startswith("//") else "/"
        return render(request, "login.html", None, next=safe)

    @app.post("/login")
    async def login(request: Request):
        form = await checked_form(request)
        row = await ctx(request).db.fetchone(
            "SELECT id, password_hash FROM users WHERE username = %s",
            (str(form.get("username", "")).strip(),))
        if row is None or not verify_password(row["password_hash"], str(form.get("password", ""))):
            flash(request, "Wrong username or password.", "error")
            return back("/login")
        csrf = request.session.get("csrf")
        request.session.clear()
        request.session["user_id"] = row["id"]
        request.session["csrf"] = csrf
        await ctx(request).db.execute("UPDATE users SET last_login = now() WHERE id = %s", (row["id"],))
        target = str(form.get("next", "/"))
        return back(target if target.startswith("/") and not target.startswith("//") else "/")

    @app.post("/logout")
    async def logout(request: Request):
        await checked_form(request)
        request.session.clear()
        return back("/login")

    @app.get("/")
    async def home(request: Request, current=Depends(user)):
        return back("/health")

    from reportr.web.routes import billing, devices, reports, settings, trends

    for module in (devices, trends, billing, reports, settings):
        app.include_router(module.router)
    return app
