import socket
from datetime import datetime, timezone

import pytest

from reportr.core.models import Sample


@pytest.fixture
def sample_factory():
    def create(value=10.0, node_id="ns=2;s=Temperature", quality="Good", offset=0):
        return Sample(
            node_id=node_id,
            value=value,
            timestamp=datetime(2026, 1, 1, 0, 0, offset, tzinfo=timezone.utc),
            source_timestamp=datetime(2026, 1, 1, 0, 0, offset, tzinfo=timezone.utc),
            quality=quality,
        )

    return create


@pytest.fixture
def unused_opcua_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
