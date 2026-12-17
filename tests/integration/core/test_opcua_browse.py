import pytest
from asyncua import Server, ua

from reportr.core.opcua.client import OpcUaClient


@pytest.fixture
async def device_server(unused_opcua_port):
    endpoint = f"opc.tcp://127.0.0.1:{unused_opcua_port}/opc-ad/device/"
    server = Server()
    await server.init()
    server.set_endpoint(endpoint)
    namespace = await server.register_namespace("urn:opc-ad:device")
    root = await server.nodes.objects.add_folder(namespace, "Device ROOT")
    port = await root.add_folder(namespace, "Port")
    await port.add_variable(namespace, "Temperature", 21.5)
    static = await port.add_variable(namespace, "Static", 0.016)
    await static.add_property(
        ua.NodeId("Static.EngineeringUnits", namespace),
        ua.QualifiedName("EngineeringUnits", 0),
        ua.EUInformation(DisplayName=ua.LocalizedText("inH2O"), Description=ua.LocalizedText("inches of water")),
    )
    await port.add_variable(namespace, "Running", True)
    await root.add_variable(namespace, "Label", "Boiler 1")
    deep = await port.add_folder(namespace, "Deep")
    await deep.add_variable(namespace, "Hidden", 1.0)
    await server.nodes.server.get_child(
        ["0:ServerCapabilities", "0:MinSupportedSampleRate"]
    )
    await server.write_attribute_value(
        ua.NodeId(ua.ObjectIds.Server_ServerCapabilities_MinSupportedSampleRate),
        ua.DataValue(ua.Variant(1000.0, ua.VariantType.Double)),
    )
    await server.start()
    client = OpcUaClient(endpoint, allow_insecure=True)
    await client.connect()
    yield client
    await client.disconnect()
    await server.stop()


async def test_browse_returns_device_variables_with_types_and_skips_server_diagnostics(
    device_server,
):
    points = await device_server.browse_variables()

    by_name = {point.display_name: point for point in points}
    assert set(by_name) == {"Temperature", "Static", "Running", "Label", "Hidden"}
    assert by_name["Temperature"].data_type == "Double"
    assert by_name["Running"].data_type == "Boolean"
    assert by_name["Label"].data_type == "String"
    assert all(not point.node_id.startswith("i=") for point in points)


async def test_browse_respects_depth_and_node_caps(device_server):
    shallow = await device_server.browse_variables(max_depth=2)
    capped = await device_server.browse_variables(max_nodes=2)

    assert {point.display_name for point in shallow} == {"Temperature", "Static", "Running", "Label"}
    assert len(capped) <= 2


async def test_minimum_sampling_interval_is_read_from_server(device_server):
    assert await device_server.min_sampling_interval_ms() == 1000.0


async def test_browse_records_each_variables_path(device_server):
    points = {point.display_name: point for point in await device_server.browse_variables()}

    assert points["Temperature"].path == "Device ROOT/Port/Temperature"
    assert points["Hidden"].path == "Device ROOT/Port/Deep/Hidden"
    assert points["Label"].path == "Device ROOT/Label"


async def test_browse_reads_engineering_units_where_the_server_publishes_them(device_server):
    by_name = {point.display_name: point for point in await device_server.browse_variables()}

    assert by_name["Static"].unit == "inH2O"
    assert by_name["Temperature"].unit == ""  # no EngineeringUnits property
    assert by_name["Label"].unit == ""


async def test_a_server_that_cannot_look_up_units_still_browses(device_server, monkeypatch):
    async def refuse(browse_paths):
        raise RuntimeError("BadServiceUnsupported")

    monkeypatch.setattr(device_server._client.uaclient, "translate_browsepaths_to_nodeids", refuse)

    points = await device_server.browse_variables()

    assert {point.display_name for point in points} >= {"Temperature", "Static"}
    assert all(point.unit == "" for point in points)
