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
from pathlib import Path
from typing import Optional
from PIL import Image
import uvicorn
from app.config import settings
from app.resources import get_asset_path
from app.main import app as fastapi_app

_server_instance: Optional[uvicorn.Server] = None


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
    try:
        import pystray
        tray_img_path = get_asset_path("app/web/static/img/tray.png")
        if not tray_img_path.is_file():
            img = Image.new("RGBA", (64, 64), color=(34, 158, 217, 255))
        else:
            img = Image.open(tray_img_path)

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


def serve() -> None:
    global _server_instance
    _prepare_environment()
    url = f"http://127.0.0.1:{settings.PORT}"
    threading.Thread(target=_open_browser_when_ready, args=(url, settings.PORT), daemon=True).start()

    stop_event = threading.Event()
    if os.name == "nt":
        threading.Thread(target=_make_tray, args=(stop_event,), daemon=True).start()

    config = uvicorn.Config(
        fastapi_app,
        host=settings.HOST,
        port=settings.PORT,
        log_level="info",
        reload=False
    )
    _server_instance = uvicorn.Server(config)
    _server_instance.run()


main = serve


if __name__ == "__main__":
    serve()
