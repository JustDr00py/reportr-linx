import asyncio

from asyncua import Server
from cryptography.fernet import Fernet

from reportr.collector.manager import CollectorManager
from reportr.config import CollectorConfig
from reportr.db.pool import Database
from reportr.secrets_store import SecretBox


async def start_device(port: int):
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{port}/linx/")
    ns = await server.register_namespace("urn:test:linx")
    meter = await server.nodes.objects.add_object(ns, "WattNode-1")
    kwh = await meter.add_variable(ns, "nvoPowerSumNR", 1000.0)
    watts = await meter.add_variable(ns, "nvoPowerSum", 2500.0)
    fan = await server.nodes.objects.add_variable(ns, "SupplyFan", False)
    await server.start()
    return server, kwh, watts, fan


async def wait_for(predicate, timeout=15.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.2)


async def test_collector_records_points_and_reconnects(migrated_url, unused_opcua_port, tmp_path):
    server, kwh, watts, fan = await start_device(unused_opcua_port)
    db = Database(migrated_url)
    await db.open()
    device = await db.fetchone(
        "INSERT INTO devices (name, endpoint, security_mode, sampling_ms) "
        "VALUES ('LINX-1', %s, 'none', 100) RETURNING id",
        (f"opc.tcp://127.0.0.1:{unused_opcua_port}/linx/",),
    )
    for variable, kind in ((kwh, "energy_counter"), (watts, "power"), (fan, "binary")):
        node_id = variable.nodeid.to_string()
        await db.execute(
            "INSERT INTO points (device_id, node_id, key, display_name, kind) VALUES (%s, %s, %s, %s, %s)",
            (device["id"], node_id, f"LINX-1|{node_id}", node_id, kind),
        )
    manager = CollectorManager(
        db, SecretBox(Fernet.generate_key()), tmp_path,
        CollectorConfig(flush_seconds=0.2, reconnect_initial_delay=0.2, reconnect_max_delay=0.5),
    )
    try:
        await manager.start()
        assert (tmp_path / "pki" / "client_cert.der").exists()

        async def count():
            row = await db.fetchone("SELECT count(DISTINCT node_id) AS n FROM samples")
            return row["n"] == 3
        await wait_for(count)

        await fan.write_value(True)
        async def fan_on():
            row = await db.fetchone(
                "SELECT numeric_value FROM samples WHERE node_id = %s ORDER BY timestamp DESC LIMIT 1",
                (f"LINX-1|{fan.nodeid.to_string()}",))
            return row is not None and row["numeric_value"] == 1.0
        await wait_for(fan_on)
        assert manager.status()["devices"]["LINX-1"]["state"] == "connected"

        # Device restart: the session must reconnect and keep recording on its own.
        await server.stop()
        server, kwh, watts, fan = await start_device(unused_opcua_port)
        await kwh.write_value(1234.5)
        async def new_reading():
            row = await db.fetchone(
                "SELECT 1 AS ok FROM samples WHERE numeric_value = 1234.5")
            return row is not None
        await wait_for(new_reading, timeout=30)
    finally:
        await manager.stop()
        await server.stop()
        await db.close()
