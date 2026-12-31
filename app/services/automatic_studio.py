"""Run the same Studio timeline and export as the interactive 1-Click button."""
import asyncio
import logging
import os
import time
from urllib.parse import urlsplit

from app.database import SessionLocal
from app.models import User
from app.services import one_click_video as flow
from app.services.one_click_recovery import safe_error

logger = logging.getLogger(__name__)


def export_in_studio(run):
    from playwright.sync_api import sync_playwright
    from app.web.auth import create_session_token
    from app.services.desktop import get_server_port

    port = int(os.environ.get("INEW_BOUND_PORT") or get_server_port())
    origin = f"http://127.0.0.1:{port}"
    with SessionLocal() as db:
        owner = db.get(User, run["user_id"])
        if not owner or not owner.is_active or owner.role_slug != "admin":
            raise ValueError("Tài khoản bật tự động không còn quyền quản trị")
        token = create_session_token(owner.id, ttl_seconds=600, password_hash=owner.password_hash)

    def local_only(route):
        url = urlsplit(route.request.url)
        if (url.scheme, url.netloc) != ("http", f"127.0.0.1:{port}"):
            return route.abort()
        if route.request.method != "GET" and url.path not in (
            f"/api/one-click/{run['id']}/applied", f"/api/one-click/{run['id']}/render",
            "/api/studio/project", "/api/video-editor/project",
        ):
            return route.abort()
        route.continue_()

    with sync_playwright() as driver:
        for channel in ("chrome", "msedge", None):
            try:
                browser = driver.chromium.launch(channel=channel, headless=True)
                break
            except Exception:
                if channel is None:
                    raise RuntimeError("Cần Chrome hoặc Edge để tự động xuất Studio")
        try:
            page = browser.new_page(service_workers="block")
            page.context.add_cookies([{"name": "inew_session", "value": token, "url": origin,
                                       "httpOnly": True, "sameSite": "Strict"}])
            page.route("**/*", local_only)
            page.goto(f"{origin}/editor/video?post_id={run['post_id']}&run={run['id']}",
                      wait_until="domcontentloaded", timeout=60000)
            if urlsplit(page.url).path != "/editor/video":
                raise ValueError("Không mở được Studio cho tài khoản đã bật tự động")
            started = time.monotonic()
            deadline = started + 3600
            store = flow.RunStore()
            while time.monotonic() < deadline:
                page.wait_for_timeout(1000)
                current = store.read(run["id"], run["user_id"])
                if current["status"] == "done":
                    return current["result"]
                if current["status"] in ("cancelled", "failed", "interrupted"):
                    raise ValueError(current.get("error") or current["status"])
                if current["status"] == "prepared" and time.monotonic() - started > 180:
                    raise TimeoutError("Studio chưa bắt đầu xuất sau 3 phút")
                if page.locator("#render-error").is_visible() and page.locator("#render-error").inner_text().strip():
                    raise ValueError(page.locator("#render-error").inner_text()[:500])
            raise TimeoutError("Studio chưa xuất xong sau 60 phút")
        finally:
            browser.close()


async def produce(post_id):
    from app.services.auto_video_service import _get, _auto_video_budget_available, _set
    from app.web.routes.one_click import StartRequest, start_run
    from app.services.auto_publish_service import request_auto_publish_cycle
    from datetime import datetime, timezone
    try:
        with SessionLocal() as db:
            if not _auto_video_budget_available(db):
                return {"ok": False, "cancelled": True}
            uid = int(_get(db, "one_click_automation_user") or 0)
            user = db.get(User, uid)
            if not user or not user.is_active or user.role_slug != "admin":
                raise ValueError("Hãy tắt và bật lại tự động bằng tài khoản quản trị")
            req = StartRequest(post_id=post_id, options=flow.preferences(db, uid))
            started = await start_run(req, user, db, automatic=True)
            run_id = started["run_id"]
            task = flow.TASKS[run_id][1]
        await task
        run = flow.RunStore().read(run_id, uid)
        if run["status"] != "prepared":
            raise ValueError(run.get("error") or run["status"])
        result = await asyncio.to_thread(export_in_studio, run)
        request_auto_publish_cycle()
        return result
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        error = "Đã hủy lượt tạo video"
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        error = "; ".join(detail.get("errors", [])) if isinstance(detail, dict) else safe_error(exc)
    with SessionLocal() as db:
        _set(db, f"auto_video_retry:{post_id}", datetime.now(timezone.utc).isoformat())
        _set(db, "auto_video_last_error", f"Bài #{post_id}: {error[:400]}")
    return {"ok": False, "error": error}
