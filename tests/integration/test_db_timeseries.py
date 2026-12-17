from datetime import datetime, timedelta, timezone

import pytest

from reportr.core.models import Sample
from reportr.db.migrate import migrate
from reportr.db.pool import Database
from reportr.db.timeseries import (
    choose_resolution,
    counter_samples,
    point_stats,
    trend_series,
    write_samples,
)

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def sample(key, minutes, value, quality="Good"):
    at = T0 + timedelta(minutes=minutes)
    return Sample(key, value, at, at, quality)


@pytest.fixture(params=["timescale", "plain"])
async def db(request):
    url = request.getfixturevalue(f"{request.param}_url")
    migrate(url)
    database = Database(url)
    await database.open()
    assert database.timescale == (request.param == "timescale")
    yield database
    await database.close()


def test_resolution_grows_with_the_range():
    assert choose_resolution(T0, T0 + timedelta(hours=2)) == "raw"
    assert choose_resolution(T0, T0 + timedelta(days=7)) == "5m"
    assert choose_resolution(T0, T0 + timedelta(days=365)) == "1h"


async def test_trend_at_each_resolution(db):
    await write_samples(db, [sample("d|t", minute, float(minute % 60)) for minute in range(180)])
    await write_samples(db, [sample("d|t", 0, 99.0)])  # duplicate key is ignored

    _, raw = await trend_series(db, ["d|t"], T0, T0 + timedelta(hours=3), "raw")
    _, five = await trend_series(db, ["d|t"], T0, T0 + timedelta(hours=3), "5m")
    _, hourly = await trend_series(db, ["d|t"], T0, T0 + timedelta(hours=3), "1h")

    assert len(raw["d|t"]) == 180 and raw["d|t"][0].avg == 0.0
    assert len(five["d|t"]) == 36 and five["d|t"][0].max == 4.0
    assert [p.avg for p in hourly["d|t"]] == [29.5, 29.5, 29.5]


async def test_stats_runtime_and_starts_for_binary_points(db):
    # off at 0, on 10-40, off 40-50, on 50-60 (hold until end at 60)
    await write_samples(db, [sample("d|fan", 0, False), sample("d|fan", 10, True),
                             sample("d|fan", 40, False), sample("d|fan", 50, True)])
    await write_samples(db, [sample("d|temp", m, 20.0 + m) for m in range(0, 60, 10)]
                        + [sample("d|temp", 61, 0.0, quality="BadCommunicationError")])

    stats = await point_stats(db, ["d|fan", "d|temp"], T0, T0 + timedelta(hours=1), {"d|fan"})

    assert stats["d|fan"].on_hours == pytest.approx(40 / 60)
    assert stats["d|fan"].starts == 2
    assert (stats["d|temp"].min, stats["d|temp"].max, stats["d|temp"].count) == (20.0, 70.0, 6)


async def test_counter_samples_include_neighbours_outside_the_window(db):
    await write_samples(db, [sample("d|kwh", -60 * 24 * 10, 1.0), sample("d|kwh", 30, 2.0),
                             sample("d|kwh", 60 * 24 * 10, 3.0),
                             sample("d|kwh", 31, 999.0, quality="Bad")])

    rows = await counter_samples(db, "d|kwh", T0, T0 + timedelta(hours=1))

    assert [value for _, value in rows] == [1.0, 2.0, 3.0]
