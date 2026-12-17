import pytest
from asyncua import Server

from reportr.core.opcua.client import OpcUaClient


@pytest.fixture
async def server(unused_opcua_port):
    endpoint = f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/build/"
    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    await server.set_build_info(
        product_uri="urn:test:linx", manufacturer_name="LOYTEC", product_name="LINX-151",
        software_version="8.4.2", build_number="1234", build_date=__import__("datetime").datetime(2026, 1, 1),
    )
    await server.start()
    yield endpoint
    await server.stop()


async def test_build_info_names_manufacturer_product_version_and_build(server):
    client = OpcUaClient(server, allow_insecure=True)
    await client.connect()
    try:
        info = await client.server_build_info()
    finally:
        await client.disconnect()

    assert info == "LOYTEC LINX-151, software 8.4.2, build 1234"
