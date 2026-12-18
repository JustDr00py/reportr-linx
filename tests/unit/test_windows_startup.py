"""Windows-only start-up traps that can be checked on any platform."""
import asyncio

import uvicorn

from reportr.__main__ import EVENT_LOOP
from reportr.config import load_config


def test_config_with_byte_order_mark_loads(tmp_path):
    path = tmp_path / "reportr.toml"
    path.write_text('[http]\nport = 9090\n', encoding="utf-8-sig")
    assert load_config(path, environ={}).http.port == 9090


def test_server_uses_the_selector_loop(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    factory = uvicorn.Config(app=None, loop=EVENT_LOOP).get_loop_factory()
    assert factory is asyncio.SelectorEventLoop
