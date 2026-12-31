import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import time
import socket
import asyncio
import webbrowser
import threading
import subprocess
import json
import logging
from pathlib import Path
from typing import Optional
from PIL import Image
import uvicorn
from app.config import settings
from app.resources import get_asset_path
from app.main import app as fastapi_app

_server_instance: Optional[uvicorn.Server] = None
_tray_instance = None
RESTART_EXIT_CODE = 75
logger = logging.getLogger("inew.launcher")


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host, port)) == 0


def _open_browser_when_ready(url: str, port: int) -> None:
    health_url = f"http://127.0.0.1:{port}/health/ready"
    import urllib.request
    for i in range(60):
        time.sleep(0.2)
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status in (200, 301, 302, 303):
                    webbrowser.open(url)
                    break
        except Exception:
            if _port_in_use(port) and i >= 25:
                webbrowser.open(url)
                break


def _make_tray(stop_event: threading.Event):
    global _tray_instance
    try:
        import pystray
        tray_img_path = get_asset_path("app/web/static/img/tray.png")
        if not tray_img_path.is_file():
            img = Image.new("RGBA", (64, 64), color=(34, 158, 217, 255))
        else:
            # Copy the decoded pixels so the tray icon does not retain the
            # source file handle for the lifetime of the desktop process.
            with Image.open(tray_img_path) as source_image:
                img = source_image.copy()

        def on_open(icon, item):
            webbrowser.open(f"http://127.0.0.1:{settings.PORT}")

        def on_exit(icon, item):
            icon.stop()
            stop_event.set()
            global _server_instance
            if _server_instance is not None:
                _server_instance.should_exit = True

        menu = pystray.Menu(
            pystray.MenuItem("Mở iNew", on_open, default=True),
            pystray.MenuItem("Thoát", on_exit)
        )
        icon = pystray.Icon("iNew", img, "iNew - Tin tức đa nền tảng", menu)
        _tray_instance = icon
        icon.run()
    except Exception as e:
        print(f"Tray icon warning: {e}")


def _prepare_environment() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.raw_media_dir.mkdir(parents=True, exist_ok=True)
    settings.edited_media_dir.mkdir(parents=True, exist_ok=True)
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    settings.final_outputs_dir.mkdir(parents=True, exist_ok=True)
    settings.voices_dir.mkdir(parents=True, exist_ok=True)
    settings.lipsync_dir.mkdir(parents=True, exist_ok=True)
    settings.avatars_dir.mkdir(parents=True, exist_ok=True)


def _watch_restart(server: uvicorn.Server, stop_event: threading.Event, restart_event: threading.Event) -> None:
    restart_flag = settings.data_dir / ".restart_pending"
    while not stop_event.wait(0.25):
        if not server.started or not restart_flag.is_file():
            continue
        try:
            request = json.loads(restart_flag.read_text(encoding="utf-8"))
            if not isinstance(request, dict) or request.get("pid") != os.getpid():
                continue
            restart_flag.unlink()
        except (OSError, ValueError):
            continue
        # Give the requesting HTTP response time to reach the browser first.
        if stop_event.wait(0.75):
            return
        restart_event.set()
        logger.info("Restart requested; shutting down the server gracefully.")
        server.should_exit = True
        return


def _restart_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [sys.executable, "-B", "-m", "app.launcher"]


def _supervise_restarts() -> int:
    # Keep the original C# launcher's child alive so its mutex and log pipes
    # remain owned throughout successive fresh Python/frozen-runtime processes.
    child_env = os.environ.copy()
    child_env["INEW_SUPERVISED_CHILD"] = "1"
    while True:
        logger.info("Starting a fresh iNew server process after graceful shutdown.")
        child = subprocess.Popen(_restart_command(), env=child_env)
        try:
            code = child.wait()
        except KeyboardInterrupt:
            # Console shutdown reaches the shared process group, including the
            # child server; let its normal Uvicorn shutdown finish first.
            return child.wait()
        if code != RESTART_EXIT_CODE:
            return code


def serve() -> int:
    global _server_instance
    from app.services.desktop import get_bind_host, get_server_port, read_desktop_config
    _prepare_environment()
    host, port = get_bind_host(), get_server_port()
    settings.HOST, settings.PORT = host, port
    os.environ["INEW_BOUND_HOST"] = host
    os.environ["INEW_BOUND_PORT"] = str(port)
    os.environ["INEW_RESTART_OWNER_PID"] = str(os.getpid())
    desktop_ui = os.environ.get("INEW_DESKTOP_UI", "1") != "0"
    url = f"http://127.0.0.1:{port}"
    if desktop_ui and read_desktop_config().get("auto_open_browser", True):
        threading.Thread(target=_open_browser_when_ready, args=(url, port), daemon=True).start()

    stop_event = threading.Event()
    restart_event = threading.Event()
    if desktop_ui and os.name == "nt":
        threading.Thread(target=_make_tray, args=(stop_event,), daemon=True).start()

    class RedactOAuthCallback(logging.Filter):
        def filter(self, record):
            args = record.args
            if isinstance(args, tuple) and len(args) == 5 and "/settings/oauth/" in str(args[2]):
                record.args = (*args[:2], str(args[2]).split("?")[0], *args[3:])
            return True

    config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=port,
        log_level="info",
        reload=False,
        lifespan=os.environ.get("INEW_LAUNCHER_LIFESPAN", "auto"),
    )
    logging.getLogger("uvicorn.access").addFilter(RedactOAuthCallback())
    _server_instance = uvicorn.Server(config)
    watcher = threading.Thread(target=_watch_restart, args=(_server_instance, stop_event, restart_event), daemon=True)
    watcher.start()
    try:
        _server_instance.run()
    except KeyboardInterrupt:
        # Uvicorn has already performed its signal-driven graceful shutdown.
        pass
    finally:
        manually_stopped = stop_event.is_set()
        stop_event.set()
        watcher.join(timeout=2)
        if _tray_instance is not None:
            _tray_instance.stop()
        os.environ.pop("INEW_RESTART_OWNER_PID", None)
    if restart_event.is_set() and not manually_stopped:
        if os.environ.get("INEW_SUPERVISED_CHILD") == "1":
            return RESTART_EXIT_CODE
        return _supervise_restarts()
    return 0


main = serve


if __name__ == "__main__":
    raise SystemExit(serve())
