import pytest
from asyncua import Server, ua

from reportr.core.opcua.certificates import (
    certificate_fingerprint,
    create_client_certificate,
    fetch_server_certificate,
)
from reportr.core.opcua.client import OpcUaClient, SecurityConfig


@pytest.fixture
async def secure_server(unused_opcua_port, tmp_path):
    endpoint = f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/secure/"
    server_pki = create_client_certificate(
        tmp_path / "server", application_uri="urn:freeopcua:python:server", hostname="127.0.0.1"
    )
    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    server.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    await server.load_certificate(str(server_pki.certificate))
    await server.load_private_key(str(server_pki.private_key))
    namespace = await server.register_namespace("urn:opc-ad:secure")
    await server.nodes.objects.add_variable(namespace, "Pressure", 0.02)
    await server.start()
    yield endpoint, server_pki
    await server.stop()


async def test_fetch_create_and_connect_securely(secure_server, tmp_path):
    endpoint, server_pki = secure_server
    server_cert = tmp_path / "client" / "server_cert.der"

    fingerprint = await fetch_server_certificate(endpoint, server_cert)
    client_pki = create_client_certificate(tmp_path / "client")
    client = OpcUaClient(
        endpoint,
        security=SecurityConfig(client_pki.certificate, client_pki.private_key, server_cert),
    )
    await client.connect()
    try:
        points = await client.browse_variables()
    finally:
        await client.disconnect()

    assert fingerprint == server_pki.fingerprint == certificate_fingerprint(server_cert)
    assert [point.display_name for point in points] == ["Pressure"]


async def test_fetch_rejects_endpoint_with_credentials(tmp_path):
    with pytest.raises(ValueError):
        await fetch_server_certificate("opc.tcp://user:pw@127.0.0.1:4840", tmp_path / "s.der")
