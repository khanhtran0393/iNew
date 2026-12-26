import logging
import os
import time
import asyncio
from datetime import datetime, timezone
from urllib.parse import urlsplit
from typing import Dict, Any, Optional
import httpx
from packaging.version import InvalidVersion, Version

from app.config import settings

logger = logging.getLogger("ak_news.updates")

# Cache to prevent frequent API calls
_CACHED_RESULT: Optional[Dict[str, Any]] = None
_CHECKED_MONOTONIC = 0.0
CACHE_SECONDS = 12 * 60 * 60


def _empty_result() -> Dict[str, Any]:
    enabled = os.environ.get("UPDATE_CHECK_ENABLED", "true").lower() not in ("0", "false", "off")
    return {
        "enabled": enabled, "available": False, "has_update": False,
        "current": settings.VERSION, "current_version": settings.VERSION,
        "latest": settings.VERSION, "latest_version": settings.VERSION,
        "download_url": "", "url": "", "notes": "", "release_notes": "",
        "published_at": "", "checked_at": None, "error": None,
    }


def _parse_version(value: str) -> Version:
    """Keep release components, prerelease ordering and trailing-zero equality."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidVersion("Version must be a nonempty string")
    return Version(value.strip())


async def check_for_updates(force: bool = False) -> Dict[str, Any]:
    global _CACHED_RESULT, _CHECKED_MONOTONIC
    if not force and _CACHED_RESULT is not None and time.monotonic() - _CHECKED_MONOTONIC < CACHE_SECONDS:
        return dict(_CACHED_RESULT)

    current_v = settings.VERSION

    res = _empty_result()
    if not res["enabled"]:
        return res

    default_update_url = f"https://api.github.com/repos/{getattr(settings, 'UPDATE_REPO', 'dienmoc86/iNew-releases')}/releases/latest"
    update_url = os.environ.get("UPDATE_CHECK_URL") or getattr(settings, "UPDATE_CHECK_URL", default_update_url)
    res["checked_at"] = datetime.now(timezone.utc).isoformat()
    try:
        current_version = _parse_version(current_v)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(
                update_url,
                headers={"User-Agent": f"iNew-Desktop/{current_v}"}
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Máy chủ cập nhật trả HTTP {resp.status_code}.")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("Máy chủ cập nhật trả dữ liệu phiên bản không hợp lệ.")
            latest_version = _parse_version(data.get("tag_name"))
            tag = str(latest_version)
            res["latest"] = res["latest_version"] = tag
            res["url"] = data.get("html_url", "")
            res["notes"] = res["release_notes"] = data.get("body", "") or ""
            res["published_at"] = data.get("published_at", "") or ""
            if latest_version > current_version:
                res["available"] = res["has_update"] = True
                for asset in data.get("assets", []):
                    if isinstance(asset, dict) and str(asset.get("name", "")).lower().endswith((".exe", ".zip")):
                        res["download_url"] = asset.get("browser_download_url", "")
                        break
                if not res["download_url"]:
                    res["download_url"] = res["url"]
            for field in ("download_url", "url"):
                if urlsplit(str(res[field] or "")).scheme not in ("http", "https"):
                    res[field] = ""
    except InvalidVersion:
        res["error"] = "Thông tin phiên bản hiện tại hoặc phiên bản từ máy chủ cập nhật không hợp lệ."
        res["available"] = res["has_update"] = False
        logger.warning("Update check rejected invalid version metadata.")
    except Exception as e:
        res["error"] = str(e) if isinstance(e, RuntimeError) else "Không kết nối được máy chủ cập nhật hoặc dữ liệu phản hồi không hợp lệ."
        logger.warning("Update check failed (%s).", type(e).__name__)

    _CACHED_RESULT = res
    _CHECKED_MONOTONIC = time.monotonic()
    return dict(res)


def get_cached_update_info() -> Dict[str, Any]:
    if _CACHED_RESULT is not None:
        return dict(_CACHED_RESULT)
    return _empty_result()


async def update_worker_loop(interval_seconds: float = CACHE_SECONDS) -> None:
    """Check release metadata periodically; never download or install assets."""
    while True:
        try:
            await check_for_updates()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Automatic update metadata check failed")
        await asyncio.sleep(interval_seconds)
