from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEVELOPER_WATERMARK = "Parthiv Patel | AI & Software Developer | Founder : @KAVIQ"


def _resolve_data_root() -> Path:
    custom_dir = os.environ.get("UDAAN_DATA_DIR", "").strip()
    if custom_dir:
        return Path(custom_dir).expanduser().resolve()
    # Packaged EXE keeps mutable data in %LOCALAPPDATA%\UDAAN HUB so rebuilds never wipe it.
    if getattr(sys, "frozen", False):
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "UDAAN HUB"
    return BASE_DIR


ROOT = _resolve_data_root()
ROOT.mkdir(parents=True, exist_ok=True)

STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
DB_PATH = ROOT / "udaan_hub.db"
UPLOAD_DIR = ROOT / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
WEBVIEW_STORAGE_DIR = ROOT / "webview_cache"
WEBVIEW_STORAGE_DIR.mkdir(parents=True, exist_ok=True)

KEY_FILE = ROOT / ".secret_key"
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "pdf", "webp"}
MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # Allows backup ZIP restore up to 16 MB; individual proof uploads enforce 8 MB.

SLAB_SOURCES = [
    ("og_gang", "OG Gang"),
    ("slab_1", "Slab 1"),
    ("slab_2", "Slab 2"),
    ("couple", "Couple"),
    ("patan", "Patan"),
]


def load_or_create_secret_key() -> str:
    env_key = os.environ.get("UDAAN_SECRET_KEY", "").strip()
    if env_key:
        return env_key
    if not KEY_FILE.exists():
        KEY_FILE.write_text(secrets.token_hex(32), encoding="utf-8")
    return KEY_FILE.read_text(encoding="utf-8").strip()


def get_server_host_port() -> tuple[str, int]:
    host = os.environ.get("UDAAN_HOST", "0.0.0.0").strip() or "0.0.0.0"
    raw_port = os.environ.get("UDAAN_PORT", "").strip() or os.environ.get("PORT", "5000").strip()
    try:
        port = int(raw_port)
    except ValueError:
        port = 5000
    return host, port
