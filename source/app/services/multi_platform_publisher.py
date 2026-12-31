PUBLISHABLE_STATUSES = ["approved", "completed"]

import os
import asyncio
import html
import logging
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
from sqlalchemy.orm import Session
from fastapi import HTTPException
import httpx

from app.config import settings
from app.database import SessionLocal
from app.models import PublishLog, PublishTarget, RawPost, RawPostStatus, AppSetting
from app.services.security_crypto import decrypt_secret
from app.services.platform_uploads import parse_access_token, upload_video, UPLOAD_URLS
from app.services.publish_platforms import get_publish_target_metadata

logger = logging.getLogger("ak_news.multi_platform_publisher")
UPLOAD_LOCK_PREFIX = "publish_upload_lock:"


def _claim_upload_lock(db: Session, post_id: int, target_id: int) -> bool:
    """Reserve one upload across processes without holding a DB transaction."""
    if db.bind.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    statement = insert(AppSetting.__table__).values(
        key=f"{UPLOAD_LOCK_PREFIX}{post_id}:{target_id}",
        value=json.dumps({"started_at": datetime.now(timezone.utc).isoformat()}),
    ).on_conflict_do_nothing(index_elements=["key"])
    result = db.execute(statement)
    db.commit()
    return result.rowcount == 1


def _release_upload_lock(db: Session, post_id: int, target_id: int) -> None:
    db.query(AppSetting).filter(AppSetting.key == f"{UPLOAD_LOCK_PREFIX}{post_id}:{target_id}").delete(synchronize_session=False)
    db.commit()


def _previous_upload_result(db: Session, post_id: int, target_id: int):
    confirmed = db.query(PublishLog).filter(PublishLog.raw_post_id == post_id, PublishLog.publish_target_id == target_id, PublishLog.status == "success").order_by(PublishLog.id.desc()).first()
    if confirmed:
        return {"ok": True, "status": "success", "message": "Bài đã được nền tảng xác nhận trước đó; không gửi trùng.", "platform_post_id": confirmed.platform_post_id or "", "published_url": confirmed.published_url or "", "log_id": confirmed.id, "already_published": True}
    pending = db.query(PublishLog).filter(PublishLog.raw_post_id == post_id, PublishLog.publish_target_id == target_id, PublishLog.status.in_(("processing", "checking", "pending", "uploading"))).order_by(PublishLog.id.desc()).first()
    if pending:
        return {"ok": False, "status": "processing", "message": "Lượt đăng trước còn đang xử lý; không gửi trùng video.", "platform_post_id": pending.platform_post_id or "", "published_url": "", "log_id": pending.id, "indeterminate": True, "already_processing": True}
    return None


def _recheck_upload_after_claim(db: Session, post_id: int, target_id: int):
    """Close the check/claim race, then release the read transaction before I/O."""
    result = _previous_upload_result(db, post_id, target_id)
    db.commit()
    return result


def _post_is_publishable(post: Optional[RawPost]) -> bool:
    return bool(
        post
        and post.deleted_at is None
        and post.status not in (RawPostStatus.DUPLICATE.value, RawPostStatus.REJECTED.value)
        and post.workflow_status in PUBLISHABLE_STATUSES
    )


def _recheck_dispatch_after_claim(db: Session, post_id: int, target_id: int, platform: str):
    """Honor a deletion, approval withdrawal or channel change before sending."""
    post = db.query(RawPost).populate_existing().filter_by(id=post_id).first()
    target = db.query(PublishTarget).populate_existing().filter_by(id=target_id).first()
    message = None
    if not _post_is_publishable(post):
        message = "Bài viết đã bị xóa, từ chối hoặc chưa được duyệt; không xuất bản."
    elif target is None or not target.is_active or (target.platform or "").strip().lower() != platform:
        message = "Kênh đã tắt hoặc thay đổi; tải lại cấu hình trước khi xuất bản."
    else:
        try:
            config = json.loads(target.extra_config or "{}")
        except (TypeError, ValueError):
            config = None
        if not isinstance(config, dict) or config.get("publish_mode", "automatic") != "automatic":
            message = "Cấu hình kênh đã thay đổi; tải lại trước khi xuất bản."
    db.commit()
    return {"ok": False, "status": "failed", "message": message} if message else None


def _clip(text: str, limit: int = 1000) -> str:
    t = text.strip()
    if len(t) <= limit:
        return t
    return t[:limit].rstrip() + "…"


def build_telegram_caption(post: RawPost, target: PublishTarget, script_data: Optional[Dict[str, Any]] = None) -> str:
    hook = (script_data or {}).get("hook_title") or post.title or "BẢN TIN 24H"
    voiceover = (script_data or {}).get("voiceover") or post.cleaned_text or post.raw_text or ""
    source_title = getattr(post.source, "title", "") or "Báo Chính Thống"
    source_url = post.original_url or ""

    lines = [
        f"🔴 <b>{html.escape(hook)}</b>\n",
        f"{html.escape(_clip(voiceover, 600))}\n"
    ]
    if source_url:
        lines.append(f"🌐 <i>Nguồn tin: <a href=\"{html.escape(source_url, quote=True)}\">{html.escape(source_title)}</a></i>")
    else:
        lines.append(f"🌐 <i>Nguồn tin: {html.escape(source_title)}</i>")

    hashtags = (script_data or {}).get("hashtags") or "#TinNong #ThoiSu #iNew"
    lines.append(f"\n{html.escape(str(hashtags))}")
    return "\n".join(lines)


async def publish_video_to_telegram(post: RawPost, target: PublishTarget, video_abs_path: str, script_data: Optional[Dict[str, Any]] = None, db: Optional[Session] = None) -> Tuple[bool, str]:
    token = decrypt_secret(target.access_token) if target.access_token else settings.TELEGRAM_BOT_TOKEN
    if not token:
        msg = "Chưa cấu hình TELEGRAM_BOT_TOKEN cho kênh này."
        if db:
            db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=msg))
            db.commit()
        return False, msg

    chat_id = target.target_id
    if not chat_id:
        msg = "Chưa cấu hình target_id (Chat ID / @channel)."
        if db:
            db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=msg))
            db.commit()
        return False, msg

    target_chat: Any = chat_id
    if isinstance(chat_id, str) and not chat_id.startswith("@"):
        try:
            target_chat = int(chat_id)
        except ValueError:
            target_chat = chat_id

    caption = build_telegram_caption(post, target, script_data)
    external_succeeded = False
    try:
        from aiogram import Bot
        from aiogram.types import FSInputFile
        bot = Bot(token=token)
        try:
            video_file = FSInputFile(video_abs_path)
            sent = await bot.send_video(
                chat_id=target_chat,
                video=video_file,
                caption=caption,
                parse_mode="HTML",
                supports_streaming=True
            )
            external_succeeded = True
            msg_id = str(sent.message_id)
            sent_chat = getattr(sent, "chat", None)
            username = getattr(sent_chat, "username", None)
            if isinstance(username, str) and username.strip():
                username = username.strip().lstrip("@")
                pub_url = f"https://t.me/{username}/{msg_id}"
            elif str(chat_id).startswith("@"):
                pub_url = f"https://t.me/{str(chat_id)[1:]}/{msg_id}"
            elif str(chat_id).startswith("-100"):
                pub_url = f"https://t.me/c/{str(chat_id)[4:]}/{msg_id}"
            else:
                pub_url = ""
            if db:
                db.add(PublishLog(
                    raw_post_id=post.id,
                    publish_target_id=target.id,
                    status="success",
                    platform_post_id=msg_id,
                    published_url=pub_url
                ))
                db.commit()
            return True, pub_url
        finally:
            await bot.session.close()
    except Exception as e:
        logger.error("Telegram publication error: %s", type(e).__name__)
        is_indeterminate = external_succeeded
        if not is_indeterminate:
            try:
                from aiogram.exceptions import TelegramNetworkError, TelegramServerError
                is_indeterminate = isinstance(e, (TelegramNetworkError, TelegramServerError))
            except ImportError:
                is_indeterminate = True
        prefix = "Lỗi kết nối Telegram" if is_indeterminate else "Lỗi gửi Telegram"
        err_msg = f"{prefix}: kiểm tra cấu hình kênh, quyền bot và trạng thái trên Telegram trước khi gửi lại."
        if db:
            try:
                db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=err_msg))
                db.commit()
            except Exception:
                db.rollback()
                logger.error("Could not record Telegram publication failure")
        return False, err_msg


async def publish_video_to_facebook(post: RawPost, target: PublishTarget, video_abs_path: str, script_data: Optional[Dict[str, Any]] = None, db: Optional[Session] = None) -> Tuple[bool, str]:
    try:
        token, _ = parse_access_token(decrypt_secret(target.access_token) if target.access_token else "")
    except ValueError:
        message = "Thông tin OAuth Facebook không hợp lệ."
        if db:
            db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=message))
            db.commit()
        return False, message
    page_id = (target.target_id or "").strip()
    if not token or not page_id or not page_id.isdigit():
        msg = "Thiếu Page ID hoặc Page Access Token cho Facebook."
        if db:
            db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=msg))
            db.commit()
        return False, msg

    hook = (script_data or {}).get("hook_title") or post.title or "BẢN TIN 24H"
    description = f"{hook}\n\nNguồn: {getattr(post.source, 'title', 'Báo chính thống')}\n#iNew"
    # v19 expired in May 2026. v25 remains supported until July 2028.
    url = f"https://graph-video.facebook.com/v25.0/{page_id}/videos"

    external_succeeded = False
    response_status = None
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            with open(video_abs_path, "rb") as vf:
                files = {"source": (Path(video_abs_path).name, vf, "video/mp4")}
                data = {"description": description, "access_token": token}
                res = await client.post(url, data=data, files=files)
            response_status = res.status_code

            if res.status_code in (200, 201):
                external_succeeded = True
                fb_res = res.json()
                video_id = fb_res.get("id", "")
                if not isinstance(video_id, str) or not video_id:
                    raise ValueError("Facebook did not confirm a video ID")
                post_url = f"https://facebook.com/{video_id}"
                if db:
                    db.add(PublishLog(
                        raw_post_id=post.id,
                        publish_target_id=target.id,
                        status="success",
                        platform_post_id=video_id,
                        published_url=post_url
                    ))
                    db.commit()
                return True, post_url
            else:
                prefix = "Lỗi kết nối Facebook" if res.status_code >= 500 else "Lỗi Facebook API"
                err = f"{prefix}: HTTP {res.status_code}; kiểm tra Page ID, quyền đăng và Page Access Token."
                if db:
                    db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=err))
                    db.commit()
                return False, err
    except Exception as e:
        logger.error("Facebook publication error: %s", type(e).__name__)
        is_indeterminate = (
            external_succeeded
            or isinstance(e, httpx.RequestError)
            or (response_status is not None and response_status >= 500)
        )
        prefix = "Lỗi kết nối Facebook" if is_indeterminate else "Lỗi Facebook"
        err = f"{prefix}: chưa xác nhận kết quả, kiểm tra nội dung trên Fanpage trước khi gửi lại."
        if db:
            try:
                db.add(PublishLog(raw_post_id=post.id, publish_target_id=target.id, status="failed", error_message=err))
                db.commit()
            except Exception:
                db.rollback()
                logger.error("Could not record Facebook publication failure")
        return False, err


async def dispatch_video_to_targets(
    post_id: int,
    target_ids: List[int],
    video_rel_path: Optional[str] = None,
    script_data: Optional[Dict[str, Any]] = None,
    video_path: Optional[Any] = None,
    *args,
    reviewed_intent=None,
    **kwargs
) -> List[Dict[str, Any]]:
    db = SessionLocal()
    results = []
    try:
        data_root = Path(settings.DATA_ROOT_PATH or settings.data_dir)
        rel_str = str(video_path or video_rel_path or "")
        video_abs = data_root / rel_str
        if not video_abs.is_file():
            alternate = Path(rel_str)
            if alternate.is_file():
                video_abs = alternate
            else:
                return [{"ok": False, "status": "failed", "message": "Không tìm thấy file video.", "error": "Không tìm thấy file video."}]
        post = db.query(RawPost).filter_by(id=post_id).first()
        if not post:
            return [{"ok": False, "status": "failed", "message": "Không tìm thấy bài viết.", "error": "Không tìm thấy bài viết."}]
        if not _post_is_publishable(post):
            return [{"ok": False, "status": "failed", "message": "Bài viết đã bị xóa, từ chối hoặc chưa được duyệt; không xuất bản."}]
        if not target_ids:
            return [{"ok": False, "status": "failed", "message": "Chưa chọn kênh xuất bản."}]
        selected_ids = list(dict.fromkeys(target_ids))
        for target_id in selected_ids:
            target = db.query(PublishTarget).populate_existing().filter_by(id=target_id).first()
            post = db.query(RawPost).populate_existing().filter_by(id=post_id).first()
            if not _post_is_publishable(post):
                results.append({"target_id": target_id, "ok": False, "status": "failed", "message": "Bài viết đã bị xóa, từ chối hoặc chưa được duyệt; không xuất bản."})
                continue
            if not target or not target.is_active:
                results.append({"target_id": target_id, "ok": False, "status": "failed", "message": "Kênh không tồn tại hoặc đang tắt."})
                continue
            platform = (target.platform or "").strip().lower()
            from app.services.social_oauth import refresh_if_needed, ConnectError
            try:
                await refresh_if_needed(db, target)
            except (ConnectError, ValueError, httpx.HTTPError, TypeError, AttributeError):
                results.append({"target_id": target_id, "ok": False, "status": "failed",
                                "message": "Không gia hạn được quyền. Hãy kết nối lại tài khoản."})
                continue
            lock_acquired = False
            api_logged = False
            locally_blocked = False
            try:
                if platform not in {"telegram", "facebook", *UPLOAD_URLS}:
                    result = {"ok": False, "status": "failed", "message": "Nền tảng chưa được hỗ trợ."}
                else:
                    try:
                        config = json.loads(target.extra_config or "{}")
                    except (ValueError, TypeError):
                        config = None
                    if not isinstance(config, dict):
                        result = {"ok": False, "status": "failed", "message": "Cấu hình kênh không hợp lệ; sửa và lưu lại kênh."}
                    else:
                        configured_mode = config.get("publish_mode", "automatic")
                        if configured_mode not in ("automatic", "manual"):
                            result = {"ok": False, "status": "failed", "message": "Chế độ xuất bản không hợp lệ; sửa và lưu lại kênh."}
                        elif get_publish_target_metadata(target)["publish_mode"] == "manual":
                            if reviewed_intent is not None:
                                from app.services.publication_review import validate_dispatch_intent
                                db.commit()
                                post, target, video_abs, script_data = await asyncio.to_thread(
                                    validate_dispatch_intent, reviewed_intent, post_id, target_id, video_abs)
                            result = {"ok": False, "status": "manual_ready", "message": "Kênh đang ở chế độ thủ công; tải gói video để đăng.", "upload_url": UPLOAD_URLS.get(platform, "https://web.telegram.org/" if platform == "telegram" else "https://business.facebook.com/")}
                        elif (previous := _previous_upload_result(db, post.id, target.id)) is not None:
                            result = previous
                        elif not (lock_acquired := _claim_upload_lock(db, post.id, target.id)):
                            result = _previous_upload_result(db, post.id, target.id) or {"ok": False, "status": "processing", "message": "Một lượt đăng đã được giữ chỗ; kiểm tra kết quả trước khi gửi lại.", "indeterminate": True, "already_processing": True}
                        elif (previous_after_claim := _recheck_upload_after_claim(db, post.id, target.id)) is not None:
                            result = previous_after_claim
                        elif (blocked := _recheck_dispatch_after_claim(db, post_id, target_id, platform)) is not None:
                            result = blocked
                            locally_blocked = True
                        else:
                            if reviewed_intent is not None:
                                from app.services.publication_review import validate_dispatch_intent
                                db.commit()
                                post, target, video_abs, script_data = await asyncio.to_thread(
                                    validate_dispatch_intent, reviewed_intent, post_id, target_id, video_abs)
                            if platform == "telegram":
                                ok, message = await publish_video_to_telegram(post, target, str(video_abs), script_data, db)
                                api_logged = True
                                result = {"ok": ok, "status": "success" if ok else "failed", "message": message, "published_url": message if ok else "", "indeterminate": not ok and message.startswith("Lỗi kết nối Telegram:")}
                            elif platform == "facebook":
                                ok, message = await publish_video_to_facebook(post, target, str(video_abs), script_data, db)
                                api_logged = True
                                result = {"ok": ok, "status": "success" if ok else "failed", "message": message, "published_url": message if ok else "", "indeterminate": not ok and message.startswith("Lỗi kết nối Facebook:")}
                            else:
                                raw_options = (script_data or {}).get("platform_options", {})
                                per_post = raw_options.get(str(target.id), {}) if isinstance(raw_options, dict) else {}
                                per_post = per_post if isinstance(per_post, dict) else {}
                                title = str((script_data or {}).get("hook_title") or post.title or "iNew")
                                description = str((script_data or {}).get("voiceover") or post.cleaned_text or post.raw_text or "")
                                result = await upload_video(platform, decrypt_secret(target.access_token) if target.access_token else "", target.target_id, video_abs, title, description, options=per_post)
                result.update({"platform": platform, "target_id": target_id})
                if result["status"] == "manual_ready":
                    result["package_url"] = f"/api/posts/{post_id}/publish-package/{target_id}"
                    result["published_url"] = ""
                # Legacy Telegram/Facebook helpers already persist their API result.
                if not api_logged and not locally_blocked and not result.get("log_id") and not result.get("already_processing"):
                    resume_state = result.pop("resume_state", None)
                    stored_message = result.get("message") if result["status"] != "success" else None
                    if resume_state:
                        stored_message = json.dumps({"message": result.get("message", ""), "resume_state": resume_state}, ensure_ascii=False)
                    log = PublishLog(raw_post_id=post_id, publish_target_id=target_id,
                                     status=result["status"], platform_post_id=result.get("platform_post_id") or None,
                                     published_url=result.get("published_url") or None,
                                     error_message=stored_message)
                    db.add(log)
                    db.commit()
                    db.refresh(log)
                    result["log_id"] = log.id
                if lock_acquired and (result["status"] in ("success", "manual_ready") or (result["status"] == "failed" and not result.get("indeterminate"))):
                    _release_upload_lock(db, post_id, target_id)
                results.append(result)
            except HTTPException as exc:
                # Local review invalidation has no uncertain external outcome.
                # Do not write a publish log for content that was never sent.
                db.rollback()
                if lock_acquired:
                    _release_upload_lock(db, post_id, target_id)
                results.append({"platform": platform, "target_id": target_id, "ok": False,
                                "status": "failed", "review_changed": True,
                                "message": str(exc.detail), "indeterminate": False})
            except Exception as exc:
                db.rollback()
                logger.error("Publication failed for platform %s, target %s: %s", platform, target_id, type(exc).__name__)
                message = "Chưa xác nhận kết quả xuất bản; kiểm tra nội dung trên nền tảng trước khi gửi lại."
                try:
                    log = PublishLog(raw_post_id=post_id, publish_target_id=target_id, status="failed", error_message=message)
                    db.add(log)
                    db.commit()
                except Exception:
                    db.rollback()
                results.append({"platform": platform, "target_id": target_id, "ok": False, "status": "failed", "message": message, "indeterminate": True})
    finally:
        db.close()
    return results
