import os
import sys
import json
import socket
import logging
import webbrowser
import uuid
from pathlib import Path
from typing import List, Dict, Any, Optional

from app.config import settings

logger = logging.getLogger("ak_news.desktop")

DEFAULT_PORT = 8000
DESKTOP_CONFIG_NAME = "desktop.json"


def get_desktop_config_path() -> Path:
    return settings.data_dir / DESKTOP_CONFIG_NAME


def read_desktop_config() -> Dict[str, Any]:
    defaults = {"allow_lan": settings.ALLOW_LAN, "port": settings.PORT, "auto_open_browser": True}
    cfg_path = get_desktop_config_path()
    if cfg_path.exists():
        try:
            value = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError("Desktop configuration must be an object")
            return {**defaults, **value}
        except Exception as e:
            logger.warning(f"Failed to read desktop config: {e}")
    return defaults


def write_desktop_config(cfg: Dict[str, Any]) -> None:
    cfg_path = get_desktop_config_path()
    temporary = cfg_path.with_name(f"{cfg_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        temporary.replace(cfg_path)
    except Exception as e:
        logger.error(f"Failed to write desktop config: {e}")
        raise
    finally:
        temporary.unlink(missing_ok=True)


def saved_allow_lan() -> bool:
    value = read_desktop_config().get("allow_lan", settings.ALLOW_LAN)
    return value is True or str(value).lower() in ("true", "on", "1")


def currently_lan() -> bool:
    host = os.environ.get("INEW_BOUND_HOST", settings.HOST)
    return host not in ("127.0.0.1", "localhost", "::1")


def get_bind_host() -> str:
    # An explicit process override is used by isolated runs and deployments.
    return os.environ.get("HOST") or ("0.0.0.0" if saved_allow_lan() else "127.0.0.1")


def set_allow_lan(enabled: bool) -> None:
    cfg = read_desktop_config()
    cfg["allow_lan"] = enabled
    write_desktop_config(cfg)
    settings.ALLOW_LAN = enabled
    logger.info(f"LAN access setting changed to: {enabled}")


def lan_addresses() -> List[str]:
    """Discover all non-loopback local network IP addresses."""
    addresses = []
    try:
        # Standard UDP socket trick to get primary outbound IP without sending data
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0)
        try:
            s.connect(("10.255.255.255", 1))
            primary_ip = s.getsockname()[0]
            if primary_ip and not primary_ip.startswith("127."):
                addresses.append(primary_ip)
        except Exception:
            pass
        finally:
            s.close()
    except Exception:
        pass

    # Hostname fallback
    try:
        host_name = socket.gethostname()
        for ip in socket.gethostbyname_ex(host_name)[2]:
            if not ip.startswith("127.") and ip not in addresses:
                addresses.append(ip)
    except Exception:
        pass

    return addresses


def get_server_port() -> int:
    for name in ("INEW_PORT", "PORT"):
        env_port = os.environ.get(name)
        try:
            port = int(env_port)
            if 1 <= port <= 65535:
                return port
        except (TypeError, ValueError):
            continue
    cfg = read_desktop_config()
    try:
        port = int(cfg.get("port", settings.PORT))
        return port if 1 <= port <= 65535 else settings.PORT
    except (ValueError, TypeError):
        return settings.PORT


def open_browser(port: Optional[int] = None) -> None:
    p = port or get_server_port()
    url = f"http://127.0.0.1:{p}/"
    logger.info(f"Opening default browser at {url}")
    try:
        webbrowser.open(url)
    except Exception as e:
        logger.warning(f"Could not open browser automatically: {e}")


def can_restart() -> bool:
    return os.environ.get("INEW_RESTART_OWNER_PID") == str(os.getpid())


def request_restart() -> None:
    if not can_restart():
        raise RuntimeError("Bản đang chạy chưa hỗ trợ tự khởi động lại; hãy đóng rồi mở lại iNew.")
    restart_flag = settings.data_dir / ".restart_pending"
    try:
        restart_flag.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        logger.info("Restart request flag written.")
    except Exception as e:
        logger.error(f"Failed to write restart flag: {e}")
        raise
