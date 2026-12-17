"""Runs one DeviceSession per enabled device and keeps them in step with the database."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict
from pathlib import Path

from reportr.config import CollectorConfig
from reportr.core.models import DataPoint
from reportr.core.opcua.certificates import (
    CERTIFICATE_FILE,
    PRIVATE_KEY_FILE,
    certificate_fingerprint,
    create_client_certificate,
    fetch_server_certificate,
)
from reportr.core.opcua.client import OpcUaClient
from reportr.core.pipeline.rolling_mad import RollingMadDetector
from reportr.collector.session import (
    DeviceSession,
    DeviceSettings,
    PkiPaths,
    _current_capture,
    describe_connect_failure,
)
from reportr.collector.writer import SampleWriter
from reportr.db.pool import Database
from reportr.secrets_store import SecretBox

_logger = logging.getLogger(__name__)
DETECTED_KINDS = {"analog", "binary", "multistate", "power"}


def safe_file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "device"


def ensure_client_certificate(pki_dir: Path) -> PkiPaths:
    """One client certificate per installation, created on first start and never replaced."""
    certificate, key = pki_dir / CERTIFICATE_FILE, pki_dir / PRIVATE_KEY_FILE
    if not (certificate.exists() and key.exists()):
        create_client_certificate(pki_dir)
        _logger.info("Created client certificate %s", certificate_fingerprint(certificate))
    return PkiPaths(certificate, key)


async def load_device_settings(db: Database, secrets: SecretBox, pki_dir: Path,
                               device_id: int | None = None) -> list[DeviceSettings]:
    rows = await db.fetch(
        "SELECT * FROM devices WHERE (%s::bigint IS NULL AND enabled) OR id = %s ORDER BY id",
        (device_id, device_id),
    )
    return [
        DeviceSettings(
            id=row["id"],
            name=row["name"],
            endpoint=row["endpoint"],
            security_mode=row["security_mode"],
            security_policy=row["security_policy"],
            username=row["username"],
            password=secrets.decrypt(row["password_enc"]),
            server_certificate=(pki_dir / "servers" / row["server_cert"]) if row["server_cert"] else None,
            sampling_ms=row["sampling_ms"],
        )
        for row in rows
    ]


class CollectorManager:
    def __init__(self, db: Database, secrets: SecretBox, data_dir: Path,
                 config: CollectorConfig | None = None) -> None:
        self._db = db
        self._secrets = secrets
        self._config = config or CollectorConfig()
        self.pki_dir = data_dir / "pki"
        self.pki: PkiPaths | None = None
        # OPC-AD's interim recommendation from real LINX data: window 100, warm-up 20, threshold 8.
        self.detector = RollingMadDetector(window_size=100, min_samples=20, threshold=8.0,
                                           cooldown_minutes=15.0)
        self.writer = SampleWriter(db, self.detector, queue_size=self._config.queue_size,
                                   batch_size=self._config.batch_size,
                                   flush_seconds=self._config.flush_seconds)
        self.sessions: dict[int, DeviceSession] = {}
        self._signatures: dict[int, DeviceSettings] = {}

    @property
    def client_fingerprint(self) -> str:
        return certificate_fingerprint(self.pki.certificate) if self.pki else ""

    async def start(self) -> None:
        self.pki = ensure_client_certificate(self.pki_dir)
        self.writer.start()
        await self.reload()

    async def stop(self) -> None:
        for session in list(self.sessions.values()):
            await session.stop()
        self.sessions.clear()
        await self.writer.stop()

    async def reload(self) -> None:
        """Start, restart or stop sessions to match the devices and points tables."""
        try:
            devices = await load_device_settings(self._db, self._secrets, self.pki_dir)
        except ValueError as error:
            _logger.error("%s", error)
            return
        points = await self._db.fetch(
            "SELECT p.device_id, p.node_id, p.key, p.kind, p.path, d.name AS device "
            "FROM points p JOIN devices d ON d.id = p.device_id WHERE p.enabled"
        )
        by_device: dict[int, list[dict]] = {}
        for point in points:
            by_device.setdefault(point["device_id"], []).append(point)
        self.detector.set_point_paths({p["key"]: f"{p['device']}/{p['path']}" for p in points})
        self.writer.detect_keys = {p["key"] for p in points if p["kind"] in DETECTED_KINDS}

        wanted = {device.id: device for device in devices}
        for device_id in list(self.sessions):
            if device_id not in wanted or self._signatures.get(device_id) != wanted[device_id]:
                await self.sessions.pop(device_id).stop()
                self._signatures.pop(device_id, None)
        for device_id, device in wanted.items():
            rows = by_device.get(device_id, [])
            node_ids = [row["node_id"] for row in rows]
            counters = [row["node_id"] for row in rows if row["kind"] == "energy_counter"]
            session = self.sessions.get(device_id)
            if session is None:
                session = DeviceSession(
                    device, node_ids, self.writer.submit, pki=self.pki,
                    counter_node_ids=counters,
                    reconnect_initial_delay=self._config.reconnect_initial_delay,
                    reconnect_max_delay=self._config.reconnect_max_delay,
                )
                self.sessions[device_id] = session
                self._signatures[device_id] = device
                session.start()
            else:
                session.update_points(node_ids, counters)

    def status(self) -> dict:
        return {
            "writer": asdict(self.writer.stats),
            "devices": {
                session.device.name: asdict(session.status) for session in self.sessions.values()
            },
        }

    async def browse(self, device_id: int) -> list[DataPoint]:
        """Browse a device's variables with a short-lived, read-only connection."""
        devices = await load_device_settings(self._db, self._secrets, self.pki_dir, device_id)
        if not devices:
            raise ValueError("Unknown device")
        session = DeviceSession(devices[0], [], lambda sample: None, pki=self.pki)
        codes: set[str] = set()
        token = _current_capture.set(codes)
        client: OpcUaClient | None = None
        try:
            client = session.build_client()
            await client.connect()
        except Exception as error:
            raise ConnectionError(describe_connect_failure(error, codes)) from error
        finally:
            _current_capture.reset(token)
        try:
            return await client.browse_variables(
                max_nodes=self._config.browse_max_nodes, max_depth=self._config.browse_max_depth
            )
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def fetch_server_certificate(self, device_id: int) -> str:
        row = await self._db.fetchone("SELECT name, endpoint FROM devices WHERE id = %s", (device_id,))
        if row is None:
            raise ValueError("Unknown device")
        file_name = f"{safe_file_name(row['name'])}.der"
        fingerprint = await fetch_server_certificate(row["endpoint"], self.pki_dir / "servers" / file_name)
        await self._db.execute("UPDATE devices SET server_cert = %s WHERE id = %s", (file_name, device_id))
        return fingerprint
