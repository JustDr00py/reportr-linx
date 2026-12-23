"""One LINX device: connect, subscribe, poll counters, reconnect forever.

Ported from OPC-AD's QThread worker (opcua/worker.py) to plain asyncio. Unlike the desktop
worker, a service never gives up: after a failure it retries with exponential backoff
(initial, 2x, ... capped at max) until stopped. reportr only ever READS from devices.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from asyncua import ua

from reportr.core.models import Sample
from reportr.core.opcua.client import OpcUaClient, SecurityConfig, ServerCertificateMismatch

_logger = logging.getLogger(__name__)
LOGIN_CODES = {"BadUserAccessDenied", "BadIdentityTokenRejected", "BadIdentityTokenInvalid"}
COUNTER_POLL_SECONDS = 15 * 60

# Which session's connect attempt a log record belongs to (all sessions share one thread).
_current_capture: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "reportr_status_capture", default=None
)


class _StatusCodeCapture(logging.Handler):
    """Collects "Bad…" status names that asyncua logs during the current connect attempt."""

    def emit(self, record: logging.LogRecord) -> None:
        codes = _current_capture.get()
        if codes is not None:
            codes.update(re.findall(r"\b(Bad[A-Za-z]+)\b", record.getMessage()))


_capture_handler = _StatusCodeCapture(logging.DEBUG)
logging.getLogger("asyncua").addHandler(_capture_handler)


def describe_connect_failure(error: BaseException, logged_codes: set[str]) -> str:
    """A specific, actionable reason for a failed connection (from OPC-AD)."""
    if isinstance(error, ServerCertificateMismatch):
        return (
            "The saved server certificate doesn't match this device "
            f"(saved {error.saved_fingerprint}, device {error.server_fingerprint}). "
            "Fetch the server certificate again and check the fingerprint."
        )
    if isinstance(error, FileNotFoundError):
        name = Path(error.filename).name if error.filename else "a certificate file"
        return f"A certificate file is missing ({name}). Fetch the server certificate."
    codes = set(logged_codes)
    status_name = ""
    if isinstance(error, ua.UaStatusCodeError):
        status_name = ua.StatusCode(error.code).name
        codes.add(status_name)
    rejected = codes & {"BadSecurityPolicyRejected", "BadSecurityModeRejected"}
    if rejected:
        return (
            f"The device does not accept Basic256Sha256 SignAndEncrypt ({sorted(rejected)[0]}). "
            "Enable that security policy in the device's OPC UA settings."
        )
    if codes & LOGIN_CODES:
        return "Login rejected: check the username and password for this device."
    if "BadServerUriInvalid" in codes:
        return ("The device rejected the server URI reportr sent (BadServerUriInvalid). Check "
                "that the endpoint URL is the one the device lists for itself.")
    certificate_codes = sorted(
        code for code in codes if code.startswith("BadCertificate") or code == "BadSecurityChecksFailed"
    )
    if certificate_codes:
        code = certificate_codes[0]
        hints = {
            "TimeInvalid": "Check the device's date, time and time zone.",
            "UriInvalid": "The certificate's application URI does not match (urn:reportr:client).",
            "HostNameInvalid": "The certificate's host name does not match what the device expects.",
            "Revoked": "The certificate has been revoked on the device.",
            "Untrusted": "Trust reportr's client certificate on the device (fingerprint on the "
                         "Devices page) or upload client_cert.der to its trusted list.",
        }
        hint = next((text for key, text in hints.items() if key in code), None) or (
            "Check that the device trusts reportr's certificate (or upload client_cert.der), "
            "that its clock is right, and fetch the server certificate again."
        )
        return f"Secure connection refused ({code}). {hint}"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "No answer from the device in time: check the endpoint, network and firewall."
    if isinstance(error, OSError):
        return "Device unreachable: check the endpoint address and the network."
    cause = status_name or next(iter(sorted(codes)), "") or type(error).__name__
    return f"Could not connect ({cause}). Check the endpoint, credentials and security settings."


@dataclass(frozen=True)
class DeviceSettings:
    id: int
    name: str
    endpoint: str
    security_mode: str = "sign_encrypt"     # or "none"
    security_policy: str = "Basic256Sha256"
    username: str = ""
    password: str = ""
    server_certificate: Path | None = None
    sampling_ms: int = 1000


@dataclass(frozen=True)
class PkiPaths:
    certificate: Path
    private_key: Path


@dataclass
class SessionStatus:
    state: str = "stopped"          # stopped / connecting / connected / reconnecting / error
    message: str = ""
    attempt: int = 0
    connected_since: datetime | None = None
    last_sample_at: datetime | None = None
    samples_received: int = 0
    device_info: str = ""
    subscribed: int = 0
    rejected_points: list[str] = field(default_factory=list)


class DeviceSession:
    def __init__(
        self,
        device: DeviceSettings,
        node_ids: list[str],
        on_sample: Callable[[Sample], None],
        *,
        pki: PkiPaths | None = None,
        counter_node_ids: list[str] | None = None,
        reconnect_initial_delay: float = 1.0,
        reconnect_max_delay: float = 60.0,
        counter_poll_seconds: float = COUNTER_POLL_SECONDS,
    ) -> None:
        if reconnect_initial_delay <= 0 or reconnect_max_delay < reconnect_initial_delay:
            raise ValueError("invalid reconnect delays")
        self.device = device
        self.status = SessionStatus()
        self._node_ids = list(node_ids)
        self._counter_ids = list(counter_node_ids or [])
        self._on_sample = on_sample
        self._pki = pki
        self._initial = reconnect_initial_delay
        self._max = reconnect_max_delay
        self._poll_seconds = counter_poll_seconds
        self._task: asyncio.Task | None = None
        self._client: OpcUaClient | None = None
        self._lost = asyncio.Event()
        self._resubscribe = asyncio.Event()

    def key(self, node_id: str) -> str:
        return f"{self.device.name}|{node_id}"

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"device:{self.device.name}")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._disconnect()
        self.status.state = "stopped"

    def update_points(self, node_ids: list[str], counter_node_ids: list[str]) -> None:
        self._node_ids = list(node_ids)
        self._counter_ids = list(counter_node_ids)
        self._resubscribe.set()

    def build_client(self) -> OpcUaClient:
        device = self.device
        security = None
        if device.security_mode != "none":
            if self._pki is None or device.server_certificate is None:
                raise FileNotFoundError(None, "certificate missing", "server_cert.der")
            security = SecurityConfig(
                certificate=self._pki.certificate,
                private_key=self._pki.private_key,
                server_certificate=device.server_certificate,
                policy=device.security_policy,
            )
        return OpcUaClient(
            device.endpoint,
            username=device.username or None,
            password=device.password or None,
            security=security,
            allow_insecure=device.security_mode == "none",
            on_connection_lost=self._connection_lost,
        )

    async def _connection_lost(self, error: Exception) -> None:
        _logger.warning("%s: connection lost (%s)", self.device.name, type(error).__name__)
        self._lost.set()

    def _deliver(self, sample: Sample) -> None:
        keyed = Sample(self.key(sample.node_id), sample.value, sample.timestamp,
                       sample.source_timestamp, sample.quality)
        self.status.samples_received += 1
        self.status.last_sample_at = sample.timestamp
        self._on_sample(keyed)

    async def _run(self) -> None:
        delay = self._initial
        attempt = 0
        while True:
            attempt += 1
            self.status.attempt = attempt
            self.status.state = "connecting" if attempt == 1 else "reconnecting"
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - every failure is reported and retried
                self.status.state = "error"
                await self._disconnect()
                _logger.warning("%s: %s", self.device.name, self.status.message or error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._max)
                continue
            # Connected: serve until the connection drops, then reconnect promptly.
            delay = self._initial
            attempt = 0
            await self._serve()
            await self._disconnect()
            self.status.state = "reconnecting"
            self.status.connected_since = None

    async def _connect_once(self) -> None:
        codes: set[str] = set()
        token = _current_capture.set(codes)
        try:
            self._lost.clear()
            self._client = self.build_client()
            await self._client.connect()
        except Exception as error:
            self.status.message = describe_connect_failure(error, codes)
            raise
        finally:
            _current_capture.reset(token)
        self.status.device_info = await self._client.server_build_info() or ""
        await self._subscribe()
        self.status.state = "connected"
        self.status.message = ""
        self.status.connected_since = datetime.now(timezone.utc)
        _logger.info("%s: connected (%s)", self.device.name, self.status.device_info or "device")

    async def _subscribe(self) -> None:
        assert self._client is not None
        self._resubscribe.clear()
        if not self._node_ids:
            await self._client.unsubscribe()
            self.status.subscribed = 0
            return
        sampling = self.device.sampling_ms
        minimum = await self._client.min_sampling_interval_ms()
        if minimum:
            sampling = max(sampling, int(minimum))
        await self._client.subscribe(self._node_ids, sampling, self._deliver)
        self.status.subscribed = len(self._node_ids)
        await self._poll_counters()

    async def _poll_counters(self) -> None:
        if self._client is None or not self._counter_ids:
            return
        for sample in await self._client.read_samples(self._counter_ids):
            self._deliver(sample)

    async def _serve(self) -> None:
        loop = asyncio.get_running_loop()
        next_poll = loop.time() + self._poll_seconds
        while True:
            timeout = max(next_poll - loop.time(), 0.0)
            lost = asyncio.create_task(self._lost.wait())
            resubscribe = asyncio.create_task(self._resubscribe.wait())
            try:
                await asyncio.wait({lost, resubscribe}, timeout=timeout,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                lost.cancel()
                resubscribe.cancel()
            if self._lost.is_set():
                return
            try:
                if self._resubscribe.is_set():
                    await self._subscribe()
                if loop.time() >= next_poll:
                    next_poll = loop.time() + self._poll_seconds
                    await self._poll_counters()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - treat as a lost connection
                _logger.warning("%s: %s; reconnecting", self.device.name, type(error).__name__)
                return

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=10)
            except Exception:  # noqa: BLE001 - best effort on a dead channel
                pass
