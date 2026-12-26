import os
import json
import shutil
import asyncio
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from urllib.parse import quote
from sqlalchemy.orm import Session

from app.config import settings, PROJECT_ROOT, LEGACY_DATA_ROOT
from app.database import SessionLocal
from app.models import ActionLog, AppSetting, GeneratedVideo, LipsyncJob, MediaItem, RawPost, User, Role, VoiceJob, WorkflowStatus
from app.services.media_storage import (
    get_disk_usage,
    is_local_media_path,
    recompute_source_usage,
    refresh_disk_watchdog
)

logger = logging.getLogger("ak_news.maintenance")

DISK_WATCHDOG_THRESHOLD_PERCENT = 90.0
TEMP_FILE_GRACE_HOURS = 24
_WORKING_STATES = {WorkflowStatus.CLAIMED.value, WorkflowStatus.EDITING.value, WorkflowStatus.REVIEWING.value}
_ACTIVE_JOB_STATES = {"pending", "prepared", "queued", "processing", "running", "rendering", "uploading", "checking", "cancel_requested"}
_last_disk_alert: Optional[datetime] = None
_last_emergency_cleanup: Optional[datetime] = None
_watchdog_active: Optional[bool] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def send_disk_alert(disk: Dict[str, Any], db: Session) -> None:
    global _last_disk_alert
    now = _utcnow()
    if _last_disk_alert and (now - _last_disk_alert) < timedelta(hours=2):
        return

    used_pct = disk.get("used_percent", 0)
    free_gb = disk.get("free_gb")
    if free_gb is None:
        free_gb = disk.get("free_bytes", 0) / (1024 ** 3)
    path = disk.get("path") or disk.get("root_path") or str(settings.data_dir)

    msg = (
        f"⚠️ <b>CẢNH BÁO DUNG LƯỢNG Ổ ĐĨA iNew</b>\n\n"
        f"Ổ đĩa lưu trữ ({path}) đã sử dụng: <b>{used_pct:.1f}%</b> (vượt ngưỡng {settings.DISK_WATCHDOG_THRESHOLD_PERCENT:g}%).\n"
        f"Dung lượng trống còn lại: <b>{free_gb:.2f} GB</b>.\n"
        f"Hệ thống đã tự động chuyển sang chế độ bảo vệ dữ liệu (metadata-only) và tạm dừng tải trước tệp media nặng."
    )

    try:
        from app.models import OutboxNotification
        admins = db.query(User).join(User.role).filter(User.is_active.is_(True), Role.slug == "admin").all()
        for a in admins:
            tg_id = a.telegram_id or (int(a.telegram_user_id) if a.telegram_user_id and a.telegram_user_id.isdigit() else None)
            if tg_id:
                notif = OutboxNotification(
                    target_chat_id=tg_id,
                    text=msg,
                    status="pending",
                    created_at=now
                )
                db.add(notif)
        db.commit()
        _last_disk_alert = now
    except Exception as e:
        db.rollback()
        logger.warning(f"Disk alert queueing failed: {e}")


def _log_watchdog_transition(entered: bool, disk: Dict[str, Any], db: Session) -> None:
    action = "disk_metadata_only_on" if entered else "disk_metadata_only_off"
    used_pct = disk.get("used_percent", 0)
    msg = (
        f"Dung lượng ổ đĩa {used_pct:.1f}%: Chuyển sang chế độ lưu trữ tiêu đề + link, tạm dừng tải media nặng."
        if entered else
        f"Dung lượng ổ đĩa {used_pct:.1f}%: Đã giải phóng an toàn, khôi phục nạp media bình thường."
    )
    log_entry = ActionLog(
        action=action,
        entity_type="disk",
        entity_id=0,
        message=msg
    )
    db.add(log_entry)
    db.commit()


def check_disk_and_alert(db: Optional[Session] = None) -> Dict[str, Any]:
    global _watchdog_active
    disk = get_disk_usage()
    used_pct = disk.get("used_percent", 0)
    entered = used_pct >= settings.DISK_WATCHDOG_THRESHOLD_PERCENT
    refresh_disk_watchdog(entered)

    owns_db = False
    active_db = db
    if active_db is None:
        active_db = SessionLocal()
        owns_db = True

    try:
        if entered:
            send_disk_alert(disk, active_db)
            if _watchdog_active is not True:
                _log_watchdog_transition(True, disk, active_db)
                _watchdog_active = True
            if used_pct >= 95.0:
                logger.warning(f"Disk critical ({used_pct:.1f}%): Triggering emergency cleanup!")
                run_maintenance_once(emergency=True)
        elif _watchdog_active is True:
            _log_watchdog_transition(False, disk, active_db)
            _watchdog_active = False
    except Exception as e:
        active_db.rollback()
        logger.error(f"Error in check_disk_and_alert: {e}")
    finally:
        if owns_db:
            active_db.close()
    return disk


def _resolve_existing_path(raw_path: str, data_root: Path) -> Optional[Path]:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        return p if p.exists() else None
    norm = raw_path.replace("\\", "/").lstrip("/")
    candidates = [
        data_root / norm,
        PROJECT_ROOT / norm,
        PROJECT_ROOT / "data" / norm,
    ]
    if norm.lower().startswith("data/"):
        stripped = norm[5:].lstrip("/")
        if stripped:
            candidates.append(data_root / stripped)
    if os.name == "nt" and LEGACY_DATA_ROOT.exists():
        candidates.append(LEGACY_DATA_ROOT / norm)
    candidates.append(p)
    for cand in candidates:
        try:
            if cand.exists():
                return cand
        except OSError:
            continue
    return None


def _is_owned_cleanup_file(path: Path) -> bool:
    """Legacy/borrowed files stay readable; automatic deletion owns only data_dir."""
    try:
        return (not path.is_symlink() and path.is_file()
                and path.resolve().is_relative_to(settings.data_dir.resolve()))
    except (OSError, ValueError):
        return False


def _retention_protection(db: Session):
    """Keep work in progress and its inputs, including jobs owned by another process."""
    from app.services.video_library import _active_input_paths, _active_posts, _json_paths, _path

    post_ids = {row[0] for row in db.query(RawPost.id).filter(RawPost.workflow_status.in_(_WORKING_STATES)).all()}
    post_ids.update(_active_posts(db))
    paths = set(_active_input_paths(db))
    unknown_job = False

    def remember(raw):
        if not isinstance(raw, str) or not raw or raw.startswith(("http://", "https://")):
            return
        try:
            resolved = _path(raw)
            if resolved:
                paths.add(resolved.resolve())
        except (OSError, ValueError):
            pass

    def remember_json(value):
        if isinstance(value, dict):
            for child in value.values():
                remember_json(child)
        elif isinstance(value, list):
            for child in value:
                remember_json(child)
        elif isinstance(value, str):
            remember(value)

    for model in (VoiceJob, LipsyncJob, GeneratedVideo):
        for job in db.query(model).filter(model.status.in_(_ACTIVE_JOB_STATES)).all():
            if job.raw_post_id:
                post_ids.add(job.raw_post_id)
            else:
                unknown_job = True
            for attr in ("output_path", "audio_path", "source_media_path"):
                remember(getattr(job, attr, None))
            if getattr(job, "script_json", None):
                try:
                    remember_json(json.loads(job.script_json))
                except (TypeError, ValueError):
                    pass

    # Read without creating/upgrading the job database during a retention sweep.
    # If it cannot be read, abort cleanup rather than guess that no work is live.
    job_db = settings.data_dir / "jobs.sqlite3"
    if job_db.is_file():
        try:
            with closing(sqlite3.connect("file:" + quote(job_db.as_posix(), safe="/:") + "?mode=ro", uri=True, timeout=5)) as registry:
                registry.execute("PRAGMA query_only=ON")
                tables = {r[0] for r in registry.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "jobs" in tables:
                    placeholders = ",".join("?" for _ in _ACTIVE_JOB_STATES)
                    rows = registry.execute(f"SELECT post_id,output_path FROM jobs WHERE status IN ({placeholders})", tuple(_ACTIVE_JOB_STATES))
                    for post_id, output_path in rows:
                        if post_id:
                            post_ids.add(post_id)
                        else:
                            unknown_job = True
                        remember(output_path)
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError("Không đọc được tác vụ đang chạy; tạm bỏ qua dọn tệp để bảo toàn dữ liệu.") from exc

    # A shared file must survive even when another, unprotected row refers to it.
    for model in (MediaItem, GeneratedVideo, VoiceJob):
        for post_id, raw_path in db.query(model.raw_post_id, model.output_path if model is not MediaItem else model.file_path).all():
            if post_id in post_ids:
                remember(raw_path)
    for project in (settings.data_dir / "studio" / "projects").glob("*.json"):
        try:
            paths.update(_json_paths(json.loads(project.read_text(encoding="utf-8"))))
        except (OSError, ValueError, TypeError):
            continue
    return post_ids, paths, unknown_job


def prune_old_voice_outputs(
    db: Session,
    keep_days: Optional[int] = None,
    now: Optional[datetime] = None,
    voice_dir: Optional[Path] = None,
) -> Dict[str, int]:
    """Expire generated job audio and cached previews, preserving clone references and history."""
    days = max(0, int(settings.VOICE_OUTPUT_RETENTION_DAYS if keep_days is None else keep_days))
    current = now or _utcnow()
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    cutoff = current - timedelta(days=days)
    root = Path(voice_dir or settings.voices_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    protected_posts, protected_paths, _ = _retention_protection(db)
    jobs_expired = 0
    previews_removed = 0
    freed_bytes = 0

    jobs = db.query(VoiceJob).filter(
        VoiceJob.status == "done",
        VoiceJob.finished_at.isnot(None),
        VoiceJob.output_path.isnot(None),
    ).all()
    for job in jobs:
        if job.raw_post_id in protected_posts:
            continue
        finished_at = job.finished_at
        if finished_at.tzinfo is not None:
            finished_at = finished_at.astimezone(timezone.utc).replace(tzinfo=None)
        if finished_at >= cutoff:
            continue

        expected_name = f"voice_job_{job.id}.mp3"
        stored_path = Path(job.output_path)
        if stored_path.name != expected_name:
            continue
        audio_path = root / expected_name
        if audio_path.resolve() in protected_paths:
            continue
        if stored_path.is_absolute():
            try:
                resolved_stored = stored_path.resolve()
                if resolved_stored != audio_path.resolve():
                    continue
            except (OSError, ValueError):
                continue
        elif stored_path != Path(expected_name):
            continue
        try:
            if audio_path.is_file():
                if not _is_owned_cleanup_file(audio_path):
                    continue
                size = audio_path.stat().st_size
                audio_path.unlink()
                freed_bytes += size
        except OSError as exc:
            logger.warning("Could not expire voice output for job %s: %s", job.id, exc)
            continue
        job.output_path = None
        jobs_expired += 1

    cutoff_timestamp = cutoff.replace(tzinfo=timezone.utc).timestamp()
    for preview in root.glob("preview_*.mp3"):
        try:
            if preview.resolve() in protected_paths:
                continue
            if preview.is_file() and preview.stat().st_mtime < cutoff_timestamp:
                if not _is_owned_cleanup_file(preview):
                    continue
                size = preview.stat().st_size
                preview.unlink()
                freed_bytes += size
                previews_removed += 1
        except OSError as exc:
            logger.warning("Could not expire voice preview %s: %s", preview.name, exc)

    db.flush()
    return {
        "voice_jobs_removed": jobs_expired,
        "previews_removed": previews_removed,
        "freed_bytes": freed_bytes,
    }


def run_maintenance_once(media_days: Optional[int] = None, video_days: Optional[int] = None,
                         emergency: bool = False, archive_days: Optional[int] = None) -> Dict[str, Any]:
    """Apply configured schedules, retaining explicit per-call day overrides."""
    media_days = max(0, int((settings.MEDIA_RETENTION_EMERGENCY_DAYS if emergency else settings.MEDIA_RETENTION_DAYS)
                            if media_days is None else media_days))
    video_days = max(0, int(settings.GENERATED_VIDEO_RETENTION_DAYS if video_days is None else video_days))
    archive_days = max(0, int(settings.ARCHIVE_AFTER_DAYS if archive_days is None else archive_days))
    logger.info(f"Running maintenance sweep (media_days={media_days}, video_days={video_days}, emergency={emergency})...")
    db: Session = SessionLocal()
    freed_bytes = 0
    media_removed = 0
    videos_removed = 0
    media_protected = 0
    videos_protected = 0
    temporary_protected = 0

    try:
        now = _utcnow()
        media_cutoff = now - timedelta(days=media_days)
        video_cutoff = now - timedelta(days=video_days)
        archive_cutoff = now - timedelta(days=archive_days)
        protected_posts, protected_paths, unknown_job = _retention_protection(db)

        # 1. Archive old posts
        old_posts = db.query(RawPost).filter(
            RawPost.created_at < archive_cutoff,
            RawPost.workflow_status.notin_(_WORKING_STATES)
        ).all()
        old_posts = [post for post in old_posts if post.id not in protected_posts]
        for p in old_posts:
            p.workflow_status = WorkflowStatus.ARCHIVED.value
            p.status = "archived"

        data_root = settings.data_dir

        # 2. Cleanup old media items and eliminate ghost DB records
        old_media = db.query(MediaItem).filter(MediaItem.created_at < media_cutoff).all()
        for m in old_media:
            if m.raw_post_id in protected_posts:
                media_protected += 1
                continue
            if m.file_path:
                full_m_path = _resolve_existing_path(m.file_path, data_root)
                if full_m_path and full_m_path.resolve() in protected_paths:
                    media_protected += 1
                    continue
                if full_m_path and full_m_path.exists():
                    if not _is_owned_cleanup_file(full_m_path):
                        media_protected += 1
                        continue
                    try:
                        size = full_m_path.stat().st_size
                        full_m_path.unlink()
                        freed_bytes += size
                        media_removed += 1
                    except OSError:
                        continue
            db.delete(m)

        # 3. Cleanup old generated videos and eliminate ghost DB records
        old_videos = db.query(GeneratedVideo).filter(GeneratedVideo.created_at < video_cutoff).all()
        for v in old_videos:
            if v.raw_post_id in protected_posts or v.status in _ACTIVE_JOB_STATES:
                videos_protected += 1
                continue
            if v.file_path:
                full_v_path = _resolve_existing_path(v.file_path, data_root)
                if full_v_path and full_v_path.resolve() in protected_paths:
                    videos_protected += 1
                    continue
                if full_v_path and full_v_path.exists():
                    if not _is_owned_cleanup_file(full_v_path):
                        videos_protected += 1
                        continue
                    try:
                        size = full_v_path.stat().st_size
                        full_v_path.unlink()
                        freed_bytes += size
                        videos_removed += 1
                    except OSError:
                        continue
            db.delete(v)

        # 4. Clean temporary download files
        raw_media_dir = getattr(settings, "raw_media_dir", settings.data_dir / "media")
        if os.path.exists(raw_media_dir):
            for root, _, files in os.walk(raw_media_dir):
                for f in files:
                    if f.endswith(".part") or f.startswith("temp_"):
                        fpath = Path(root) / f
                        try:
                            # Downloads are not disposable leftovers merely because
                            # their eventual rename has not happened yet.
                            post_folder = re.fullmatch(r"(?:post_)?(\d+)", fpath.parent.name)
                            candidate = fpath.with_suffix("") if f.endswith(".part") else fpath
                            if (not _is_owned_cleanup_file(fpath) or unknown_job
                                    or fpath.stat().st_mtime >= (now - timedelta(hours=TEMP_FILE_GRACE_HOURS)).replace(tzinfo=timezone.utc).timestamp()
                                    or (post_folder and int(post_folder.group(1)) in protected_posts)
                                    or fpath.resolve() in protected_paths
                                    or candidate.resolve() in protected_paths):
                                temporary_protected += 1
                                continue
                            size = fpath.stat().st_size
                            fpath.unlink()
                            freed_bytes += size
                        except OSError:
                            pass

        voice_cleanup = prune_old_voice_outputs(
            db,
            keep_days=getattr(settings, "VOICE_OUTPUT_RETENTION_DAYS", 30),
            now=now,
        )
        freed_bytes += voice_cleanup["freed_bytes"]

        db.commit()
        recompute_source_usage(db)

        res = {
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "archived": len(old_posts),
            "media_removed": media_removed,
            "videos_removed": videos_removed,
            "media_protected": media_protected,
            "videos_protected": videos_protected,
            "temporary_protected": temporary_protected,
            "voice_jobs_removed": voice_cleanup["voice_jobs_removed"],
            "voice_previews_removed": voice_cleanup["previews_removed"],
            "timestamp": now.isoformat()
        }
        try:
            row = db.query(AppSetting).filter_by(key="last_cleanup_result").first()
            payload = json.dumps(res)
            if not row:
                db.add(AppSetting(key="last_cleanup_result", value=payload))
            else:
                row.value = payload
            db.commit()
        except Exception:
            db.rollback()
        logger.info(f"Maintenance finished: {res}")
        return res
    except Exception as e:
        logger.error(f"Maintenance sweep failed: {e}")
        db.rollback()
        return {"error": str(e)}
    finally:
        db.close()


async def maintenance_worker_loop(check_interval_seconds: int = 3600) -> None:
    logger.info("Maintenance background worker started.")
    while True:
        try:
            await asyncio.to_thread(check_disk_and_alert)
            await asyncio.to_thread(run_maintenance_once)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Maintenance loop error: {e}")
        try:
            await asyncio.sleep(check_interval_seconds)
        except asyncio.CancelledError:
            break
