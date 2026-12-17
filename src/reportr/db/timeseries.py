"""Sample writes and the time-series queries behind trends, stats and billing."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from reportr.core.models import Sample
from reportr.core.storage.serialization import to_json_text
from reportr.db.pool import Database

RAW_LIMIT = 50_000


def numeric_for_trend(value) -> float | None:
    """Like OPC-AD's to_numeric_value, but booleans become 0/1 so binary points trend."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


async def write_samples(db: Database, samples: list[Sample]) -> None:
    if not samples:
        return
    rows = [
        (
            sample.node_id,
            sample.timestamp,
            to_json_text(sample.value),
            numeric_for_trend(sample.value),
            sample.quality,
            sample.source_timestamp,
        )
        for sample in samples
    ]
    async with db.transaction() as connection:
        async with connection.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO samples (node_id, timestamp, value_json, numeric_value, quality, "
                "source_timestamp) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (node_id, timestamp) DO NOTHING",
                rows,
            )


def choose_resolution(start: datetime, end: datetime) -> str:
    """raw up to 6 h, 5-minute buckets up to 10 days, hourly beyond (a year ≈ 8,760 rows)."""
    span = end - start
    if span <= timedelta(hours=6):
        return "raw"
    if span <= timedelta(days=10):
        return "5m"
    return "1h"


_INTERVALS = {"5m": "5 minutes", "1h": "1 hour"}


@dataclass
class SeriesPoint:
    at: datetime
    avg: float | None
    min: float | None
    max: float | None


async def trend_series(
    db: Database, keys: list[str], start: datetime, end: datetime, resolution: str | None = None
) -> tuple[str, dict[str, list[SeriesPoint]]]:
    resolution = resolution or choose_resolution(start, end)
    result: dict[str, list[SeriesPoint]] = {key: [] for key in keys}
    if not keys:
        return resolution, result
    if resolution == "raw":
        rows = await db.fetch(
            "SELECT node_id, timestamp AS at, numeric_value AS v FROM samples "
            "WHERE node_id = ANY(%s) AND timestamp >= %s AND timestamp < %s "
            "AND numeric_value IS NOT NULL ORDER BY timestamp LIMIT %s",
            (keys, start, end, RAW_LIMIT),
        )
        for row in rows:
            result[row["node_id"]].append(SeriesPoint(row["at"], row["v"], row["v"], row["v"]))
        return resolution, result
    if db.timescale:
        rows = await db.fetch(
            f"SELECT node_id, bucket AS at, avg_value, min_value, max_value FROM samples_{resolution} "
            "WHERE node_id = ANY(%s) AND bucket >= %s AND bucket < %s ORDER BY bucket",
            (keys, start, end),
        )
    else:
        rows = await db.fetch(
            "SELECT node_id, date_bin(%s::interval, timestamp, TIMESTAMPTZ '2000-01-01') AS at, "
            "avg(numeric_value) AS avg_value, min(numeric_value) AS min_value, "
            "max(numeric_value) AS max_value FROM samples "
            "WHERE node_id = ANY(%s) AND timestamp >= %s AND timestamp < %s "
            "GROUP BY 1, 2 ORDER BY 2",
            (_INTERVALS[resolution], keys, start, end),
        )
    for row in rows:
        result[row["node_id"]].append(
            SeriesPoint(row["at"], row["avg_value"], row["min_value"], row["max_value"])
        )
    return resolution, result


@dataclass
class PointStats:
    key: str
    count: int = 0
    good_count: int = 0
    min: float | None = None
    max: float | None = None
    avg: float | None = None
    last: float | None = None
    last_at: datetime | None = None
    on_hours: float | None = None   # binary points
    starts: int | None = None       # binary points: off -> on transitions


async def point_stats(
    db: Database, keys: list[str], start: datetime, end: datetime, binary_keys: set[str] | None = None
) -> dict[str, PointStats]:
    """Min/max/avg/last and sample counts per point; runtime and starts for binary points."""
    binary_keys = binary_keys or set()
    stats = {key: PointStats(key) for key in keys}
    if not keys:
        return stats
    rows = await db.fetch(
        "SELECT node_id, count(*) AS n, "
        "count(*) FILTER (WHERE quality = 'Good' AND numeric_value IS NOT NULL) AS good, "
        "min(numeric_value) AS mn, max(numeric_value) AS mx, avg(numeric_value) AS av "
        "FROM samples WHERE node_id = ANY(%s) AND timestamp >= %s AND timestamp < %s "
        "GROUP BY node_id",
        (keys, start, end),
    )
    for row in rows:
        item = stats[row["node_id"]]
        item.count, item.good_count = row["n"], row["good"]
        item.min, item.max, item.avg = row["mn"], row["mx"], row["av"]
    for row in await db.fetch(
        "SELECT DISTINCT ON (node_id) node_id, numeric_value, timestamp FROM samples "
        "WHERE node_id = ANY(%s) AND timestamp < %s AND numeric_value IS NOT NULL "
        "ORDER BY node_id, timestamp DESC",
        (keys, end),
    ):
        stats[row["node_id"]].last = row["numeric_value"]
        stats[row["node_id"]].last_at = row["timestamp"]
    for key in binary_keys & set(keys):
        on_hours, starts = await _binary_runtime(db, key, start, end)
        stats[key].on_hours, stats[key].starts = on_hours, starts
    return stats


async def _binary_runtime(db: Database, key: str, start: datetime, end: datetime) -> tuple[float, int]:
    """Hours on (> 0) and off->on starts, holding each value until the next sample.
    The state at ``start`` is the last value before it."""
    rows = await db.fetch(
        "(SELECT timestamp, numeric_value FROM samples WHERE node_id = %s AND timestamp < %s "
        " AND numeric_value IS NOT NULL ORDER BY timestamp DESC LIMIT 1) "
        "UNION ALL "
        "(SELECT timestamp, numeric_value FROM samples WHERE node_id = %s AND timestamp >= %s "
        " AND timestamp < %s AND numeric_value IS NOT NULL ORDER BY timestamp)",
        (key, start, key, start, end),
    )
    rows.sort(key=lambda row: row["timestamp"])
    on_seconds = 0.0
    starts = 0
    previous_on: bool | None = None
    for index, row in enumerate(rows):
        state_on = row["numeric_value"] > 0
        begin = max(row["timestamp"], start)
        finish = rows[index + 1]["timestamp"] if index + 1 < len(rows) else end
        if state_on:
            on_seconds += max((min(finish, end) - begin).total_seconds(), 0.0)
        if state_on and previous_on is False and row["timestamp"] >= start:
            starts += 1
        previous_on = state_on
    return on_seconds / 3600.0, starts


async def counter_samples(
    db: Database, key: str, start: datetime, end: datetime, margin: timedelta = timedelta(days=3)
) -> list[tuple[datetime, float]]:
    """Good numeric samples of a counter from ``start - margin`` to ``end + margin``, plus the
    nearest sample on each side outside that window (for interpolation across long gaps)."""
    rows = await db.fetch(
        "(SELECT timestamp, numeric_value FROM samples WHERE node_id = %(k)s AND quality = 'Good' "
        " AND numeric_value IS NOT NULL AND timestamp < %(a)s ORDER BY timestamp DESC LIMIT 1) "
        "UNION ALL "
        "(SELECT timestamp, numeric_value FROM samples WHERE node_id = %(k)s AND quality = 'Good' "
        " AND numeric_value IS NOT NULL AND timestamp >= %(a)s AND timestamp <= %(b)s) "
        "UNION ALL "
        "(SELECT timestamp, numeric_value FROM samples WHERE node_id = %(k)s AND quality = 'Good' "
        " AND numeric_value IS NOT NULL AND timestamp > %(b)s ORDER BY timestamp LIMIT 1)",
        {"k": key, "a": start - margin, "b": end + margin},
    )
    return sorted((row["timestamp"], row["numeric_value"]) for row in rows)


async def latest_values(db: Database, keys: list[str]) -> dict[str, dict]:
    if not keys:
        return {}
    rows = await db.fetch(
        "SELECT DISTINCT ON (node_id) node_id, value_json, numeric_value, quality, timestamp "
        "FROM samples WHERE node_id = ANY(%s) AND timestamp > now() - INTERVAL '30 days' "
        "ORDER BY node_id, timestamp DESC",
        (keys,),
    )
    return {row["node_id"]: row for row in rows}


async def apply_retention(db: Database, days: int) -> None:
    """Keep ``days`` of raw samples (0 = keep forever)."""
    if db.timescale:
        await db.execute("SELECT remove_retention_policy('samples', if_exists => TRUE)")
        if days > 0:
            await db.execute(
                "SELECT add_retention_policy('samples', %s::interval)", (f"{int(days)} days",)
            )
    elif days > 0:
        await db.execute(
            "DELETE FROM samples WHERE timestamp < now() - %s::interval", (f"{int(days)} days",)
        )
