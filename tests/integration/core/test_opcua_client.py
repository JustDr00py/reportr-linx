import asyncio

import pytest
from asyncua import Server

from reportr.core.opcua.client import OpcUaClient


@pytest.fixture
async def opc_server(unused_opcua_port):
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/test/")
    namespace = await server.register_namespace("urn:opc-ad:test")
    variable = await server.nodes.objects.add_variable(namespace, "Temperature", 20.0)
    await variable.set_writable()
    await server.start()
    yield server, variable
    await server.stop()


async def test_browse_and_subscribe_to_server_variable(opc_server, unused_opcua_port):
    server, variable = opc_server
    client = OpcUaClient(
        f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/test/", allow_insecure=True
    )
    received = asyncio.Queue()

    await client.connect()
    nodes = await client.browse_variables()
    temperature = next(node for node in nodes if node.display_name == "Temperature")
    await client.subscribe([temperature.node_id], 100, received.put)
    initial = await asyncio.wait_for(received.get(), timeout=3)
    assert initial.value == 20.0
    await variable.write_value(42.5)
    sample = await asyncio.wait_for(received.get(), timeout=3)

    assert any(node.display_name == "Temperature" for node in nodes)
    assert sample.node_id == variable.nodeid.to_string()
    assert sample.value == 42.5
    assert sample.quality == "Good"
    await client.disconnect()


async def test_create_session_sends_the_servers_own_application_uri(unused_opcua_port, monkeypatch):
    # Strict servers (LINX) answer BadServerUriInvalid unless CreateSession names their own
    # ApplicationUri; asyncua alone would send a guess built from the host name.
    from asyncua.client.ua_client import UaClient

    sent = []
    original = UaClient.create_session

    async def record(self, params):
        sent.append(params.ServerUri)
        return await original(self, params)

    monkeypatch.setattr(UaClient, "create_session", record)
    server = Server()
    await server.init()
    endpoint = f"opc.tcp://127.0.0.1:{unused_opcua_port}/strict/"
    server.set_endpoint(endpoint)
    await server.set_application_uri("urn:linx:strict-server")
    await server.start()
    try:
        client = OpcUaClient(endpoint, allow_insecure=True)
        await client.connect()
        await client.disconnect()
    finally:
        await server.stop()

    assert sent == ["urn:linx:strict-server"]
