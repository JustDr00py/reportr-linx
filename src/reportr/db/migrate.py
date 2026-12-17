"""Apply the SQL files in ``migrations/`` in order, once each.

``NNNN_name.sql`` always applies. ``NNNN_name.timescale.sql`` / ``NNNN_name.plain.sql`` are
alternatives: the TimescaleDB one when the extension is available, the plain one otherwise.
A file whose first line is ``-- reportr:no-transaction`` runs statement by statement in
autocommit (continuous aggregates cannot be created inside a transaction).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from importlib import resources

import psycopg

_logger = logging.getLogger(__name__)
_LOCK_KEY = 7_303_656_111  # pg_advisory_lock key: one migrator at a time
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+(?:\.(timescale|plain))?\.sql$")


@dataclass
class MigrationResult:
    timescale: bool
    applied: list[str] = field(default_factory=list)


def _migration_files() -> dict[str, dict[str, str]]:
    """version -> {variant ('' / 'timescale' / 'plain'): file name}."""
    found: dict[str, dict[str, str]] = {}
    for entry in resources.files("reportr.db.migrations").iterdir():
        match = _NAME.match(entry.name)
        if match:
            found.setdefault(match.group(1), {})[match.group(2) or ""] = entry.name
    return dict(sorted(found.items()))


def split_statements(sql: str) -> list[str]:
    """Split on semicolons that end a line (no dollar-quoted bodies in our files)."""
    without_comments = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    parts = re.split(r";\s*$", without_comments, flags=re.MULTILINE)
    return [part.strip() for part in parts if part.strip()]


def _enable_timescale(connection: psycopg.Connection) -> bool:
    if connection.execute(
        "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'"
    ).fetchone():
        return True
    if not connection.execute(
        "SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'"
    ).fetchone():
        _logger.warning("TimescaleDB is not installed on this server; using plain PostgreSQL")
        return False
    try:
        connection.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    except psycopg.Error as error:
        _logger.warning(
            "TimescaleDB is available but could not be enabled (%s). Ask the database "
            "administrator to run CREATE EXTENSION timescaledb; using plain PostgreSQL for now",
            type(error).__name__,
        )
        return False
    return True


def migrate(dsn: str) -> MigrationResult:
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
        try:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       version    TEXT PRIMARY KEY,
                       variant    TEXT NOT NULL DEFAULT '',
                       applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
            )
            done = dict(connection.execute("SELECT version, variant FROM schema_migrations").fetchall())
            # Once a database has started plain, stay plain: converting later is a manual step.
            if "0002" in done:
                timescale = done["0002"] == "timescale"
            else:
                timescale = _enable_timescale(connection)
            result = MigrationResult(timescale=timescale)
            for version, variants in _migration_files().items():
                if version in done:
                    continue
                variant = "" if "" in variants else ("timescale" if timescale else "plain")
                name = variants.get(variant)
                if name is None:
                    raise RuntimeError(f"Migration {version} has no {variant or 'base'} variant")
                sql = resources.files("reportr.db.migrations").joinpath(name).read_text("utf-8")
                _apply(connection, sql)
                connection.execute(
                    "INSERT INTO schema_migrations (version, variant) VALUES (%s, %s)",
                    (version, variant),
                )
                result.applied.append(name)
                _logger.info("Applied migration %s", name)
            return result
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))


def _apply(connection: psycopg.Connection, sql: str) -> None:
    statements = split_statements(sql)
    if sql.startswith("-- reportr:no-transaction"):
        for statement in statements:
            connection.execute(statement)
        return
    with connection.transaction():
        for statement in statements:
            connection.execute(statement)


def uses_timescale(connection: psycopg.Connection) -> bool:
    row = connection.execute(
        "SELECT variant FROM schema_migrations WHERE version = '0002'"
    ).fetchone()
    return bool(row and row[0] == "timescale")
