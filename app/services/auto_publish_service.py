"""Automatic publication of approved video drafts to configured active targets."""
import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, insert, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import (
    AppSetting,
    GeneratedVideo,
    PublishLog,
    PublishTarget,
    RawPost,
    RawPostStatus,
    WorkflowStatus,
)

logger = logging.getLogger("inew.auto_publish")
_ENABLED_KEY = "auto_post_enabled"
_CLAIM_PREFIX = "auto_publish_claim:"
_DISPATCH_MARKER_PREFIX = "auto_publish_dispatch:"
_ATTEMPTS_PREFIX = "auto_publish_attempts:"
_CLAIM_STALE_AFTER = timedelta(minutes=15)
_CLAIM_RENEW_INTERVAL_SECONDS = 60
_ATTEMPT_WINDOW = timedelta(hours=24)
_MAX_ATTEMPTS = 3
_FIRST_RETRY_DELAY = timedelta(minutes=5)
_POLL_INTERVAL_SECONDS = 30
_cycle_lock = asyncio.Lock()
_wake_guard = threading.Lock()
_wake_event: Optional[asyncio.Event] = None
_wake_loop: Optional[asyncio.AbstractEventLoop] = None
_wake_pending = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_auto_publish_config(db: Session) -> Dict[str, bool]:
    row = db.query(AppSetting).filter_by(key=_ENABLED_KEY).first()
    return {"enabled": bool(row and str(row.value or "").lower() == "true")}


def request_auto_publish_cycle() -> None:
    """Wake the publisher after a setting change, including calls from sync routes."""
    global _wake_pending
    with _wake_guard:
        event, loop = _wake_event, _wake_loop
        if event is None or loop is None or loop.is_closed():
            _wake_pending = True
            return
        loop.call_soon_threadsafe(event.set)


def set_auto_publish_enabled(db: Session, enabled: bool) -> None:
    """Persist the explicit publication toggle; new installations remain disabled."""
    try:
        row = db.query(AppSetting).filter_by(key=_ENABLED_KEY).first()
        value = "true" if enabled else "false"
        if row is None:
            db.add(AppSetting(key=_ENABLED_KEY, value=value))
        else:
            row.value = value
        db.commit()
    except Exception:
        db.rollback()
        raise
    request_auto_publish_cycle()


def _video_file_path(video: Optional[GeneratedVideo]) -> Optional[Path]:
    if video is None:
        return None
    value = str(video.file_path or "").strip()
    if not value:
        return None
    try:
        path = Path(value)
        if not path.is_absolute():
            path = (settings.DATA_ROOT_PATH or settings.data_dir) / path
        path = path.resolve(strict=True)
        return path if path.is_file() and path.stat().st_size > 0 else None
    except (OSError, RuntimeError, ValueError):
        return None


def _post_is_eligible(post: Optional[RawPost]) -> bool:
    return bool(
        post
        and post.deleted_at is None
        and post.status not in (RawPostStatus.DUPLICATE.value, RawPostStatus.REJECTED.value)
        and post.workflow_status in (WorkflowStatus.APPROVED.value, WorkflowStatus.COMPLETED.value)
    )


def _completed_log_exists(db: Session, post_id: int, target_id: int) -> bool:
    completed = bool(
        db.query(PublishLog.id)
        .filter(
            PublishLog.raw_post_id == post_id,
            PublishLog.publish_target_id == target_id,
            PublishLog.status.in_(("success", "processing", "checking", "pending", "uploading")),
        )
        .first()
    )
    if completed:
        return True
    # Preparing a manual package is complete only for that channel's current
    # configuration. A later credential/mode update may make automatic posting
    # possible, without allowing an accepted or uncertain upload to be repeated.
    manual = (
        db.query(PublishLog)
        .filter_by(raw_post_id=post_id, publish_target_id=target_id, status="manual_ready")
        .order_by(PublishLog.created_at.desc(), PublishLog.id.desc())
        .first()
    )
    if manual is not None:
        target = db.query(PublishTarget).filter_by(id=target_id).first()
        if target is not None and manual.created_at is not None:
            created = manual.created_at
            changed = target.updated_at or target.created_at
            if created.tzinfo is not None:
                created = created.astimezone(timezone.utc).replace(tzinfo=None)
            if changed is not None and changed.tzinfo is not None:
                changed = changed.astimezone(timezone.utc).replace(tzinfo=None)
            if changed is not None and created >= changed:
                return True
    return bool(
        db.query(AppSetting.key)
        .filter_by(key=f"{_DISPATCH_MARKER_PREFIX}{post_id}:{target_id}")
        .first()
    )


def _publication_result_status(result: Optional[Dict[str, Any]]) -> str:
    """Separate confirmed publication, preparation, and unconfirmed acceptance."""
    if not isinstance(result, dict):
        return "failed"
    status = result.get("status")
    if status == "manual_ready":
        return "manual_ready"
    if status in ("processing", "checking", "pending", "uploading"):
        return "processing"
    if status == "success" and result.get("ok") is True:
        return "success"
    return "failed"


def _attempts_for(db: Session, post_id: int, target_id: int, now: datetime) -> Tuple[Optional[List[str]], List[str]]:
    """Return an error-free retry window, or None when its bounded retry budget is spent."""
    key = f"{_ATTEMPTS_PREFIX}{post_id}:{target_id}"
    row = db.query(AppSetting).filter_by(key=key).first()
    try:
        recorded = json.loads(row.value) if row and row.value else []
    except (TypeError, ValueError):
        recorded = []
    if not isinstance(recorded, list):
        recorded = []
    cutoff = now - _ATTEMPT_WINDOW
    attempts = []
    for value in recorded:
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
            if stamp >= cutoff:
                attempts.append(stamp.isoformat())
        except (TypeError, ValueError):
            continue
    if len(attempts) >= _MAX_ATTEMPTS:
        return None, attempts
    if attempts:
        delay = _FIRST_RETRY_DELAY * (2 ** (len(attempts) - 1))
        last_attempt = datetime.fromisoformat(attempts[-1])
        if now - last_attempt < delay:
            return None, attempts
    return attempts, attempts


def _script_data(video: GeneratedVideo) -> Dict[str, Any]:
    try:
        value = json.loads(video.script_json or "{}")
        if not isinstance(value, dict):
            return {}
        # Generated or retained script metadata cannot grant a user's consent
        # for a background publication. Interactive requests supply it afresh.
        platform_options = value.get("platform_options")
        if isinstance(platform_options, dict):
            for options in platform_options.values():
                if isinstance(options, dict):
                    options.pop("consent", None)
        return value
    except (TypeError, ValueError):
        return {}


def _claim_token(value: str) -> Optional[str]:
    try:
        parsed = json.loads(value or "")
        token = parsed.get("token") if isinstance(parsed, dict) else None
        return str(token) if token else None
    except (TypeError, ValueError):
        return None


def is_automatic_target(target):
    from app.services.publish_platforms import automatic_post_issues
    return not automatic_post_issues(target)


def _eligible_ids(db: Session) -> List[Tuple[int, int, int]]:
    posts = (
        db.query(RawPost)
        .filter(
            RawPost.workflow_status.in_((WorkflowStatus.APPROVED.value, WorkflowStatus.COMPLETED.value)),
            RawPost.status.notin_((RawPostStatus.DUPLICATE.value, RawPostStatus.REJECTED.value)),
            RawPost.deleted_at.is_(None),
        )
        .order_by(RawPost.created_at.asc(), RawPost.id.asc())
        .all()
    )
    targets = db.query(PublishTarget).filter(PublishTarget.is_active.is_(True)).order_by(PublishTarget.id.asc()).all()
    targets = [target for target in targets if is_automatic_target(target)]
    if not posts or not targets:
        return []

    post_ids = [post.id for post in posts]
    videos = (
        db.query(GeneratedVideo)
        .filter(GeneratedVideo.raw_post_id.in_(post_ids), GeneratedVideo.status == "ready", GeneratedVideo.mode.in_(("one_click", "one_click_auto")))
        .order_by(GeneratedVideo.created_at.desc(), GeneratedVideo.id.desc())
        .all()
    )
    latest_video: Dict[int, GeneratedVideo] = {}
    for video in videos:
        if video.raw_post_id not in latest_video and _video_file_path(video) is not None:
            latest_video[video.raw_post_id] = video

    return [
        (post.id, latest_video[post.id].id, target.id)
        for post in posts
        if post.id in latest_video
        for target in targets
    ]


def _claim_candidate_once(post_id: int, video_id: int, target_id: int) -> Optional[Tuple[str, Dict[str, Any], str]]:
    """Revalidate and durably claim one post/target before any upload can start."""
    now = _utcnow()
    claim_key = f"{_CLAIM_PREFIX}{post_id}:{target_id}"
    claim_value = json.dumps({"claimed_at": now.isoformat(), "token": uuid.uuid4().hex})
    attempt_key = f"{_ATTEMPTS_PREFIX}{post_id}:{target_id}"
    with SessionLocal() as db:
        if not get_auto_publish_config(db)["enabled"]:
            return None
        post = db.query(RawPost).filter_by(id=post_id).first()
        video = db.query(GeneratedVideo).filter_by(id=video_id, raw_post_id=post_id, status="ready").first()
        target = db.query(PublishTarget).filter_by(id=target_id, is_active=True).first()
        video_path = _video_file_path(video) if video else None
        if not _post_is_eligible(post) or not is_automatic_target(target) or video_path is None or video.mode not in ("one_click", "one_click_auto"):
            return None
        from app.services.newsroom import allows_publication
        if not allows_publication(db, post, target_id, _script_data(video)):
            return None
        if _completed_log_exists(db, post_id, target_id):
            return None

        attempts, filtered_attempts = _attempts_for(db, post_id, target_id, now)
        attempts_row = db.query(AppSetting).filter_by(key=attempt_key).first()
        if attempts is None:
            if attempts_row is not None:
                attempts_row.value = json.dumps(filtered_attempts)
                db.commit()
            return None
        if attempts_row is not None and attempts_row.value != json.dumps(filtered_attempts):
            attempts_row.value = json.dumps(filtered_attempts)

        claim = db.query(AppSetting).filter_by(key=claim_key).first()
        if claim is not None:
            previous_value = claim.value
            try:
                parsed_claim = json.loads(previous_value or "")
                claim_time = datetime.fromisoformat(parsed_claim["claimed_at"])
            except (TypeError, ValueError, KeyError):
                try:
                    claim_time = datetime.fromisoformat(previous_value)
                except (TypeError, ValueError):
                    claim_time = now - _CLAIM_STALE_AFTER
            if claim_time.tzinfo is not None:
                claim_time = claim_time.astimezone(timezone.utc).replace(tzinfo=None)
            if now - claim_time < _CLAIM_STALE_AFTER:
                db.commit()
                return None
            claimed = db.execute(
                update(AppSetting)
                .where(AppSetting.key == claim_key, AppSetting.value == previous_value)
                .values(value=claim_value)
            )
            if claimed.rowcount != 1:
                db.rollback()
                return None
        else:
            try:
                # The AppSetting primary key makes this insert an atomic
                # cross-process claim on both SQLite and PostgreSQL.
                claimed = db.execute(insert(AppSetting).values(key=claim_key, value=claim_value))
                if claimed.rowcount != 1:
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
        return str(video_path), _script_data(video), claim_value


def _claim_candidate(post_id: int, video_id: int, target_id: int) -> Optional[Tuple[str, Dict[str, Any], str]]:
    """Retry transient SQLite write contention after a concurrent claim wins."""
    for attempt in range(3):
        try:
            return _claim_candidate_once(post_id, video_id, target_id)
        except OperationalError:
            if attempt == 2:
                logger.exception("Could not acquire automatic publication claim for post #%s target #%s", post_id, target_id)
                return None
            time.sleep(0.05 * (attempt + 1))
    return None


def _record_attempt(post_id: int, video_id: int, target_id: int, claim_value: str) -> bool:
    """Revalidate the claimed work, then record a bounded attempt before dispatch."""
    now = _utcnow()
    key = f"{_ATTEMPTS_PREFIX}{post_id}:{target_id}"
    with SessionLocal() as db:
        if not get_auto_publish_config(db)["enabled"]:
            return False
        claim = db.query(AppSetting).filter_by(
            key=f"{_CLAIM_PREFIX}{post_id}:{target_id}",
            value=claim_value,
        ).first()
        post = db.query(RawPost).filter_by(id=post_id).first()
        video = db.query(GeneratedVideo).filter_by(
            id=video_id,
            raw_post_id=post_id,
            status="ready",
        ).first()
        target = db.query(PublishTarget).filter_by(id=target_id, is_active=True).first()
        if (
            claim is None
            or not _post_is_eligible(post)
            or _video_file_path(video) is None
            or not is_automatic_target(target)
            or video.mode not in ("one_click", "one_click_auto")
            or _completed_log_exists(db, post_id, target_id)
        ):
            return False
        from app.services.newsroom import allows_publication
        if not allows_publication(db, post, target_id, _script_data(video)):
            return False
        attempts, filtered = _attempts_for(db, post_id, target_id, now)
        if attempts is None:
            row = db.query(AppSetting).filter_by(key=key).first()
            if row is not None:
                row.value = json.dumps(filtered)
                db.commit()
            return False
        attempts.append(now.isoformat())
        row = db.query(AppSetting).filter_by(key=key).first()
        if row is None:
            db.add(AppSetting(key=key, value=json.dumps(attempts)))
        else:
            row.value = json.dumps(attempts)
        db.commit()
        return True


def _renew_claim(post_id: int, target_id: int, claim_value: str) -> bool:
    """Extend an active dispatch lease only while this worker still owns it."""
    token = _claim_token(claim_value)
    if not token:
        return False
    key = f"{_CLAIM_PREFIX}{post_id}:{target_id}"
    now = _utcnow()
    with SessionLocal() as db:
        current = db.query(AppSetting).filter_by(key=key).first()
        if current is None or _claim_token(current.value or "") != token:
            return False
        replacement = json.dumps({"claimed_at": now.isoformat(), "token": token})
        result = db.execute(
            update(AppSetting)
            .where(AppSetting.key == key, AppSetting.value == current.value)
            .values(value=replacement)
        )
        if result.rowcount != 1:
            db.rollback()
            return False
        db.commit()
        return True


def _release_claim(post_id: int, target_id: int, claim_value: str) -> None:
    """Release this worker's claim without touching a newer owner's lease."""
    token = _claim_token(claim_value)
    if not token:
        return
    key = f"{_CLAIM_PREFIX}{post_id}:{target_id}"
    with SessionLocal() as db:
        current = db.query(AppSetting).filter_by(key=key).first()
        if current is None or _claim_token(current.value or "") != token:
            return
        db.execute(delete(AppSetting).where(AppSetting.key == key, AppSetting.value == current.value))
        db.commit()


def _begin_dispatch_marker(post_id: int, target_id: int, claim_value: str) -> bool:
    """Persist an in-flight marker before an external side effect can happen."""
    token = _claim_token(claim_value)
    if not token:
        return False
    claim_key = f"{_CLAIM_PREFIX}{post_id}:{target_id}"
    marker_key = f"{_DISPATCH_MARKER_PREFIX}{post_id}:{target_id}"
    marker_value = json.dumps({
        "token": token,
        "state": "dispatching",
        "started_at": _utcnow().isoformat(),
    })
    with SessionLocal() as db:
        claim = db.query(AppSetting).filter_by(key=claim_key, value=claim_value).first()
        marker = db.query(AppSetting).filter_by(key=marker_key).first()
        if claim is None or marker is not None:
            return False
        try:
            db.execute(insert(AppSetting).values(key=marker_key, value=marker_value))
            db.commit()
        except (IntegrityError, OperationalError):
            db.rollback()
            return False
        return True


def _finish_dispatch_marker(
    post_id: int,
    target_id: int,
    claim_value: str,
    *,
    confirmed: bool,
    reason: str = "",
) -> None:
    """Clear a confirmed dispatch or keep an uncertain outcome from retrying."""
    token = _claim_token(claim_value)
    if not token:
        return
    marker_key = f"{_DISPATCH_MARKER_PREFIX}{post_id}:{target_id}"
    with SessionLocal() as db:
        try:
            marker = db.query(AppSetting).filter_by(key=marker_key).first()
            if marker is None or _claim_token(marker.value or "") != token:
                return
            if confirmed:
                db.delete(marker)
            else:
                marker.value = json.dumps({
                    "token": token,
                    "state": "indeterminate",
                    "updated_at": _utcnow().isoformat(),
                    "reason": str(reason or "External publication outcome is unknown.")[:1000],
                })
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Could not finalize automatic publication marker for post #%s target #%s", post_id, target_id)


async def _renew_claim_while_dispatching(post_id: int, target_id: int, claim_value: str) -> None:
    while True:
        await asyncio.sleep(_CLAIM_RENEW_INTERVAL_SECONDS)
        try:
            renewed = _renew_claim(post_id, target_id, claim_value)
        except Exception:
            logger.exception("Could not renew automatic publication claim for post #%s target #%s", post_id, target_id)
            return
        if not renewed:
            logger.warning("Automatic publication claim ownership lost for post #%s target #%s", post_id, target_id)
            return


async def run_auto_publish_cycle() -> Dict[str, int]:
    """Publish eligible artifacts using configured targets and the real publisher."""
    summary = {"checked": 0, "claimed": 0, "published": 0, "manual_ready": 0, "processing": 0, "failed": 0, "skipped": 0}
    async with _cycle_lock:
        with SessionLocal() as db:
            if not get_auto_publish_config(db)["enabled"]:
                return summary
            candidates = _eligible_ids(db)

        for post_id, video_id, target_id in candidates:
            summary["checked"] += 1
            with SessionLocal() as db:
                if not get_auto_publish_config(db)["enabled"]:
                    break
            claimed = _claim_candidate(post_id, video_id, target_id)
            if claimed is None:
                summary["skipped"] += 1
                continue
            video_path, script, claim_value = claimed
            # Recheck after the claim and directly before the external dispatch.
            with SessionLocal() as db:
                still_enabled = get_auto_publish_config(db)["enabled"]
            if not still_enabled or not _record_attempt(post_id, video_id, target_id, claim_value):
                _release_claim(post_id, target_id, claim_value)
                if not still_enabled:
                    break
                summary["skipped"] += 1
                continue
            if not _begin_dispatch_marker(post_id, target_id, claim_value):
                _release_claim(post_id, target_id, claim_value)
                summary["skipped"] += 1
                continue

            summary["claimed"] += 1
            dispatch_task = None
            renewal_task = None
            marker_finalized = False
            try:
                from app.services.multi_platform_publisher import dispatch_video_to_targets
                dispatch_task = asyncio.create_task(
                    dispatch_video_to_targets(
                        post_id=post_id,
                        video_path=video_path,
                        target_ids=[target_id],
                        script_data=script,
                    )
                )
                renewal_task = asyncio.create_task(
                    _renew_claim_while_dispatching(post_id, target_id, claim_value)
                )
                completed, _ = await asyncio.wait(
                    (dispatch_task, renewal_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if renewal_task in completed:
                    dispatch_task.cancel()
                    try:
                        await dispatch_task
                    except asyncio.CancelledError:
                        pass
                    summary["failed"] += 1
                    _finish_dispatch_marker(
                        post_id,
                        target_id,
                        claim_value,
                        confirmed=False,
                        reason="Claim ownership was lost while dispatching; check the destination before retrying.",
                    )
                    marker_finalized = True
                    logger.error(
                        "Automatic publication cancelled after claim ownership was lost for post #%s target #%s",
                        post_id,
                        target_id,
                    )
                    break
                results = await dispatch_task
                result = next((item for item in results if item.get("target_id") == target_id), None)
                outcome = _publication_result_status(result)
                if outcome == "manual_ready":
                    summary["manual_ready"] += 1
                    _finish_dispatch_marker(post_id, target_id, claim_value, confirmed=True)
                    marker_finalized = True
                elif outcome == "processing":
                    summary["processing"] += 1
                    _finish_dispatch_marker(
                        post_id,
                        target_id,
                        claim_value,
                        confirmed=False,
                        reason=(result or {}).get("message", "Publication is still processing; check the destination before retrying."),
                    )
                    marker_finalized = True
                elif outcome == "success":
                    summary["published"] += 1
                    _finish_dispatch_marker(post_id, target_id, claim_value, confirmed=True)
                    marker_finalized = True
                else:
                    summary["failed"] += 1
                    indeterminate = (
                        result is None
                        or bool(result.get("indeterminate"))
                        or (bool(result.get("ok")) and outcome == "failed")
                    )
                    if indeterminate:
                        _finish_dispatch_marker(
                            post_id,
                            target_id,
                            claim_value,
                            confirmed=False,
                            reason=(result or {}).get("message", "No publication result; check the destination before retrying."),
                        )
                    else:
                        _finish_dispatch_marker(post_id, target_id, claim_value, confirmed=True)
                    marker_finalized = True
                    logger.warning(
                        "Auto publication failed for post #%s target #%s: %s",
                        post_id,
                        target_id,
                        (result or {}).get("message", "No publication result"),
                    )
            except Exception:
                summary["failed"] += 1
                _finish_dispatch_marker(
                    post_id,
                    target_id,
                    claim_value,
                    confirmed=False,
                    reason="Dispatch raised an error; check the destination before retrying.",
                )
                marker_finalized = True
                logger.exception("Auto publication crashed for post #%s target #%s", post_id, target_id)
            finally:
                if dispatch_task is not None and not dispatch_task.done():
                    dispatch_task.cancel()
                    try:
                        await dispatch_task
                    except asyncio.CancelledError:
                        pass
                if renewal_task is not None:
                    renewal_task.cancel()
                    try:
                        await renewal_task
                    except asyncio.CancelledError:
                        pass
                if not marker_finalized:
                    _finish_dispatch_marker(
                        post_id,
                        target_id,
                        claim_value,
                        confirmed=False,
                        reason="Dispatch stopped before a confirmed result; check the destination before retrying.",
                    )
                _release_claim(post_id, target_id, claim_value)

    return summary


async def auto_publish_worker_loop() -> None:
    logger.info("Automatic publication worker started (OFF until explicitly enabled).")
    global _wake_event, _wake_loop, _wake_pending
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    with _wake_guard:
        _wake_event, _wake_loop = event, loop
        if _wake_pending:
            event.set()
            _wake_pending = False
    try:
        while True:
            try:
                summary = await run_auto_publish_cycle()
                if summary["claimed"]:
                    logger.info("Automatic publication cycle: %s", summary)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Automatic publication worker error")
            try:
                await asyncio.wait_for(event.wait(), timeout=_POLL_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
            finally:
                event.clear()
    finally:
        with _wake_guard:
            if _wake_event is event:
                _wake_event, _wake_loop = None, None
