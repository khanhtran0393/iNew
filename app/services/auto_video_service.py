import asyncio
import logging
import json
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Any
from sqlalchemy import exists, delete, insert, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import AppSetting, GeneratedVideo, RawPost, RawPostStatus, WorkflowStatus
from app.services.video_remixer import execute_smart_video_remix

logger = logging.getLogger("ak_news.auto_video")
_render_semaphore = asyncio.Semaphore(1)
_cycle_lock = asyncio.Lock()
_wake_guard = threading.Lock()
_wake_event = None
_wake_loop = None
_wake_pending = False
_CLAIM_PREFIX = "auto_video_claim:"
_CLAIM_LEASE = timedelta(hours=6)
_GLOBAL_RENDER_LEASE_KEY = "auto_video_render_lease"
_GLOBAL_RENDER_LEASE_DURATION = timedelta(hours=6)


def request_auto_video_cycle() -> None:
    """Wake the scheduler after a setting change, including calls from sync routes."""
    global _wake_pending
    with _wake_guard:
        event, loop = _wake_event, _wake_loop
        if event is None or loop is None or loop.is_closed():
            _wake_pending = True
            return
        loop.call_soon_threadsafe(event.set)


def set_auto_video_enabled(db: Session, enabled: bool, *, user_id=None, publish=False) -> None:
    """Change only the enabled flag, preserving the user's saved limits and filters."""
    if enabled and user_id:
        _set(db, "one_click_automation_user", str(user_id))
    _set(db, "auto_publish_enabled" if publish else "auto_video_enabled", "true" if enabled else "false")
    request_auto_video_cycle()


def automation_enabled(db):
    return any(_get(db, key).lower() == "true" for key in ("auto_video_enabled", "auto_publish_enabled"))


def _claim_timestamp(value: str) -> Optional[datetime]:
    try:
        parsed = json.loads(value)
        raw = parsed.get("claimed_at") if isinstance(parsed, dict) else value
        stamp = datetime.fromisoformat(raw)
        return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
    except (TypeError, ValueError):
        return None


def _fresh_auto_video_claims(db: Session) -> List[int]:
    cutoff = _utcnow() - _CLAIM_LEASE
    blocked = []
    rows = db.query(AppSetting).filter(AppSetting.key.like(f"{_CLAIM_PREFIX}%")).all()
    for row in rows:
        stamp = _claim_timestamp(row.value or "")
        if stamp is None or stamp < cutoff:
            continue
        try:
            blocked.append(int(row.key[len(_CLAIM_PREFIX):]))
        except ValueError:
            continue
    return blocked


def _auto_video_budget_available(db: Session) -> bool:
    cfg = get_auto_video_config(db)
    if not automation_enabled(db) or cfg["max_per_hour"] <= 0:
        return False
    one_hour_ago = _utcnow() - timedelta(hours=1)
    count = db.query(GeneratedVideo).filter(
        GeneratedVideo.mode.in_(("auto", "one_click_auto")),
        GeneratedVideo.created_at >= one_hour_ago,
    ).count()
    return count < cfg["max_per_hour"]


def _claim_auto_video_post_once(post_id: int) -> Optional[str]:
    now = _utcnow()
    key = f"{_CLAIM_PREFIX}{post_id}"
    lease_value = json.dumps({"claimed_at": now.isoformat(), "token": uuid.uuid4().hex})
    with SessionLocal() as db:
        if not _auto_video_budget_available(db):
            return None
        post = db.query(RawPost).filter_by(id=post_id).first()
        if (
            not post
            or post.deleted_at is not None
            or post.status in (RawPostStatus.DUPLICATE.value, RawPostStatus.REJECTED.value)
            or post.workflow_status == WorkflowStatus.REJECTED.value
            or post.workflow_status in ("skipped", "archived") or post.status == "archived"
            or (get_auto_video_config(db)["only_with_media"] and not post.has_media)
            or db.query(GeneratedVideo.id).filter_by(raw_post_id=post_id).first()
        ):
            return None

        current = db.query(AppSetting).filter_by(key=key).first()
        if current is not None:
            previous_value = current.value
            stamp = _claim_timestamp(previous_value or "")
            if stamp is not None and now - stamp < _CLAIM_LEASE:
                return None
            result = db.execute(
                update(AppSetting)
                .where(AppSetting.key == key, AppSetting.value == previous_value)
                .values(value=lease_value)
            )
            if result.rowcount != 1:
                db.rollback()
                return None
        else:
            try:
                result = db.execute(insert(AppSetting).values(key=key, value=lease_value))
                if result.rowcount != 1:
                    db.rollback()
                    return None
            except IntegrityError:
                db.rollback()
                return None
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None
        return lease_value


def _claim_auto_video_post(post_id: int) -> Optional[str]:
    """Acquire a durable per-post lease so separate app processes cannot render twice."""
    for attempt in range(3):
        try:
            return _claim_auto_video_post_once(post_id)
        except OperationalError:
            if attempt == 2:
                logger.exception("Could not acquire auto-video claim for post #%s", post_id)
                return None
            time.sleep(0.05 * (attempt + 1))
    return None


def _release_auto_video_claim(post_id: int, lease_value: str) -> None:
    """Release only this render's lease; never delete a newer process's claim."""
    with SessionLocal() as db:
        db.execute(delete(AppSetting).where(
            AppSetting.key == f"{_CLAIM_PREFIX}{post_id}",
            AppSetting.value == lease_value,
        ))
        db.commit()


def _claim_global_auto_video_render_once() -> Optional[str]:
    """Acquire the single durable scheduler-render slot shared by app processes."""
    now = _utcnow()
    lease_value = json.dumps({"claimed_at": now.isoformat(), "token": uuid.uuid4().hex})
    with SessionLocal() as db:
        if not _auto_video_budget_available(db):
            return None
        current = db.query(AppSetting).filter_by(key=_GLOBAL_RENDER_LEASE_KEY).first()
        if current is not None:
            previous_value = current.value
            stamp = _claim_timestamp(previous_value or "")
            if stamp is not None and now - stamp < _GLOBAL_RENDER_LEASE_DURATION:
                return None
            result = db.execute(
                update(AppSetting)
                .where(AppSetting.key == _GLOBAL_RENDER_LEASE_KEY, AppSetting.value == previous_value)
                .values(value=lease_value)
            )
            if result.rowcount != 1:
                db.rollback()
                return None
        else:
            try:
                result = db.execute(insert(AppSetting).values(key=_GLOBAL_RENDER_LEASE_KEY, value=lease_value))
                if result.rowcount != 1:
                    db.rollback()
                    return None
            except IntegrityError:
                db.rollback()
                return None
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None
        return lease_value


def _claim_global_auto_video_render() -> Optional[str]:
    """Retry transient SQLite write contention; a competing lease defers this tick."""
    for attempt in range(3):
        try:
            return _claim_global_auto_video_render_once()
        except OperationalError:
            if attempt == 2:
                logger.exception("Could not acquire global auto-video render lease")
                return None
            time.sleep(0.05 * (attempt + 1))
    return None


def _release_global_auto_video_render(lease_value: str) -> None:
    """Release the global scheduler slot only if this process still owns it."""
    with SessionLocal() as db:
        db.execute(delete(AppSetting).where(
            AppSetting.key == _GLOBAL_RENDER_LEASE_KEY,
            AppSetting.value == lease_value,
        ))
        db.commit()


def recover_pending_video_jobs() -> int:
    """Release jobs left in progress by a stopped application."""
    from app.services import job_registry
    with SessionLocal() as db:
        rows = db.query(GeneratedVideo).filter(
            GeneratedVideo.status.in_(["pending", "queued", "processing", "running"])
        ).all()
        count = 0
        for row in rows:
            if not job_registry.interrupted(job_registry.job_key("video", row.id)):
                continue
            row.status = "interrupted"
            row.error_message = "Tiến trình bị gián đoạn do khởi động lại hệ thống. Có thể tạo lại video."
            count += 1
        db.commit()
        return count

DEFAULTS = {
    "auto_video_enabled": "false",
    "auto_video_only_with_media": "false",
    "auto_video_max_per_hour": "60"
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _get(db: Session, key: str) -> str:
    row = db.query(AppSetting).filter_by(key=key).first()
    if row and row.value is not None:
        return row.value
    return DEFAULTS.get(key, "")


def _set(db: Session, key: str, value: str) -> None:
    try:
        row = db.query(AppSetting).filter_by(key=key).first()
        if not row:
            row = AppSetting(key=key, value=value)
            db.add(row)
        else:
            row.value = value
        db.commit()
    except Exception:
        db.rollback()
        raise


def get_auto_video_config(db: Session) -> Dict[str, Any]:
    return {
        "enabled": _get(db, "auto_video_enabled").lower() == "true",
        "only_with_media": _get(db, "auto_video_only_with_media").lower() == "true",
        "max_per_hour": max(0, min(1000, int(_get(db, "auto_video_max_per_hour") or 60)))
    }


def set_auto_video_config(db: Session, enabled: bool, only_with_media: bool, max_per_hour: int, *, user_id=None) -> None:
    _set(db, "auto_video_only_with_media", "true" if only_with_media else "false")
    _set(db, "auto_video_max_per_hour", str(max(0, min(1000, max_per_hour))))
    set_auto_video_enabled(db, enabled, user_id=user_id)


def pick_auto_video_candidates(db: Session, only_with_media: bool = True, limit: int = 5) -> List[int]:
    q = db.query(RawPost.id).filter(
        ~exists().where(GeneratedVideo.raw_post_id == RawPost.id),
        RawPost.workflow_status.notin_(("archived", "skipped")),
        RawPost.status != "archived",
        RawPost.status != RawPostStatus.DUPLICATE,
        RawPost.status != RawPostStatus.REJECTED,
        RawPost.workflow_status != WorkflowStatus.REJECTED,
        RawPost.deleted_at.is_(None)
    )
    claimed = _fresh_auto_video_claims(db)
    for row in db.query(AppSetting).filter(AppSetting.key.startswith("auto_video_retry:")):
        try:
            if datetime.fromisoformat(row.value).timestamp() > time.time() - 3600:
                claimed.append(int(row.key.split(":")[-1]))
        except (TypeError, ValueError):
            continue
    if claimed:
        q = q.filter(RawPost.id.notin_(claimed))
    if only_with_media:
        q = q.filter(RawPost.has_media.is_(True))

    q = q.order_by(RawPost.created_at.desc(), RawPost.id.desc()).limit(limit)
    return [r[0] for r in q.all()]


async def create_video_for_post(
    post_id: int,
    mode: str = "manual",
    language: str = "vi",
    require_auto_enabled: bool = False,
) -> Dict[str, Any]:
    async with _render_semaphore:
        db = SessionLocal()
        try:
            if require_auto_enabled and not _auto_video_budget_available(db):
                return {"ok": False, "success": False, "cancelled": True, "error": "Tự tạo video nháp đã được tắt."}
            post = db.query(RawPost).filter_by(id=post_id).first()
            if not post:
                return {"ok": False, "success": False, "error": "Không tìm thấy bài viết"}

            record = GeneratedVideo(raw_post_id=post_id, status="processing", mode=mode)
            db.add(record)
            db.commit()
            db.refresh(record)
            record_id = record.id
            owner_user_id = post.assigned_to
        except Exception as e:
            db.rollback()
            logger.error(f"Error creating GeneratedVideo record for post #{post_id}: {e}")
            return {"ok": False, "success": False, "error": str(e)}
        finally:
            db.close()

        from app.services import job_registry
        from app.services.tasks import spawn
        registry_key = job_registry.register("video", record_id, owner_user_id, post_id, "Tạo video", "processing")

        async def render_work():
            nonlocal language
            try:
                voice_key = None
                if mode == "auto":
                    db = SessionLocal()
                    try:
                        # Voice Studio owns this preference; retain the existing language
                        # fallback when a custom voice is not part of the language catalog.
                        from app.services.voice_studio import get_default_video_voice
                        from app.services.video_languages import language_of_voice
                        voice_key = get_default_video_voice(db)
                        language = language_of_voice(voice_key.removeprefix("edge:"))
                    finally:
                        db.close()
                res = await execute_smart_video_remix(
                    post_id=post_id,
                    language=language,
                    voice_key=voice_key,
                    record_id=record_id,
                )
                db = SessionLocal()
                try:
                    rec = db.query(GeneratedVideo).filter_by(id=record_id).first()
                    if rec:
                        if res.get("ok"):
                            rec.status = "ready"
                            rec.file_path = res.get("video_rel") or ""
                            rec.hook_title = res.get("hook_title") or ""
                            rec.duration_seconds = res.get("duration_seconds") or 0.0
                            rec.error_message = None
                            if res.get("script"):
                                rec.script_json = json.dumps(res["script"], ensure_ascii=False)
                        else:
                            rec.status = "failed"
                            rec.error_message = res.get("error") or "Lỗi tạo video"
                        db.commit()
                except Exception as e_db:
                    db.rollback()
                    logger.error(f"Error updating video status for post #{post_id}: {e_db}")
                finally:
                    db.close()
                return res
            except asyncio.CancelledError:
                with SessionLocal() as state_db:
                    rec = state_db.query(GeneratedVideo).filter_by(id=record_id).first()
                    if rec:
                        state = job_registry.get(registry_key)
                        rec.status = "cancelled" if state and state["cancel_requested"] else "interrupted"
                        rec.error_message = "Tác vụ đã dừng; đầu ra hoàn tất được giữ lại"
                        state_db.commit()
                raise
            except Exception as e:
                logger.exception(f"Video render crashed for post #{post_id}: {e}")
                db = SessionLocal()
                try:
                    rec = db.query(GeneratedVideo).filter_by(id=record_id).first()
                    if rec:
                        rec.status = "failed"
                        rec.error_message = f"Lỗi tạo video: {e}"
                        db.commit()
                except Exception as e_db:
                    db.rollback()
                    logger.error(f"Error setting failed status for post #{post_id}: {e_db}")
                finally:
                    db.close()
                return {"success": False, "error": str(e)}

            finally:
                with SessionLocal() as state_db:
                    final = state_db.query(GeneratedVideo).filter_by(id=record_id).first()
                    if final:
                        job_registry.observe(registry_key, status=final.status, error=final.error_message, output_path=final.file_path)

        worker = spawn(render_work(), job_key=registry_key)
        return await worker


async def run_auto_video_cycle(db: Optional[Session] = None) -> None:
    """Render one eligible draft at a time and recheck ON/OFF and budget between jobs."""
    async with _cycle_lock:
        while True:
            owns_db = db is None
            active_db = db or SessionLocal()
            try:
                if not owns_db:
                    active_db.expire_all()
                cfg = get_auto_video_config(active_db)
                if not automation_enabled(active_db):
                    return
                if not _auto_video_budget_available(active_db):
                    return
                candidates = pick_auto_video_candidates(
                    active_db,
                    only_with_media=cfg["only_with_media"],
                    limit=1,
                )
                pid = candidates[0] if candidates else None
            except Exception as e:
                active_db.rollback()
                logger.error(f"Error picking auto video candidates: {e}")
                return
            finally:
                if owns_db:
                    active_db.close()

            if pid is None:
                return
            lease_value = _claim_auto_video_post(pid)
            if lease_value is None:
                # Another process may have won the claim; the next query skips
                # its fresh lease and keeps looking for a different post.
                with SessionLocal() as check_db:
                    next_candidates = pick_auto_video_candidates(
                        check_db,
                        only_with_media=get_auto_video_config(check_db)["only_with_media"],
                        limit=1,
                    )
                if next_candidates and next_candidates[0] != pid:
                    continue
                if next_candidates:
                    logger.warning("Auto-video claim for post #%s could not be acquired; stopping this cycle.", pid)
                return
            render_lease = _claim_global_auto_video_render()
            if render_lease is None:
                _release_auto_video_claim(pid, lease_value)
                return
            logger.info(f"Auto video for post #{pid}: Start")
            try:
                from app.services.automatic_studio import produce
                res = await produce(pid)
            finally:
                _release_global_auto_video_render(render_lease)
                _release_auto_video_claim(pid, lease_value)
            logger.info("Auto video for post #%s: %s", pid, "OK" if res.get("ok") else res.get("error"))
            if not res.get("ok"):
                return


async def auto_video_worker_loop():
    logger.info("Auto video worker started (draft videos only, never auto-publishes).")
    global _wake_event, _wake_loop, _wake_pending
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    with _wake_guard:
        _wake_event, _wake_loop = event, loop
        if _wake_pending:
            event.set()
            _wake_pending = False
    while True:
        try:
            await run_auto_video_cycle()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Auto video worker error: {e}")
        try:
            await asyncio.wait_for(event.wait(), timeout=30)
        except asyncio.CancelledError:
            break
        except asyncio.TimeoutError:
            pass
        finally:
            event.clear()
    with _wake_guard:
        if _wake_event is event:
            _wake_event, _wake_loop = None, None
