import pytest
from asyncua import Server, ua

from reportr.core.opcua.certificates import create_client_certificate, fetch_server_certificate
from reportr.core.opcua.client import OpcUaClient, SecurityConfig, ServerCertificateMismatch


@pytest.fixture
async def secure_server(unused_opcua_port, tmp_path):
    endpoint = f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/check/"
    identity = create_client_certificate(
        tmp_path / "server", application_uri="urn:freeopcua:python:server", hostname="127.0.0.1"
    )
    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    server.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    await server.load_certificate(str(identity.certificate))
    await server.load_private_key(str(identity.private_key))
    await server.start()
    yield endpoint, identity
    await server.stop()


async def test_saved_certificate_of_another_server_is_detected_before_connecting(secure_server, tmp_path):
    endpoint, identity = secure_server
    client_pki = create_client_certificate(tmp_path / "client")
    other_server = create_client_certificate(tmp_path / "other", hostname="other")  # e.g. overwritten file
    client = OpcUaClient(
        endpoint, security=SecurityConfig(client_pki.certificate, client_pki.private_key, other_server.certificate)
    )

    with pytest.raises(ServerCertificateMismatch) as raised:
        await client.connect()

    assert raised.value.saved_fingerprint == other_server.fingerprint
    assert raised.value.server_fingerprint == identity.fingerprint


async def test_matching_saved_certificate_connects(secure_server, tmp_path):
    endpoint, _ = secure_server
    client_pki = create_client_certificate(tmp_path / "client")
    server_file = tmp_path / "client" / "servers" / "check.der"
    await fetch_server_certificate(endpoint, server_file)
    client = OpcUaClient(endpoint, security=SecurityConfig(client_pki.certificate, client_pki.private_key, server_file))

    await client.connect()
    await client.disconnect()
