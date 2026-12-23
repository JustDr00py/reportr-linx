import asyncio
import re
from pathlib import Path

import httpx
import pytest
from asyncua import Server

from reportr.__main__ import ADMIN_PASSWORD_FILE, build_app
from reportr.config import load_config


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
async def device_server(unused_opcua_port):
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{unused_opcua_port}/linx/")
    ns = await server.register_namespace("urn:test:linx")
    meter = await server.nodes.objects.add_object(ns, "WattNode-1")
    await meter.add_variable(ns, "nvoPowerSumNR", 1000.0)
    await meter.add_variable(ns, "nvoPowerSum", 2500.0)
    await server.nodes.objects.add_variable(ns, "SupplyFan", False)
    await server.nodes.objects.add_variable(ns, "Status", "Running")
    await server.start()
    yield f"opc.tcp://127.0.0.1:{unused_opcua_port}/linx/"
    await server.stop()


async def test_full_web_flow(migrated_url, tmp_path, device_server):
    config = load_config(environ={
        "REPORTR_DATABASE_URL": migrated_url, "REPORTR_PATHS_DATA_DIR": str(tmp_path),
        "REPORTR_SITE_TIMEZONE": "America/Los_Angeles", "REPORTR_COLLECTOR_FLUSH_SECONDS": "0.2"})
    app = build_app(config, schedule=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/devices")).status_code == 303   # login required
            assert (await client.get("/api/health")).json()["ok"] is True
            page = await client.get("/login")
            csrf = csrf_of(page.text)
            password = (tmp_path / ADMIN_PASSWORD_FILE).read_text().strip()
            bad = await client.post("/login", data={"csrf": csrf, "username": "admin", "password": "nope"})
            assert bad.headers["location"] == "/login"
            ok = await client.post("/login", data={"csrf": csrf, "username": "admin", "password": password})
            assert ok.headers["location"] == "/"
            # Forms without the CSRF token are refused.
            assert (await client.post("/rates", data={"price_per_kwh": "1"})).status_code == 403

            response = await client.post("/devices", data={
                "csrf": csrf, "name": "LINX-1", "endpoint": device_server, "security_mode": "none",
                "sampling_ms": "200", "enabled": "on"})
            assert response.status_code == 303
            browse = await client.get("/devices/1/browse")
            assert browse.status_code == 200 and "nvoPowerSumNR" in browse.text
            node_ids = re.findall(r'name="node_id" value="([^"]+)"', browse.text)
            assert len(node_ids) == 4
            # The kinds were guessed from names and types.
            assert re.search(r'nvoPowerSumNR.*?<option selected>energy_counter', browse.text, re.S)
            # The page sends a kind for every listed point, ticked or not: thousands on big devices.
            unticked = {f"kind:ns=2;i={i}": "analog" for i in range(100_000, 120_000)}
            recorded = await client.post("/devices/1/points", data={
                "csrf": csrf, "node_id": node_ids, **unticked})
            assert recorded.status_code == 303, recorded.text

            for _ in range(50):
                points = await client.get("/points")
                if points.text.count("Good") >= 4:
                    break
                await asyncio.sleep(0.2)
            assert points.text.count("Good") >= 4, points.text

            trend = (await client.get("/api/trend", params={"points": "1,2,3", "range": "1h"})).json()
            assert trend["resolution"] == "raw" and len(trend["series"]) == 3
            assert any(series["v"] for series in trend["series"])
            assert (await client.get("/trends.csv", params={"points": "1", "range": "1h"})).text.startswith("timestamp")

            await client.post("/rates", data={"csrf": csrf, "schedule": "default", "price_per_kwh": "0.18",
                                              "currency": "USD", "effective_from": "2026-01-01"})
            created = await client.post("/tenants", data={"csrf": csrf, "name": "Suite 101",
                                                          "emails": "a@example.invalid", "active": "on"})
            tenant_url = created.headers["location"]
            kwh_id = re.search(r'<option value="(\d+)">LINX-1 · WattNode-1/nvoPowerSumNR',
                               (await client.get(tenant_url)).text).group(1)
            await client.post(f"{tenant_url}/meters", data={"csrf": csrf, "name": "Panel A",
                                                            "kwh_point_id": kwh_id, "kwh_scale": "1"})
            assert "Panel A" in (await client.get(tenant_url)).text
            generated = await client.post("/bills/generate", data={"csrf": csrf, "month": "2026-12"})
            bills = await client.get(generated.headers["location"])
            assert "Suite 101" in bills.text and "draft" in bills.text
            bill_id = re.search(r"/bills/(\d+)/finalize", bills.text).group(1)
            pdf = await client.get(f"/bills/{bill_id}.pdf")
            assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
            await client.post(f"/bills/{bill_id}/finalize", data={"csrf": csrf, "month": "2026-12"})
            # A final bill is not recalculated.
            await client.post("/bills/generate", data={"csrf": csrf, "month": "2026-12"})
            row = await app.state.ctx.db.fetchone("SELECT status FROM invoices WHERE id = %s", (int(bill_id),))
            assert row["status"] == "final"
            await client.post(f"/bills/{bill_id}/reopen", data={"csrf": csrf, "month": "2026-12"})
            row = await app.state.ctx.db.fetchone("SELECT status FROM invoices WHERE id = %s", (int(bill_id),))
            assert row["status"] == "draft"

            await client.post("/reports", data={"csrf": csrf, "name": "Daily AHU", "kind": "trend",
                                                 "period": "daily", "point_ids": ["2", "3"],
                                                 "cost_point_ids": [kwh_id], "cost_schedule": "default",
                                                 "formats": ["pdf", "csv"], "enabled": "on"})
            many = await client.post("/reports", data={"csrf": csrf, "name": "", "kind": "trend",
                                                       "point_ids": [str(i) for i in range(1500)]})
            assert many.status_code == 303, many.text   # refused for its name, not its size
            run = await client.post("/reports/1/run", data={"csrf": csrf})
            assert run.status_code == 303, run.text[:2000]
            reports = await client.get("/reports")
            assert "Report built (3 file(s))" in reports.text, re.findall(r"class=\"msg[^\"]*\">([^<]*)", reports.text)
            editing = (await client.get("/reports?edit=1")).text
            assert re.search(rf'name="cost_point_ids" value="{kwh_id}" checked', editing)
            assert editing.count('name="cost_point_ids"') == 1   # only energy counters are offered
            download = await client.get("/runs/1/file/0")
            assert download.status_code == 200 and download.content.startswith(b"%PDF")

            # Deleting a run removes its files, unless another run lists the same ones.
            await client.post("/reports/1/run", data={"csrf": csrf})
            db = app.state.ctx.db
            files = [Path(name) for name in (await db.fetchone("SELECT files FROM report_runs WHERE id = 2"))["files"]]
            outside = tmp_path / "keep.txt"
            outside.write_text("not a report")
            await db.execute("UPDATE report_runs SET files = files || %s::text WHERE id = 2", (str(outside),))
            assert (await client.post("/runs/1/delete", data={})).status_code == 403
            await client.post("/runs/1/delete", data={"csrf": csrf})
            assert len(files) == 3 and all(path.exists() for path in files)
            await db.execute("UPDATE report_runs SET status = 'running' WHERE id = 2")
            await client.post("/runs/2/delete", data={"csrf": csrf})
            assert await db.fetchone("SELECT id FROM report_runs WHERE id = 2")   # still in progress
            await db.execute("UPDATE report_runs SET status = 'ok' WHERE id = 2")
            await client.post("/runs/2/delete", data={"csrf": csrf})
            assert not any(path.exists() for path in files) and outside.exists()
            assert await db.fetch("SELECT id FROM report_runs") == []

            for path in ("/health", "/devices", "/trends", "/tenants", "/rates", "/settings", "/reports?edit=1"):
                assert (await client.get(path)).status_code == 200, path
            saved = await client.post("/settings/smtp", data={"csrf": csrf, "host": "smtp.example.invalid",
                                                              "port": "587", "security": "starttls",
                                                              "sender": "r@example.invalid", "password": "pw"})
            assert saved.status_code == 303
            assert "smtp.example.invalid" in (await client.get("/settings")).text
            stored = await app.state.ctx.db.fetchone("SELECT value FROM settings WHERE key = 'smtp'")
            assert "pw" not in str(stored["value"].get("password_enc"))   # encrypted at rest

            await client.post("/settings/users", data={"csrf": csrf, "username": "viewer1",
                                                       "password": "viewer-pass-1", "role": "viewer"})
            await client.post("/logout", data={"csrf": csrf})
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as viewer:
                vcsrf = csrf_of((await viewer.get("/login")).text)
                await viewer.post("/login", data={"csrf": vcsrf, "username": "viewer1", "password": "viewer-pass-1"})
                assert (await viewer.get("/trends")).status_code == 200
                # Viewers can look but not change anything.
                denied = await viewer.post("/rates", data={"csrf": vcsrf, "price_per_kwh": "9",
                                                           "effective_from": "2026-01-01"})
                assert denied.status_code == 403
                assert (await viewer.post("/runs/1/delete", data={"csrf": vcsrf})).status_code == 403
                changed = await viewer.post("/settings/password", data={"csrf": vcsrf, "current": "viewer-pass-1",
                                                                        "new": "viewer-pass-2"})
                assert changed.status_code == 303


async def test_unreachable_device_gives_a_readable_reason(migrated_url, tmp_path, unused_opcua_port):
    config = load_config(environ={"REPORTR_DATABASE_URL": migrated_url, "REPORTR_PATHS_DATA_DIR": str(tmp_path),
                                  "REPORTR_SECURITY_INITIAL_ADMIN_PASSWORD": "admin-pass-1"})
    app = build_app(config, schedule=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            csrf = csrf_of((await client.get("/login")).text)
            await client.post("/login", data={"csrf": csrf, "username": "admin", "password": "admin-pass-1"})
            await client.post("/devices", data={"csrf": csrf, "name": "Nowhere", "security_mode": "sign_encrypt",
                                                "endpoint": f"opc.tcp://127.0.0.1:{unused_opcua_port}"})
            await client.post("/devices/1/certificate", data={"csrf": csrf})
            messages = re.findall(r'class="msg error">([^<]*)', (await client.get("/devices")).text)
            assert messages and "Could not fetch the server certificate. Device unreachable" in messages[0], messages
