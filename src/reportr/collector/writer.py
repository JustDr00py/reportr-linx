"""Bounded queue -> batched database writes -> anomaly detection.

Sessions call ``submit`` from the event loop; it never blocks. When the queue is full the
sample is dropped and counted (shown on the Health page) so memory stays bounded during a
database outage. Failed batches are retried with backoff and kept, up to the queue limit.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from reportr.core.models import Anomaly, Sample
from reportr.core.pipeline.rolling_mad import RollingMadDetector
from reportr.db.pool import Database
from reportr.db.timeseries import write_samples

_logger = logging.getLogger(__name__)
STALE_CHECK_SECONDS = 60.0


@dataclass
class WriterStats:
    queued: int = 0
    written: int = 0
    dropped: int = 0
    anomalies: int = 0
    write_errors: int = 0
    last_error: str = ""
    last_write_at: datetime | None = None


async def write_anomalies(db: Database, anomalies: list[Anomaly]) -> None:
    if not anomalies:
        return
    async with db.transaction() as connection:
        async with connection.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO anomalies (node_id, timestamp, value, score, threshold, baseline, kind) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(a.node_id, a.timestamp, a.value, a.score, a.threshold, a.baseline, a.kind)
                 for a in anomalies],
            )


class SampleWriter:
    def __init__(
        self,
        db: Database,
        detector: RollingMadDetector | None = None,
        *,
        queue_size: int = 50_000,
        batch_size: int = 500,
        flush_seconds: float = 2.0,
    ) -> None:
        self._db = db
        self.detector = detector
        self._queue: asyncio.Queue[Sample] = asyncio.Queue(maxsize=queue_size)
        self._batch_size = batch_size
        self._flush_seconds = flush_seconds
        self._task: asyncio.Task | None = None
        self.stats = WriterStats()
        # Point keys the detector sees (None = all). Counters and text points are left out:
        # an ever-rising kWh total would look like constant drift.
        self.detect_keys: set[str] | None = None

    def submit(self, sample: Sample) -> None:
        try:
            self._queue.put_nowait(sample)
        except asyncio.QueueFull:
            self.stats.dropped += 1
        self.stats.queued = self._queue.qsize()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="sample-writer")

    async def stop(self) -> None:
        """Write what is queued (one attempt per batch), then stop."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        while not self._queue.empty():
            batch = self._take(self._batch_size)
            try:
                await self._write(batch)
            except Exception:  # noqa: BLE001 - shutting down; count and stop
                self.stats.dropped += len(batch) + self._queue.qsize()
                break

    def _take(self, limit: int) -> list[Sample]:
        batch = []
        while len(batch) < limit and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_stale_check = loop.time() + STALE_CHECK_SECONDS
        retry_delay = 1.0
        pending: list[Sample] = []
        while True:
            if not pending:
                try:
                    pending = [await asyncio.wait_for(self._queue.get(), timeout=self._flush_seconds)]
                except TimeoutError:
                    pending = []
                # Let a burst accumulate briefly so batches are reasonably sized.
                if pending and self._queue.qsize() < self._batch_size:
                    await asyncio.sleep(min(self._flush_seconds, 0.5))
                pending += self._take(self._batch_size - len(pending))
            if pending:
                try:
                    await self._write(pending)
                    pending = []
                    retry_delay = 1.0
                except asyncio.CancelledError:
                    for sample in pending:  # hand back so stop() can still write them
                        self.submit(sample)
                    raise
                except Exception as error:  # noqa: BLE001 - database outage: keep and retry
                    self.stats.write_errors += 1
                    self.stats.last_error = f"{type(error).__name__}: {error}"[:300]
                    _logger.warning("Sample write failed (%s); retrying in %.0f s",
                                    type(error).__name__, retry_delay)
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 60.0)
            self.stats.queued = self._queue.qsize()
            if self.detector is not None and loop.time() >= next_stale_check:
                next_stale_check = loop.time() + STALE_CHECK_SECONDS
                stale = self.detector.check_stale(datetime.now(timezone.utc))
                await self._store_anomalies(stale)

    async def _write(self, batch: list[Sample]) -> None:
        await write_samples(self._db, batch)
        self.stats.written += len(batch)
        self.stats.last_write_at = datetime.now(timezone.utc)
        if self.detector is not None:
            keys = self.detect_keys
            anomalies = [
                anomaly for anomaly in (
                    self.detector.evaluate(sample) for sample in batch
                    if keys is None or sample.node_id in keys
                ) if anomaly is not None
            ]
            await self._store_anomalies(anomalies)

    async def _store_anomalies(self, anomalies: list[Anomaly]) -> None:
        if not anomalies:
            return
        try:
            await write_anomalies(self._db, anomalies)
            self.stats.anomalies += len(anomalies)
        except Exception as error:  # noqa: BLE001 - anomalies are secondary to samples
            _logger.warning("Anomaly write failed (%s)", type(error).__name__)
