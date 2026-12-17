"""reportr service entry point: migrate, start the collector, scheduler and web UI."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import secrets
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn

from reportr.config import Config, load_config
from reportr.db.migrate import migrate
from reportr.db.pool import Database
from reportr.secrets_store import SecretBox, load_or_create_key

_logger = logging.getLogger("reportr")
ADMIN_PASSWORD_FILE = "initial-admin-password.txt"


def default_config_path() -> Path | None:
    """reportr.toml next to a frozen executable (Windows service), else none."""
    if getattr(sys, "frozen", False):
        candidate = Path(sys.executable).with_name("reportr.toml")
        return candidate if candidate.exists() else None
    return None


async def ensure_admin(db: Database, config: Config) -> None:
    from reportr.web.deps import hash_password

    if await db.fetchone("SELECT 1 AS ok FROM users LIMIT 1"):
        return
    password = config.security.initial_admin_password
    generated = not password
    if generated:
        password = secrets.token_urlsafe(12)
    await db.execute("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'admin')",
                     (config.security.initial_admin_user, hash_password(password)))
    if generated:
        path = config.data_dir / ADMIN_PASSWORD_FILE
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(password + "\n")
        _logger.warning("Created user '%s'. Its password is in %s — sign in and change it, then "
                        "delete the file.", config.security.initial_admin_user, path)
    else:
        _logger.info("Created user '%s' with the configured initial password",
                     config.security.initial_admin_user)


def build_app(config: Config, collect: bool = True, schedule: bool = True):
    from reportr.collector.manager import CollectorManager
    from reportr.db.timeseries import apply_retention
    from reportr.reports.scheduler import ReportScheduler
    from reportr.web.app import create_app
    from reportr.web.deps import AppContext

    config.data_dir.mkdir(parents=True, exist_ok=True)
    key = load_or_create_key(config.security.secret_key, config.data_dir)
    box = SecretBox(key)
    db = Database(config.database.url, config.database.pool_min, config.database.pool_max)
    context = AppContext(config=config, db=db, secrets=box,
                         session_secret=hashlib.sha256(b"reportr-session:" + key.encode()).hexdigest())
    app = create_app(context)

    @asynccontextmanager
    async def lifespan(_app):
        await db.open()
        await ensure_admin(db, config)
        if db.timescale:
            await apply_retention(db, config.site.retention_days)
        if collect and config.collector.enabled:
            context.collector = CollectorManager(db, box, config.data_dir, config.collector)
            await context.collector.start()
        context.scheduler = ReportScheduler(db, box, config.tz, config.data_dir / "reports",
                                            config.site.retention_days)
        if schedule:
            context.scheduler.start()
        _logger.info("reportr ready on http://%s:%s (%s)", config.http.host, config.http.port,
                     "TimescaleDB" if db.timescale else "plain PostgreSQL")
        try:
            yield
        finally:
            if context.scheduler:
                await context.scheduler.stop()
            if context.collector:
                await context.collector.stop()
            await db.close()

    app.router.lifespan_context = lifespan
    return app


def wait_and_migrate(url: str, attempts: int = 30):
    for attempt in range(attempts):
        try:
            return migrate(url)
        except Exception as error:  # noqa: BLE001 - the database may still be starting
            if attempt == attempts - 1:
                raise
            _logger.info("Waiting for the database (%s)…", type(error).__name__)
            time.sleep(2)
    raise RuntimeError("unreachable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reportr", description=__doc__)
    parser.add_argument("--config", help="path to reportr.toml (default: env REPORTR_CONFIG)")
    parser.add_argument("--migrate-only", action="store_true", help="apply database migrations and exit")
    parser.add_argument("--no-collector", action="store_true", help="web UI and reports only")
    parser.add_argument("--no-scheduler", action="store_true", help="do not run scheduled reports")
    parser.add_argument("--log-level", default=os.environ.get("REPORTR_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("asyncua").setLevel(logging.WARNING)

    config = load_config(args.config or default_config_path())
    try:
        result = wait_and_migrate(config.database.url)
    except Exception as error:  # noqa: BLE001
        _logger.error("Cannot prepare the database: %s", error)
        return 2
    if result.applied:
        _logger.info("Database migrated: %s", ", ".join(result.applied))
    if args.migrate_only:
        return 0
    if sys.platform == "win32":
        # psycopg's async connections need the selector loop on Windows.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    app = build_app(config, collect=not args.no_collector, schedule=not args.no_scheduler)
    uvicorn.run(app, host=config.http.host, port=config.http.port, log_level="warning",
                proxy_headers=False, loop="asyncio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
