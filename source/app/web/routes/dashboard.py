import json
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Depends
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db
from app.models import RawPost, SourceChannel, User, RawPostStatus, WorkflowStatus, OutboxNotification, AppSetting
from app.web.templating import templates
from app.web.auth import get_current_user, require_admin
from app.services.media_storage import get_disk_usage
from app.services.backup_service import get_backup_status

router = APIRouter(tags=["dashboard"])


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

    total_sources = db.query(SourceChannel).count()
    active_sources = db.query(SourceChannel).filter(SourceChannel.is_active == True).count()
    telegram_sources = db.query(SourceChannel).filter(
        SourceChannel.source_type == "telegram",
        SourceChannel.is_active == True
    ).count()
    linked_tg_sources = db.query(SourceChannel).filter(
        SourceChannel.source_type == "telegram",
        SourceChannel.is_active == True,
        SourceChannel.telegram_channel_id.isnot(None)
    ).count()

    total_posts = db.query(RawPost).count()
    posts_today = db.query(RawPost).filter(RawPost.created_at >= today_start).count()
    unprocessed_posts = db.query(RawPost).filter(RawPost.status == RawPostStatus.NEW.value).count()
    claimed_only = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.CLAIMED.value).count()
    verifying_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.VERIFYING.value).count()
    editing_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.EDITING.value).count()
    reviewing_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.REVIEWING.value).count()
    approved_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.APPROVED.value).count()
    completed_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.COMPLETED.value).count()
    rejected_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.REJECTED.value).count()
    pending_count = db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.PENDING.value).count()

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
        "archived": db.query(RawPost).filter(RawPost.workflow_status == WorkflowStatus.ARCHIVED.value).count(),
        "duplicate": db.query(RawPost).filter(RawPost.status == RawPostStatus.DUPLICATE.value).count(),
    }

    outbox_pending = db.query(OutboxNotification).filter(OutboxNotification.status == "pending").count()
    outbox_failed = db.query(OutboxNotification).filter(OutboxNotification.status == "failed").count()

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
        bot_running = bool(getattr(_app_main, "_bot_instance", None) is not None)
    except Exception:
        bot_running = False

    try:
        from app.services.auto_video_service import get_auto_video_config
        auto_video_enabled = bool(get_auto_video_config(db).get("enabled", False))
    except Exception:
        auto_video_enabled = False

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

    health = {
        "telegram": _telegram_health_state(),
        "bot_running": bot_running,
        "auto_video": auto_video_enabled,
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
    recent_posts = db.query(RawPost).order_by(RawPost.created_at.desc()).limit(15).all()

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
