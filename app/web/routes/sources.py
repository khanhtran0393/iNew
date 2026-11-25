import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Request, Depends, Form, UploadFile, File
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.database import get_db
from app.models import SourceChannel, RawPost, User, Topic
from app.web.templating import templates
from app.web.auth import get_current_user, require_admin
from app.services.bulk_import import bulk_import_channels, parse_import_file, import_rows, BulkImportResult
from app.services.source_admin import remove_source, toggle_source
from app.services.rss_collector import sync_all_rss_sources

logger = logging.getLogger("inew.sources")

router = APIRouter(prefix="/sources", tags=["sources"])


@router.get("")
def sources_view(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    sources = db.query(SourceChannel).order_by(SourceChannel.id.asc()).all()
    topics = db.query(Topic).order_by(Topic.name.asc()).all()

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    post_counts = {}
    for s in sources:
        total = db.query(func.count(RawPost.id)).filter(RawPost.source_id == s.id).scalar() or 0
        today = db.query(func.count(RawPost.id)).filter(RawPost.source_id == s.id, RawPost.created_at >= today_start).scalar() or 0
        post_counts[s.id] = (total, today)

    return templates.TemplateResponse("sources.html", {
        "request": request,
        "current_user": user,
        "sources": sources,
        "topics": topics,
        "post_counts": post_counts,
        "import_result": None,
    })


@router.post("/toggle/{source_id}")
@router.post("/{source_id}/toggle")
def toggle_source_endpoint(source_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    toggle_source(db, source_id)
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/delete/{source_id}")
@router.post("/{source_id}/delete")
def delete_source_endpoint(source_id: int, user: User = Depends(get_current_user)):
    remove_source(source_id)
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/{source_id}/quota")
def update_source_quota(source_id: int, quota_mb: int = Form(1024), user: User = Depends(require_admin), db: Session = Depends(get_db)):
    s = db.query(SourceChannel).filter_by(id=source_id).first()
    if s:
        s.storage_quota_mb = max(100, quota_mb)
        db.commit()
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/{source_id}/sync")
async def sync_single_source_endpoint(
    source_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    source = db.query(SourceChannel).filter_by(id=source_id).first()
    if source:
        stype = (source.source_type or "").lower()
        if stype == "web":
            try:
                from app.services.web_news_collector import sync_web_sources_async
                await sync_web_sources_async(source_id=source_id)
            except Exception as e:
                logger.warning(f"Error syncing web source #{source_id}: {e}")
        elif stype == "telegram":
            try:
                from app.services.telegram_web_collector import sync_public_channels
                await sync_public_channels()
            except Exception as e:
                logger.warning(f"Error syncing telegram source #{source_id}: {e}")
        else:
            await asyncio.to_thread(sync_all_rss_sources)
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/bulk_import")
@router.post("/bulk-import")
async def bulk_import_submit(
    request: Request,
    raw_channels: Optional[str] = Form(None),
    channels_text: Optional[str] = Form(None),
    topic_id: Optional[str] = Form(None),
    priority: Optional[str] = Form("NORMAL"),
    import_file: Optional[UploadFile] = File(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    result = BulkImportResult()
    t_id = int(topic_id) if topic_id and topic_id.isdigit() else None
    pri = (priority or "NORMAL").upper()

    # 1. Process uploaded file if provided
    if import_file and import_file.filename:
        try:
            content = await import_file.read()
            if content:
                rows = parse_import_file(import_file.filename, content)
                if rows:
                    file_res = import_rows(db, rows, default_topic_id=t_id, default_priority=pri)
                    result.total += file_res.total
                    result.added += file_res.added
                    result.duplicates += file_res.duplicates
                    result.invalid += file_res.invalid
                    result.rejected += file_res.rejected
                    result.details.extend(file_res.details)
        except Exception as fe:
            logger.error(f"Error parsing bulk import file: {fe}")

    # 2. Process text area channels
    text = (raw_channels or channels_text or "").strip()
    if text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            text_res = bulk_import_channels(db, lines, topic_id=t_id, default_priority=pri)
            result.total += text_res.total
            result.added += text_res.added
            result.duplicates += text_res.duplicates
            result.invalid += text_res.invalid
            result.rejected += text_res.rejected
            result.details.extend(text_res.details)

    sources = db.query(SourceChannel).order_by(SourceChannel.id.asc()).all()
    topics = db.query(Topic).order_by(Topic.name.asc()).all()
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    post_counts = {}
    for s in sources:
        total = db.query(func.count(RawPost.id)).filter(RawPost.source_id == s.id).scalar() or 0
        today = db.query(func.count(RawPost.id)).filter(RawPost.source_id == s.id, RawPost.created_at >= today_start).scalar() or 0
        post_counts[s.id] = (total, today)

    return templates.TemplateResponse("sources.html", {
        "request": request,
        "current_user": user,
        "sources": sources,
        "topics": topics,
        "post_counts": post_counts,
        "import_result": result.to_dict(),
    })


@router.post("/sync-rss")
async def sync_rss_endpoint(user: User = Depends(get_current_user)):
    await asyncio.to_thread(sync_all_rss_sources)
    try:
        from app.services.web_news_collector import sync_web_sources_async
        await sync_web_sources_async()
    except Exception as e:
        logger.warning(f"Web news sync error: {e}")
    try:
        from app.services.telegram_web_collector import sync_public_channels
        await sync_public_channels()
    except Exception as e:
        logger.warning(f"Telegram web collector sync error: {e}")
    return RedirectResponse(url="/sources", status_code=303)
