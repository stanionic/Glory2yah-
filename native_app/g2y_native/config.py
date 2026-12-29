"""Configuration for the Glory2Yah native Kivy client.

Only *local device* storage is configured here.  The native app never opens
the Flask application's instance database; it talks to the live site over
HTTPS and keeps its own small SQLite cache/outbox on the device.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

# Canonical public origin (see render.yaml -> SITE_URL).
DEFAULT_SERVER_URL = "https://www.glory2yah.net"

APP_DIR_NAME = "Glory2YahPub"


@dataclass(frozen=True)
class NativeConfig:
    server_url: str = DEFAULT_SERVER_URL
    data_dir: Path = Path.home() / ".glory2yahpub-native"
    timeout: float = 12.0
    probe_timeout: float = 5.0
    probe_interval: float = 8.0
    sync_interval: float = 20.0
    page_size: int = 20

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "native_offline.sqlite3"


def _float_env(env, name, default, minimum=0.1):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return max(float(minimum), value)


def normalize_server_url(raw):
    """Validate and normalize a server origin."""
    value = (raw or "").strip()
    if not value:
        return DEFAULT_SERVER_URL
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "G2Y_NATIVE_SERVER_URL dwe kòmanse ak http:// oswa https://"
        )
    return value.rstrip("/")


def default_data_dir():
    """Best platform-appropriate local data directory (non-Android)."""
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming"
        )
        return Path(base) / APP_DIR_NAME / "native"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / f"{APP_DIR_NAME}Native"
        )
    if "ANDROID_ARGUMENT" in os.environ or hasattr(sys, "getandroidapilevel"):
        return Path.home() / ".glory2yahpub-native"
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share"
    )
    return Path(base) / "glory2yahpub-native"


def load_config(environ=None, data_dir=None):
    """Build a :class:`NativeConfig` from environment / explicit overrides."""
    env = os.environ if environ is None else environ
    raw_url = (
        env.get("G2Y_NATIVE_SERVER_URL")
        or env.get("G2Y_SERVER_URL")
        or DEFAULT_SERVER_URL
    )
    server_url = normalize_server_url(raw_url)

    if data_dir is None:
        data_dir = env.get("G2Y_NATIVE_DATA_DIR") or default_data_dir()
    data_path = Path(data_dir).expanduser()
    data_path.mkdir(parents=True, exist_ok=True)

    try:
        page_size = int(env.get("G2Y_NATIVE_PAGE_SIZE") or 20)
    except (TypeError, ValueError):
        page_size = 20
    page_size = max(5, min(50, page_size))

    return NativeConfig(
        server_url=server_url,
        data_dir=data_path,
        timeout=_float_env(env, "G2Y_NATIVE_TIMEOUT", 12.0, 0.2),
        probe_timeout=_float_env(env, "G2Y_NATIVE_PROBE_TIMEOUT", 5.0, 0.1),
        probe_interval=_float_env(env, "G2Y_NATIVE_PROBE_INTERVAL", 8.0, 0.1),
        sync_interval=_float_env(env, "G2Y_NATIVE_SYNC_INTERVAL", 20.0, 0.1),
        page_size=page_size,
    )
