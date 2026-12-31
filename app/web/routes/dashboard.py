import json
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import and_, not_, or_, func, case
from app.config import settings
from app.database import get_db
from app.models import MediaItem, RawPost, SourceChannel, User, RawPostStatus, WorkflowStatus, OutboxNotification, AppSetting
from app.web.templating import templates
from app.web.auth import get_current_user, require_admin
from app.services.media_storage import get_disk_usage
from app.services.backup_service import get_backup_status

router = APIRouter(tags=["dashboard"])


class AutomationToggleRequest(BaseModel):
    enabled: bool


@router.post("/dashboard/automation/auto-video")
def toggle_auto_video(
    payload: AutomationToggleRequest,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.services.auto_video_service import set_auto_video_enabled

    set_auto_video_enabled(db, payload.enabled, user_id=user.id)
    return {
        "ok": True,
        "enabled": payload.enabled,
        "message": "Đã bật tạo video nháp." if payload.enabled else "Đã tắt tạo video nháp.",
    }


@router.post("/dashboard/automation/auto-publish")
def toggle_auto_publish(
    payload: AutomationToggleRequest,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.services.auto_video_service import set_auto_video_enabled
    set_auto_video_enabled(db, payload.enabled, user_id=user.id, publish=True)
    return {"ok": True, "enabled": payload.enabled,
            "message": "Đã bật 1-Click cho Kho tin." if payload.enabled else "Đã tắt chế độ xuất bản."}


@router.post("/dashboard/automation/auto-post")
def toggle_auto_post(payload: AutomationToggleRequest, user: User = Depends(require_admin),
                     db: Session = Depends(get_db)):
    from app.services.auto_publish_service import set_auto_publish_enabled

    set_auto_publish_enabled(db, payload.enabled)
    return {
        "ok": True,
        "enabled": payload.enabled,
        "message": "Đã bật tự động xuất bản video hoàn chỉnh của bài đã duyệt." if payload.enabled else "Đã tắt tự động xuất bản.",
    }


def _telegram_health_state() -> dict:
    try:
        from app.services.telegram_ingestion import ingestion_service
        if ingestion_service.is_connected():
            state = "running"
        elif not settings.TELEGRAM_API_ID or not settings.TELEGRAM_API_HASH:
            state = "not_configured"
        elif ingestion_service.client is not None:
            state = "not_authorized"
        else:
            session_file = settings.data_dir / f"{settings.TELEGRAM_SESSION_NAME}.session"
            legacy_session = settings.data_dir / "telegram_session.session"
            state = "disconnected" if (session_file.exists() or legacy_session.exists()) else "not_authorized"
    except Exception:
        state = "error"
    return {"state": state, "last_flood_wait": None}


@router.get("/dashboard")
def dashboard_view(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    now_aware = datetime.now(timezone.utc)
    now_naive = now_aware.replace(tzinfo=None)
    today_start = now_naive.replace(hour=0, minute=0, second=0, microsecond=0)

    def count_if(condition):
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    # One scan per table gives all counters from the same database snapshot.
    active = SourceChannel.is_active.is_(True)
    telegram = and_(active, SourceChannel.source_type == "telegram")
    total_sources, active_sources, telegram_sources, linked_tg_sources = db.query(
        func.count(SourceChannel.id), count_if(active), count_if(telegram),
        count_if(and_(telegram, SourceChannel.telegram_channel_id.isnot(None))),
    ).one()

    live_posts = db.query(RawPost).filter(RawPost.deleted_at.is_(None))
    new_workflow_post = and_(RawPost.status == RawPostStatus.NEW.value, RawPost.workflow_status == WorkflowStatus.NEW.value)
    legacy_unassigned_new_post = and_(RawPost.status == RawPostStatus.NEW.value, RawPost.workflow_status == WorkflowStatus.CLAIMED.value, RawPost.assigned_to.is_(None))
    claimed_condition = and_(
        RawPost.workflow_status == WorkflowStatus.CLAIMED.value,
        not_(and_(RawPost.status == RawPostStatus.NEW.value, RawPost.assigned_to.is_(None))),
    )
    states = ("verifying", "editing", "reviewing", "approved", "completed", "rejected", "pending", "archived")
    values = db.query(
        func.count(RawPost.id), count_if(RawPost.created_at >= today_start),
        count_if(or_(new_workflow_post, legacy_unassigned_new_post)), count_if(claimed_condition),
        *(count_if(RawPost.workflow_status == state) for state in states),
        count_if(RawPost.status == RawPostStatus.DUPLICATE.value),
    ).filter(RawPost.deleted_at.is_(None)).one()
    total_posts, posts_today, unprocessed_posts, claimed_only = values[:4]
    verifying_count, editing_count, reviewing_count, approved_count, completed_count, rejected_count, pending_count, archived_count = values[4:12]
    duplicate_count = values[12]

    stats = {
        "active_sources": active_sources,
        "total_sources": total_sources,
        "total_posts": total_posts,
        "posts_today": posts_today,
        "unprocessed_posts": unprocessed_posts,
        "claimed_posts": claimed_only + editing_count,
    }

    workflow_counts = {
        "new": unprocessed_posts,
        "pending": pending_count,
        "claimed": claimed_only,
        "verifying": verifying_count,
        "editing": editing_count,
        "reviewing": reviewing_count,
        "approved": approved_count,
        "completed": completed_count,
        "rejected": rejected_count,
        "archived": archived_count,
        "duplicate": duplicate_count,
    }

    outbox_pending, outbox_failed = db.query(
        count_if(OutboxNotification.status == "pending"),
        count_if(OutboxNotification.status == "failed"),
    ).one()

    b_status = get_backup_status()
    last_backup_info = None
    if b_status.get("latest") and "created_at" in b_status["latest"]:
        try:
            b_dt = datetime.fromisoformat(b_status["latest"]["created_at"])
            if b_dt.tzinfo is None:
                b_dt = b_dt.replace(tzinfo=timezone.utc)
            last_backup_info = {"age_hours": round(max(0.0, (now_aware - b_dt).total_seconds() / 3600), 1)}
        except Exception:
            last_backup_info = None

    try:
        import app.main as _app_main
        bot_task = getattr(_app_main, "_bot_task", None)
        bot_running = bool(
            getattr(_app_main, "_bot_instance", None) is not None
            and bot_task is not None and not bot_task.done()
        )
    except Exception:
        bot_running = False

    try:
        from app.services.auto_video_service import get_auto_video_config
        auto_video_enabled = bool(get_auto_video_config(db).get("enabled", False))
    except Exception:
        auto_video_enabled = False

    try:
        from app.services.auto_publish_service import get_auto_publish_config
        auto_post_enabled = get_auto_publish_config(db)["enabled"]
        from app.services.auto_video_service import _get
        auto_publish_enabled = _get(db, "auto_publish_enabled").lower() == "true"
    except Exception:
        auto_publish_enabled = auto_post_enabled = False

    telegram_web_run = None
    if telegram_sources > 0:
        try:
            tg_run_row = db.query(AppSetting).filter_by(key="telegram_web_last_run").first()
            if tg_run_row and tg_run_row.value:
                parsed_tg = json.loads(tg_run_row.value)
                if isinstance(parsed_tg, dict):
                    ch = int(parsed_tg.get("total_channels", parsed_tg.get("channels", telegram_sources)))
                    fl = int(parsed_tg.get("failed_channels", parsed_tg.get("failed", 0)))
                    telegram_web_run = {"channels": ch, "failed": fl}
        except Exception:
            telegram_web_run = None

    from app.models import PublishTarget
    from app.services.publish_platforms import automatic_post_issues, target_options
    active_targets = db.query(PublishTarget).filter(PublishTarget.is_active.is_(True)).all()
    checks = [(t.id, t.platform, automatic_post_issues(t)) for t in active_targets if not target_options(t).get("archived")]
    health = {
        "automatic_targets": sum(not issues for _, _, issues in checks),
        "channel_checks": checks,
        "telegram": _telegram_health_state(),
        "bot_running": bot_running,
        "bot_configured": bool(settings.TELEGRAM_BOT_TOKEN),
        "auto_video": auto_video_enabled,
        "auto_publish": auto_publish_enabled,
        "auto_post": auto_post_enabled,
        "automation_error": db.query(AppSetting.value).filter_by(key="auto_video_last_error").scalar(),
        "outbox_pending": outbox_pending,
        "outbox_failed": outbox_failed,
        "linked_sources": linked_tg_sources,
        "telegram_sources": telegram_sources,
        "telegram_web_run": telegram_web_run,
        "last_backup": last_backup_info,
    }

    last_cleanup = None
    try:
        cleanup_row = db.query(AppSetting).filter_by(key="last_cleanup_result").first()
        if cleanup_row and cleanup_row.value:
            parsed = json.loads(cleanup_row.value)
            if isinstance(parsed, dict):
                last_cleanup = parsed
    except Exception:
        last_cleanup = None

    disk = get_disk_usage()
    recent_posts = live_posts.options(
        joinedload(RawPost.source_channel).load_only(SourceChannel.title),
        selectinload(RawPost.media_items).load_only(MediaItem.id, MediaItem.raw_post_id),
    ).order_by(RawPost.created_at.desc(), RawPost.id.desc()).limit(15).all()

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "current_user": user,
        "stats": stats,
        "workflow_counts": workflow_counts,
        "disk": disk,
        "recent_posts": recent_posts,
        "health": health,
        "last_cleanup": last_cleanup,
    })


@router.post("/dashboard/maintenance")
def run_maintenance_now(user: User = Depends(require_admin)):
    from app.services.maintenance_service import run_maintenance_once
    res = run_maintenance_once()
    return {"ok": "error" not in res, "result": res, **res}
