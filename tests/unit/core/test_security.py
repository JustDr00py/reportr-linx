from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from reportr.core.opcua.client import OpcUaClient, SecurityConfig


def test_opcua_rejects_embedded_credentials_and_query_parameters():
    with pytest.raises(ValueError, match="must not contain credentials"):
        OpcUaClient("opc.tcp://user:secret@localhost:4840", allow_insecure=True)
    with pytest.raises(ValueError, match="must not contain query"):
        OpcUaClient("opc.tcp://localhost:4840?token=secret", allow_insecure=True)


async def test_opcua_requires_explicit_insecure_opt_in():
    client = OpcUaClient("opc.tcp://localhost:4840")

    with pytest.raises(ValueError, match="explicitly enable insecure"):
        await client.connect()


async def test_opcua_configures_certificate_security_before_connecting(tmp_path):
    certificate = tmp_path / "client.der"
    private_key = tmp_path / "client.pem"
    server_certificate = tmp_path / "server.der"
    for path in [certificate, private_key, server_certificate]:
        path.touch()
    security = SecurityConfig(
        certificate=certificate,
        private_key=private_key,
        server_certificate=server_certificate,
    )
    client = OpcUaClient("opc.tcp://localhost:4840", security=security)
    client._client.set_security = AsyncMock()
    client._client.connect = AsyncMock()
    # The live server-certificate pre-check needs a real server; it is covered by
    # tests/integration/test_server_certificate_check.py.
    client._server_endpoints = AsyncMock(return_value=[])
    client._check_server_certificate = Mock()

    await client.connect()

    client._check_server_certificate.assert_called_once_with([])
    client._client.set_security.assert_awaited_once()
    client._client.connect.assert_awaited_once()
