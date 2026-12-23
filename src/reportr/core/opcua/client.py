# Vendored from OPC-AD (opcua/client.py); keep in sync by hand.

import asyncio
import hashlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from asyncua import Client, Node, ua
from asyncua.crypto import security_policies
from cryptography import x509

from reportr.core.models import DataPoint, Sample

SampleCallback = Callable[[Sample], None | Awaitable[None]]
_logger = logging.getLogger(__name__)

DEFAULT_APPLICATION_URI = "urn:reportr:client"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DATA_TYPE_READ_BATCH = 500


def fingerprint_of(der: bytes) -> str:
    """SHA-1 fingerprint as colon-separated hex, the form device UIs usually show."""
    digest = hashlib.sha1(der).hexdigest().upper()
    return ":".join(digest[index:index + 2] for index in range(0, len(digest), 2))


class ServerCertificateMismatch(Exception):
    """The saved server certificate is not the one this server presents."""

    def __init__(self, saved_fingerprint: str, server_fingerprint: str) -> None:
        super().__init__(
            f"saved server certificate {saved_fingerprint} does not match the server's "
            f"{server_fingerprint}"
        )
        self.saved_fingerprint = saved_fingerprint
        self.server_fingerprint = server_fingerprint


def validate_endpoint(endpoint: str) -> None:
    """Reject endpoints that are not OPC UA URLs or that embed secrets."""
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("opc.tcp", "opc.https"):
        raise ValueError("Endpoint must use opc.tcp:// or opc.https://")
    if parsed.username or parsed.password:
        raise ValueError("Endpoint must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Endpoint must not contain query parameters or fragments")


def certificate_application_uri(path: Path) -> str | None:
    """Return the first SAN URI in a DER or PEM certificate, or None."""
    try:
        data = Path(path).read_bytes()
        try:
            certificate = x509.load_der_x509_certificate(data)
        except ValueError:
            certificate = x509.load_pem_x509_certificate(data)
        names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.UniformResourceIdentifier)
    except (OSError, ValueError, x509.ExtensionNotFound):
        return None
    return names[0] if names else None


@dataclass(frozen=True, slots=True)
class SecurityConfig:
    certificate: Path
    private_key: Path
    server_certificate: Path
    policy: str = "Basic256Sha256"


class SubscriptionHandler:
    def __init__(self, callback: SampleCallback) -> None:
        self.callback = callback
        self._loop = asyncio.get_running_loop()

    def datachange_notification(self, node: Node, value, data) -> None:
        data_value = data.monitored_item.Value
        status = data_value.StatusCode_
        sample = Sample(
            node_id=node.nodeid.to_string(),
            value=value,
            timestamp=datetime.now(timezone.utc),
            source_timestamp=data_value.SourceTimestamp,
            quality=getattr(status, "name", str(status)),
        )
        result = self.callback(sample)
        if isinstance(result, Awaitable):
            self._loop.create_task(result)


class OpcUaClient:
    def __init__(
        self,
        endpoint: str,
        *,
        username: str | None = None,
        password: str | None = None,
        security: SecurityConfig | None = None,
        allow_insecure: bool = False,
        on_connection_lost: Callable[[Exception], Awaitable[None]] | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        validate_endpoint(endpoint)
        self.endpoint = endpoint
        self._timeout = timeout
        self._security = security
        self._allow_insecure = allow_insecure
        self._client = Client(endpoint, timeout=timeout)
        # Servers check that the ApplicationUri matches the client certificate's SAN URI;
        # asyncua's default is a placeholder that no real certificate carries.
        self._client.application_uri = (
            security is not None and certificate_application_uri(security.certificate)
        ) or DEFAULT_APPLICATION_URI
        if username:
            self._client.set_user(username)
            self._client.set_password(password or "")
        self._subscription = None
        self._monitored_handles: list[int] = []
        self._on_connection_lost = on_connection_lost
        self._connection_lost = False
        self._client.connection_lost_callback = self._handle_connection_lost

    async def _handle_connection_lost(self, error: Exception) -> None:
        # The server-side subscription is gone with the session; drop local references
        # so a later disconnect does not try to delete it over a dead channel.
        self._connection_lost = True
        self._subscription = None
        self._monitored_handles = []
        if self._on_connection_lost is not None:
            await self._on_connection_lost(error)

    def _check_server_certificate(self, endpoints: list) -> None:
        """Compare the saved server certificate with the one the server presents, so a wrong
        or overwritten file is named instead of failing obscurely."""
        saved = Path(self._security.server_certificate).read_bytes()
        offered = {item.ServerCertificate for item in endpoints if item.ServerCertificate}
        if offered and saved not in offered:
            raise ServerCertificateMismatch(fingerprint_of(saved), fingerprint_of(next(iter(offered))))

    def _send_server_uri(self, endpoints: list) -> None:
        """asyncua puts a guess (urn:<host>) in CreateSession's ServerUri; strict servers
        reject anything but their own ApplicationUri with BadServerUriInvalid. Send the URI
        the server itself reports in GetEndpoints."""
        server_uri = next(
            (item.Server.ApplicationUri for item in endpoints
             if item.Server is not None and item.Server.ApplicationUri),
            None,
        )
        if not server_uri:
            return
        uaclient = self._client.uaclient
        original = uaclient.create_session

        async def create_session(params):
            params.ServerUri = server_uri
            return await original(params)

        uaclient.create_session = create_session

    async def _server_endpoints(self) -> list:
        """GetEndpoints needs no session or security, so it is safe to ask before connecting."""
        try:
            return await Client(self.endpoint, timeout=self._timeout).connect_and_get_server_endpoints()
        except Exception:
            if self._security is not None:
                raise
            return []  # insecure connections still try with asyncua's defaults

    async def connect(self) -> None:
        if self._security is None and not self._allow_insecure:
            raise ValueError(
                "Configure certificate security or explicitly enable insecure connections"
            )
        endpoints = await self._server_endpoints()
        self._send_server_uri(endpoints)
        if self._security is not None:
            self._check_server_certificate(endpoints)
            policy = getattr(
                security_policies, f"SecurityPolicy{self._security.policy}", None
            )
            if policy is None:
                raise ValueError(f"Unsupported security policy: {self._security.policy}")
            await self._client.set_security(
                policy,
                certificate=self._security.certificate,
                private_key=self._security.private_key,
                server_certificate=self._security.server_certificate,
            )
        await self._client.connect()

    async def browse_variables(
        self, max_nodes: int = 5000, max_depth: int = 10
    ) -> list[DataPoint]:
        """Breadth-first browse of Objects with bounded load on the server.

        One Browse request per object plus batched DataType reads, instead of several
        reads per node. Standard namespace-0 nodes (Server diagnostics, capabilities,
        aliases) are skipped because they are never device data.
        Objects is depth 0; an object deeper than ``max_depth`` is not expanded.
        """
        seen: set[ua.NodeId] = set()
        variables: list[ua.ReferenceDescription] = []
        paths: dict[ua.NodeId, str] = {}
        queue: deque[tuple[Node, int, str]] = deque([(self._client.nodes.objects, 0, "")])
        while queue and len(seen) < max_nodes:
            node, depth, parent_path = queue.popleft()
            for reference in await node.get_children_descriptions():
                node_id = reference.NodeId
                if node_id.NamespaceIndex == 0 or node_id in seen:
                    continue
                if len(seen) >= max_nodes:
                    break
                seen.add(node_id)
                name = reference.BrowseName.Name
                paths[node_id] = f"{parent_path}/{name}" if parent_path else name
                if reference.NodeClass == ua.NodeClass.Variable:
                    variables.append(reference)
                elif reference.NodeClass == ua.NodeClass.Object and depth + 1 <= max_depth:
                    queue.append((self._client.get_node(node_id), depth + 1, paths[node_id]))

        data_types = await self._read_data_type_names([ref.NodeId for ref in variables])
        units = await self._read_engineering_units([ref.NodeId for ref in variables])
        points = [
            DataPoint(
                ref.NodeId.to_string(),
                ref.BrowseName.Name,
                ref.DisplayName.Text or ref.BrowseName.Name,
                data_type,
                paths[ref.NodeId],
                unit,
            )
            for ref, data_type, unit in zip(variables, data_types, units)
        ]
        return sorted(points, key=lambda point: point.display_name.casefold())

    async def _read_data_type_names(self, node_ids: list[ua.NodeId]) -> list[str]:
        names: list[str] = []
        for start in range(0, len(node_ids), DATA_TYPE_READ_BATCH):
            nodes = [self._client.get_node(node_id) for node_id in node_ids[start:start + DATA_TYPE_READ_BATCH]]
            for result in await self._client.read_attributes(nodes, ua.AttributeIds.DataType):
                data_type = result.Value.Value if result.Value is not None else None
                if isinstance(data_type, ua.NodeId) and data_type.NamespaceIndex == 0:
                    names.append(ua.ObjectIdNames.get(data_type.Identifier, "Unknown"))
                else:
                    names.append("Unknown")
        return names

    async def _read_engineering_units(self, node_ids: list[ua.NodeId]) -> list[str]:
        """Each variable's unit from its standard EngineeringUnits property (EUInformation),
        "" where there is none. Two batched read-only requests per batch; any failure
        (e.g. a server without TranslateBrowsePaths) just leaves the units empty."""
        units = [""] * len(node_ids)
        element = ua.RelativePathElement(
            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasProperty),
            IsInverse=False,
            IncludeSubtypes=True,
            TargetName=ua.QualifiedName("EngineeringUnits", 0),
        )
        for start in range(0, len(node_ids), DATA_TYPE_READ_BATCH):
            batch = node_ids[start:start + DATA_TYPE_READ_BATCH]
            try:
                results = await self._client.uaclient.translate_browsepaths_to_nodeids([
                    ua.BrowsePath(StartingNode=node_id, RelativePath_=ua.RelativePath(Elements=[element]))
                    for node_id in batch
                ])
                found = [
                    (start + index, result.Targets[0].TargetId)
                    for index, result in enumerate(results)
                    if result.StatusCode.is_good() and result.Targets
                ]
                if not found:
                    continue
                values = await self._client.read_attributes(
                    [self._client.get_node(ua.NodeId(target.Identifier, target.NamespaceIndex))
                     for _, target in found],
                    ua.AttributeIds.Value,
                )
            except Exception:  # noqa: BLE001 - units are optional; never break browsing
                _logger.info("Engineering units not available from this server")
                return units
            for (index, _), result in zip(found, values):
                info = result.Value.Value if result.Value is not None else None
                if isinstance(info, ua.EUInformation):
                    units[index] = (info.DisplayName.Text or info.Description.Text or "").strip()
        return units

    async def min_sampling_interval_ms(self) -> float | None:
        """The server's advertised fastest sampling interval, if it publishes one."""
        try:
            value = await self._client.get_node(
                ua.NodeId(ua.ObjectIds.Server_ServerCapabilities_MinSupportedSampleRate)
            ).read_value()
        except Exception:
            return None
        return float(value) if isinstance(value, (int, float)) and value > 0 else None

    async def server_build_info(self) -> str | None:
        """Manufacturer, product, software version and build the server publishes
        (standard Server.ServerStatus.BuildInfo; a read-only read)."""
        try:
            info = await self._client.get_node(
                ua.NodeId(ua.ObjectIds.Server_ServerStatus_BuildInfo)
            ).read_value()
        except Exception:
            return None
        name = " ".join(part for part in (info.ManufacturerName, info.ProductName) if part)
        details = [name] if name else []
        if info.SoftwareVersion:
            details.append(f"software {info.SoftwareVersion}")
        if info.BuildNumber:
            details.append(f"build {info.BuildNumber}")
        return ", ".join(details) or None

    async def read_samples(self, node_ids: list[str]) -> list[Sample]:
        """reportr addition: one read-only Read of the current values (used to poll
        energy counters, which subscriptions report only when they change)."""
        if not node_ids:
            return []
        nodes = [self._client.get_node(node_id) for node_id in node_ids]
        results = await self._client.read_attributes(nodes, ua.AttributeIds.Value)
        now = datetime.now(timezone.utc)
        samples = []
        for node_id, result in zip(node_ids, results):
            status = result.StatusCode_ if hasattr(result, "StatusCode_") else result.StatusCode
            samples.append(Sample(
                node_id=node_id,
                value=result.Value.Value if result.Value is not None else None,
                timestamp=now,
                source_timestamp=result.SourceTimestamp,
                quality=getattr(status, "name", str(status)),
            ))
        return samples

    async def subscribe(
        self,
        node_ids: list[str],
        sampling_interval_ms: int,
        callback: SampleCallback,
    ) -> None:
        if self._subscription is not None:
            await self.unsubscribe()
        handler = SubscriptionHandler(callback)
        self._subscription = await self._client.create_subscription(
            sampling_interval_ms, handler
        )
        nodes = [self._client.get_node(node_id) for node_id in node_ids]
        self._monitored_handles = await self._subscription.subscribe_data_change(
            nodes, queuesize=10, sampling_interval=sampling_interval_ms
        )

    async def unsubscribe(self) -> None:
        if self._subscription is not None:
            await self._subscription.delete()
            self._subscription = None
            self._monitored_handles = []

    async def disconnect(self) -> None:
        if self._connection_lost:
            # The channel is already dead: stop asyncua's background tasks and close
            # the socket without failing on requests that cannot be delivered.
            try:
                await self._client.close_session()
            except Exception:
                pass
            finally:
                self._client.disconnect_socket()
            return
        try:
            await self.unsubscribe()
        finally:
            await self._client.disconnect()
