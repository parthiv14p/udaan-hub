from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

import requests
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.serving import make_server

from udaan_hub.assets import ensure_brand_assets
from udaan_hub.config import (
    MAX_UPLOAD_BYTES,
    ROOT,
    STATIC_DIR,
    TEMPLATES_DIR,
    WEBVIEW_STORAGE_DIR,
    get_server_host_port,
    load_or_create_secret_key,
)
from udaan_hub.db import init_db, is_postgres, load_or_create_db_secret_key
from udaan_hub.realtime import broker
from udaan_hub.routes import bp
from udaan_hub.services import configured_sources, get_lan_urls, sync_google_sheets, tunnel_manager
from udaan_hub.tray import attach_windows_tray

_SYNC_THREAD_STARTED = False
_SYNC_LOCK = threading.Lock()


def _auto_sync_interval_sec() -> int:
    raw = os.environ.get("UDAAN_AUTO_SYNC_INTERVAL_SEC", "").strip()
    if raw.isdigit():
        return max(20, int(raw))
    return 900 if is_postgres() else 20


def _background_google_sync() -> None:
    # Local SQLite polls every 20s; cloud Postgres defaults to 15 min so free-tier DBs can sleep while webhooks push live.
    time.sleep(15 if is_postgres() else 5)
    while True:
        try:
            if configured_sources():
                imported, _ = sync_google_sheets(notify=True)
                if imported:
                    print(f"[UDAAN HUB] Auto-sync imported {imported} new Google Form response(s).")
        except Exception as exc:
            print(f"[UDAAN HUB] Google auto-sync warning: {exc}")
        time.sleep(_auto_sync_interval_sec())


def start_background_sync() -> None:
    global _SYNC_THREAD_STARTED
    with _SYNC_LOCK:
        if not _SYNC_THREAD_STARTED:
            threading.Thread(target=_background_google_sync, daemon=True).start()
            _SYNC_THREAD_STARTED = True


def create_app() -> Flask:
    ensure_brand_assets()
    init_db()

    application = Flask(
        __name__,
        static_folder=str(STATIC_DIR),
        template_folder=str(TEMPLATES_DIR),
    )
    application.wsgi_app = ProxyFix(application.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)  # type: ignore[method-assign]
    application.secret_key = load_or_create_db_secret_key(load_or_create_secret_key())
    application.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    application.config["SESSION_COOKIE_HTTPONLY"] = True
    application.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=14)
    application.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    application.config["SEND_FILE_MAX_AGE_DEFAULT"] = timedelta(days=7)

    application.register_blueprint(bp)

    # Under Gunicorn in cloud deployments, start background Google sync automatically.
    if "gunicorn" in sys.modules and os.environ.get("UDAAN_DISABLE_AUTO_SYNC") != "1":
        start_background_sync()

    return application


app = create_app()


def _is_udaan_already_running(port: int) -> bool:
    try:
        resp = requests.get(f"http://127.0.0.1:{port}/health", timeout=0.8)
        if resp.ok and resp.json().get("app") == "udaan-hub":
            return True
    except Exception:
        pass
    return False


def _find_free_port(preferred: int) -> int:
    for candidate in [preferred, *range(preferred + 1, preferred + 20)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", candidate))
                return candidate
            except OSError:
                continue
    return preferred


def _print_banner(port: int) -> None:
    lan_urls = get_lan_urls(port)
    print("\n====================================================")
    print("  UDAAN HUB — Real-Time Desktop & iOS Server")
    print("====================================================")
    print(f"  Local Desktop : http://127.0.0.1:{port}")
    for u in lan_urls:
        print(f"  iPhone / LAN  : {u}")
    print("  First login   : admin / Udaan@123")
    print("====================================================\n")


def _resolve_remote_url(cli_remote: str | None) -> str:
    if cli_remote:
        return cli_remote.strip().rstrip("/")
    env_remote = os.environ.get("UDAAN_REMOTE_URL", "").strip().rstrip("/")
    if env_remote:
        return env_remote
    return ""


def run_desktop(host: str, port: int, use_tray: bool = True, remote_url: str = "") -> int:
    server = None
    active_port = port
    is_remote = bool(remote_url)
    storage_dir = ROOT / "webview_cache_remote" if is_remote else WEBVIEW_STORAGE_DIR
    storage_dir.mkdir(parents=True, exist_ok=True)

    if is_remote:
        target_url = remote_url
        print(f"\n[UDAAN HUB] Opening Desktop App connected to Cloud Server: {target_url}\n")
    else:
        existing = _is_udaan_already_running(port)
        if existing:
            try:
                res = requests.get(f"http://127.0.0.1:{port}/internal/bring-to-front", timeout=1.0)
                if res.ok and res.json().get("focused"):
                    print("[UDAAN HUB] Already running — brought existing Desktop window to front.")
                    return 0
            except Exception:
                pass
            # Headless server already running on port; open a separate WebView2 storage folder.
            import tempfile
            storage_dir = Path(tempfile.mkdtemp(prefix="udaan-wv-"))
        else:
            active_port = _find_free_port(port)
            os.environ["UDAAN_PORT"] = str(active_port)
            start_background_sync()
            server = make_server(host, active_port, app, threaded=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            for _ in range(30):
                if _is_udaan_already_running(active_port):
                    break
                time.sleep(0.1)

        _print_banner(active_port)
        target_url = f"http://127.0.0.1:{active_port}"

    try:
        import webview

        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

        ico_path = STATIC_DIR / "icons" / "udaan.ico"
        icon_arg = str(ico_path) if ico_path.exists() else None

        window = webview.create_window(
            "UDAAN HUB — Conference Command Center",
            target_url,
            width=1360,
            height=860,
            min_size=(960, 640),
            text_select=True,
            background_color="#f8fafc",
        )
        if use_tray and window is not None and sys.platform == "win32":
            restore_fn = attach_windows_tray(
                window=window,
                ico_path=ico_path,
                local_url=target_url,
                tunnel_manager=None if is_remote else tunnel_manager,
                port=active_port,
                is_remote_mode=is_remote,
            )
            app.config["DESKTOP_RESTORE_FN"] = restore_fn
            if not is_remote and hasattr(restore_fn, "notify_balloon"):
                broker.set_desktop_notifier(restore_fn.notify_balloon)

            def notify_desktop(title: str, body: str = "", is_warn: bool = False) -> bool:
                if hasattr(restore_fn, "notify_balloon"):
                    restore_fn.notify_balloon(str(title), str(body), bool(is_warn))
                    return True
                return False

            window.expose(notify_desktop)

        webview.start(
            private_mode=False,
            storage_path=str(storage_dir),
            icon=icon_arg,
        )
    except Exception as exc:
        print(f"[UDAAN HUB] Desktop window unavailable ({exc}). Running in web server mode...")
        if server is not None:
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    finally:
        if not is_remote:
            tunnel_manager.stop()
        if server is not None:
            server.shutdown()
    return 0


def run_server(host: str, port: int) -> int:
    start_background_sync()
    active_port = _find_free_port(port)
    os.environ["UDAAN_PORT"] = str(active_port)
    _print_banner(active_port)
    server = make_server(host, active_port, app, threaded=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tunnel_manager.stop()
        server.shutdown()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="UDAAN HUB Desktop & Real-Time Server")
    parser.add_argument(
        "--server",
        "--web",
        action="store_true",
        dest="server_only",
        help="Run headless web server only without opening the native desktop window",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Quit immediately when closing the Desktop window instead of minimizing to Windows System Tray",
    )
    parser.add_argument(
        "--remote",
        type=str,
        default=None,
        help="Open Desktop App connected to a 24/7 Cloud URL (e.g. https://udaan-hub.onrender.com)",
    )
    parser.add_argument("--port", type=int, default=None, help="Override listen port (default: 5000)")
    args = parser.parse_args()

    host, port = get_server_host_port()
    if args.port:
        port = args.port

    server_only = args.server_only or os.environ.get("UDAAN_SERVER_ONLY", "") == "1"
    if server_only:
        return run_server(host, port)

    remote_url = _resolve_remote_url(args.remote)
    return run_desktop(host, port, use_tray=not args.no_tray, remote_url=remote_url)


if __name__ == "__main__":
    sys.exit(main())