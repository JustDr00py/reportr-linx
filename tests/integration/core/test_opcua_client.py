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
