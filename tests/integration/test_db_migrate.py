from datetime import datetime, timedelta, timezone

import psycopg

from reportr.db.migrate import migrate, split_statements, uses_timescale


def test_split_statements_ignores_comments_and_trailing_semicolons():
    sql = "-- header\nSELECT 1;\n-- note\nSELECT 2\n  ;\n"
    assert split_statements(sql) == ["SELECT 1", "SELECT 2"]


def _insert_hour(connection, node_id: str, start: datetime) -> None:
    for minute in range(60):
        connection.execute(
            "INSERT INTO samples (node_id, timestamp, value_json, numeric_value, quality) "
            "VALUES (%s, %s, %s, %s, 'Good')",
            (node_id, start + timedelta(minutes=minute), str(minute), float(minute)),
        )


def test_timescale_migration_creates_hypertable_and_aggregates(timescale_url):
    result = migrate(timescale_url)

    assert result.timescale
    assert "0001_core.sql" in result.applied and "0002_timeseries.timescale.sql" in result.applied
    with psycopg.connect(timescale_url, autocommit=True) as connection:
        assert uses_timescale(connection)
        hypertables = connection.execute(
            "SELECT hypertable_name FROM timescaledb_information.hypertables"
        ).fetchall()
        assert ("samples",) in hypertables
        views = {row[0] for row in connection.execute(
            "SELECT view_name FROM timescaledb_information.continuous_aggregates")}
        assert views == {"samples_5m", "samples_1h"}
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        _insert_hour(connection, "dev|ns=2;s=x", start)
        # Real-time aggregation: rows show up before any refresh job ran.
        row = connection.execute(
            "SELECT min_value, max_value, sample_count, good_count FROM samples_1h "
            "WHERE node_id = 'dev|ns=2;s=x' AND bucket = %s", (start,)
        ).fetchone()
        assert row == (0.0, 59.0, 60, 60)


def test_migration_is_idempotent(timescale_url):
    migrate(timescale_url)
    assert migrate(timescale_url).applied == []


def test_plain_postgres_falls_back_without_timescale(plain_url):
    result = migrate(plain_url)

    assert not result.timescale
    assert "0002_timeseries.plain.sql" in result.applied
    with psycopg.connect(plain_url, autocommit=True) as connection:
        assert not uses_timescale(connection)
        connection.execute("SELECT count(*) FROM samples").fetchone()
