"""PostgreSQL fixtures. Uses REPORTR_TEST_DATABASE_URL (TimescaleDB) and
REPORTR_TEST_PLAIN_DATABASE_URL when set; otherwise starts throwaway containers with
podman or docker. Tests are skipped when neither is possible."""

import os
import shutil
import socket
import subprocess
import time
import uuid

import psycopg
import pytest

IMAGES = {
    "timescale": "docker.io/timescale/timescaledb:latest-pg16",
    "plain": "docker.io/library/postgres:16-alpine",
}


def _engine() -> str | None:
    return shutil.which("podman") or shutil.which("docker")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start(kind: str):
    engine = _engine()
    if engine is None:
        pytest.skip("no PostgreSQL available (set REPORTR_TEST_DATABASE_URL or install podman/docker)")
    port = _free_port()
    name = f"reportr-test-{kind}-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [engine, "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:5432",
         "-e", "POSTGRES_PASSWORD=test", "-e", "POSTGRES_DB=reportr", IMAGES[kind]],
        check=True, capture_output=True,
    )
    url = f"postgresql://postgres:test@127.0.0.1:{port}/reportr"
    deadline = time.monotonic() + 60
    while True:
        try:
            with psycopg.connect(url, connect_timeout=2) as connection:
                connection.execute("SELECT 1")
            # The image restarts once after initdb; wait for that to settle.
            time.sleep(1.5)
            with psycopg.connect(url, connect_timeout=2) as connection:
                connection.execute("SELECT 1")
            break
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                subprocess.run([engine, "rm", "-f", name], capture_output=True)
                raise
            time.sleep(0.5)
    return url, lambda: subprocess.run([engine, "rm", "-f", name], capture_output=True)


def _server(kind: str, env_name: str):
    if os.environ.get(env_name):
        yield os.environ[env_name]
        return
    url, stop = _start(kind)
    try:
        yield url
    finally:
        stop()


@pytest.fixture(scope="session")
def timescale_server():
    yield from _server("timescale", "REPORTR_TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def plain_server():
    yield from _server("plain", "REPORTR_TEST_PLAIN_DATABASE_URL")


def _fresh_database(server_url: str) -> str:
    """A new empty database on the server, so tests never see each other's rows."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(server_url, autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{name}"')
    return server_url.rsplit("/", 1)[0] + f"/{name}"


@pytest.fixture
def timescale_url(timescale_server):
    return _fresh_database(timescale_server)


@pytest.fixture
def plain_url(plain_server):
    return _fresh_database(plain_server)


@pytest.fixture
def migrated_url(timescale_url):
    from reportr.db.migrate import migrate

    migrate(timescale_url)
    return timescale_url
