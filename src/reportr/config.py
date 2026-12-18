"""Configuration: defaults ← reportr.toml ← REPORTR_<SECTION>_<KEY> environment variables.

Docker passes everything through the environment; the Windows service uses reportr.toml
next to the executable (or the file given with --config).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class HttpConfig:
    host: str = "127.0.0.1"
    port: int = 8080
    # Set true behind HTTPS; plain-HTTP sites (localhost, LAN) need false or the cookie is dropped.
    secure_cookies: bool = False


@dataclass(frozen=True)
class DatabaseConfig:
    url: str = "postgresql://reportr:reportr@localhost:5432/reportr"
    pool_min: int = 1
    pool_max: int = 10


@dataclass(frozen=True)
class CollectorConfig:
    enabled: bool = True
    queue_size: int = 50_000
    batch_size: int = 500
    flush_seconds: float = 2.0
    browse_max_nodes: int = 20_000
    browse_max_depth: int = 15
    reconnect_initial_delay: float = 1.0
    reconnect_max_delay: float = 60.0


@dataclass(frozen=True)
class SiteConfig:
    timezone: str = "UTC"
    retention_days: int = 730


@dataclass(frozen=True)
class PathsConfig:
    data_dir: str = "./data"


@dataclass(frozen=True)
class SecretsConfig:
    # Fernet key for stored device/SMTP passwords. Empty: a key file in data_dir is used
    # (created on first start, readable only by the service account).
    secret_key: str = ""
    # Created on first start when there are no users yet. Empty password: one is
    # generated and written to data_dir/initial-admin-password.txt.
    initial_admin_user: str = "admin"
    initial_admin_password: str = ""


@dataclass(frozen=True)
class Config:
    http: HttpConfig = field(default_factory=HttpConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    collector: CollectorConfig = field(default_factory=CollectorConfig)
    site: SiteConfig = field(default_factory=SiteConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    security: SecretsConfig = field(default_factory=SecretsConfig)

    @property
    def data_dir(self) -> Path:
        return Path(self.paths.data_dir).expanduser().resolve()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.site.timezone)


def _coerce(raw: Any, type_name: str, name: str) -> Any:
    if type_name == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{name}: expected true/false, got {raw!r}")
    if type_name == "int":
        return int(raw)
    if type_name == "float":
        return float(raw)
    return str(raw)


def _merge(section: Any, values: dict[str, Any], prefix: str) -> Any:
    known = {item.name: item for item in fields(section)}
    unknown = set(values) - set(known)
    if unknown:
        raise ValueError(f"Unknown setting(s) in [{prefix}]: {', '.join(sorted(unknown))}")
    changes = {
        key: _coerce(value, str(known[key].type), f"{prefix}.{key}")
        for key, value in values.items()
    }
    return replace(section, **changes)


def load_config(path: str | Path | None = None, environ: dict[str, str] | None = None) -> Config:
    environ = dict(os.environ if environ is None else environ)
    file_values: dict[str, dict[str, Any]] = {}
    if path is None and environ.get("REPORTR_CONFIG"):
        path = environ["REPORTR_CONFIG"]
    if path is not None:
        # utf-8-sig: Windows editors and PowerShell may save the file with a byte-order mark.
        file_values = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
    defaults = Config()
    sections = {item.name: getattr(defaults, item.name) for item in fields(defaults)}
    unknown_sections = set(file_values) - set(sections)
    if unknown_sections:
        raise ValueError(f"Unknown section(s): {', '.join(sorted(unknown_sections))}")
    for name, section in sections.items():
        values = dict(file_values.get(name, {}))
        for item in fields(section):
            env_name = f"REPORTR_{name.upper()}_{item.name.upper()}"
            if env_name in environ:
                values[item.name] = environ[env_name]
        sections[name] = _merge(section, values, name)
    config = Config(**sections)
    ZoneInfo(config.site.timezone)  # fail fast on a bad zone name
    return config
