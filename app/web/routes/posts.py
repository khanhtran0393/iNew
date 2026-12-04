import json
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import urlencode
from fastapi import APIRouter, Request, Depends, Form, Query, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.config import resolve_media_path
from app.database import get_db
from app.models import RawPost, SourceChannel, Topic, User, WorkflowStatus, RawPostStatus, GeneratedVideo, PublishTarget, WorkflowAuditLog, VoiceJob, RawPostEditHistory, ActionLog
from app.web.templating import templates
from app.web.auth import get_current_user
from app.services.editorial_workflow import claim_post_atomic, update_post_status
from app.services.multi_platform_publisher import PUBLISHABLE_STATUSES

router = APIRouter(prefix="", tags=["posts"])


@router.get("/my_posts")
def my_posts_shortcut():
    return RedirectResponse(url="/posts?assignee=me&status=active", status_code=303)


@router.get("/feed")
@router.get("/posts")
def news_feed_view(
    request: Request,
    page: int = Query(1),
    assignee: str = Query(""),
    status: str = Query(""),
    source_id: str = Query(""),
    topic_id: str = Query(""),
    media: str = Query(""),
    q: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from app.models import TopicSource
    query = db.query(RawPost)

    if assignee == "me":
        query = query.filter(RawPost.assigned_to == user.id)
    elif assignee == "none":
        query = query.filter(RawPost.assigned_to.is_(None))
    elif assignee and assignee.isdigit():
        query = query.filter(RawPost.assigned_to == int(assignee))

    if status and status != "all":
        if status == "active":
            query = query.filter(
                (RawPost.workflow_status.is_(None)) |
                (RawPost.workflow_status.notin_([
                    WorkflowStatus.COMPLETED.value,
                    WorkflowStatus.ARCHIVED.value,
                    WorkflowStatus.REJECTED.value,
                    WorkflowStatus.SKIPPED.value
                ]))
            )
        elif status in [s.value for s in WorkflowStatus]:
            query = query.filter(RawPost.workflow_status == status)
        else:
            query = query.filter((RawPost.status == status) | (RawPost.workflow_status == status))

    if source_id and source_id.isdigit():
        query = query.filter(RawPost.source_channel_id == int(source_id))

    t_id = int(topic_id) if topic_id and topic_id.isdigit() else None
    if t_id:
        topic_srcs = db.query(TopicSource.source_channel_id).filter_by(topic_id=t_id).all()
        src_ids = [ts[0] for ts in topic_srcs]
        if src_ids:
            query = query.filter(RawPost.source_channel_id.in_(src_ids))
        else:
            query = query.filter(RawPost.source_channel_id == -1)

    if media == "yes":
        query = query.filter(RawPost.has_media)
    elif media == "no":
        query = query.filter(~RawPost.has_media)

    if date_from:
        try:
            d_from = datetime.fromisoformat(date_from)
            if d_from.tzinfo is not None:
                d_from = d_from.astimezone(timezone.utc).replace(tzinfo=None)
            query = query.filter(RawPost.created_at >= d_from)
        except Exception:
            pass
    if date_to:
        try:
            d_to = datetime.fromisoformat(date_to)
            if d_to.tzinfo is not None:
                d_to = d_to.astimezone(timezone.utc).replace(tzinfo=None)
            d_to = d_to + timedelta(days=1)
            query = query.filter(RawPost.created_at < d_to)
        except Exception:
            pass

    if q.strip():
        query = query.filter(RawPost.title.contains(q.strip()) | RawPost.original_text.contains(q.strip()))

    total = query.count()
    limit = 25
    offset = max(0, (page - 1) * limit)
    posts = query.order_by(RawPost.created_at.desc()).offset(offset).limit(limit).all()

    f = {
        "assignee": assignee,
        "status": status,
        "source_id": source_id,
        "topic_id": topic_id,
        "media": media,
        "q": q,
        "date_from": date_from,
        "date_to": date_to,
    }

    def page_qs(target_page: int) -> str:
        params = {k: v for k, v in f.items() if v}
        params["page"] = str(target_page)
        return "?" + urlencode(params)

    status_labels = {
        "new": "Tin Mới",
        "duplicate": "Trùng Lặp",
        "ready": "Sẵn Sàng",
        "claimed": "Đã Nhận",
        "editing": "Đang Biên Tập",
        "approved": "Đã Duyệt",
        "completed": "Hoàn Thành",
        "archived": "Lưu Trữ",
    }

    sources = db.query(SourceChannel).filter(SourceChannel.is_active == True).all()
    topics = db.query(Topic).all()
    users = db.query(User).filter(User.is_active == True).all()

    return templates.TemplateResponse("feed.html", {
        "request": request,
        "current_user": user,
        "posts": posts,
        "total": total,
        "page": page,
        "page_qs": page_qs,
        "f": f,
        "status_labels": status_labels,
        "sources": sources,
        "topics": topics,
        "users": users,
        "staff": users,
        "selected_topic_id": t_id,
    })


@router.get("/posts/{post_id}")
def post_detail_view(
    post_id: int,
    request: Request,
    msg: Optional[str] = Query(None),
    err: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    publish_targets = db.query(PublishTarget).filter_by(is_active=True).all()
    latest_video = db.query(GeneratedVideo).filter_by(raw_post_id=post_id, status="ready").order_by(GeneratedVideo.id.desc()).first()
    latest_script = None
    if latest_video and latest_video.script_json:
        try:
            latest_script = json.loads(latest_video.script_json)
        except Exception:
            pass

    last_feedback = db.query(WorkflowAuditLog).filter_by(raw_post_id=post_id).order_by(WorkflowAuditLog.id.desc()).first()
    staff = db.query(User).filter_by(is_active=True).all()
    voice_jobs = db.query(VoiceJob).filter_by(raw_post_id=post_id).order_by(VoiceJob.id.desc()).all()

    is_owner = (post.assigned_to == user.id)
    can_work = is_owner or (user.role_slug in ("admin", "lead"))

    voice_audio_rel = ""
    voice_file = None
    if latest_video and latest_video.file_path:
        resolved_vid = resolve_media_path(latest_video.file_path, media_only=True)
        if resolved_vid and resolved_vid.exists():
            voice_file = str(resolved_vid)
            voice_audio_rel = resolved_vid.name

    # Fetch latest AI assist result for reload persistence
    latest_ai_log = db.query(ActionLog).filter(
        ActionLog.entity_type == "raw_post",
        ActionLog.entity_id == post_id,
        ActionLog.action == "ai_assist"
    ).order_by(ActionLog.id.desc()).first()
    latest_ai_script = latest_ai_log.details if latest_ai_log else None

    user_role_slug = getattr(user.role, "slug", str(user.role)) if user.role else "editor"
    is_admin = (user_role_slug == "admin")
    is_lead = (user_role_slug in ("admin", "lead"))
    can_edit = can_work
    can_approve = is_lead
    can_assign = is_lead
    can_publish = (post.status in PUBLISHABLE_STATUSES) or (post.workflow_status in PUBLISHABLE_STATUSES)

    status_labels = {
        "new": "Tin Mới",
        "duplicate": "Trùng Lặp",
        "ready": "Sẵn Sàng",
        "claimed": "Đã Nhận",
        "verifying": "Đang Xác Minh",
        "editing": "Đang Biên Tập",
        "reviewing": "Chờ Duyệt",
        "pending_review": "Chờ Duyệt",
        "approved": "Đã Duyệt",
        "rejected": "Bác Bỏ",
        "skipped": "Bỏ Qua",
        "completed": "Hoàn Thành",
        "archived": "Lưu Trữ",
    }

    ai_media = [m for m in (post.media_items or []) if m.media_type in ("image", "video", "photo")]

    from app.services.ai_media import MEDIA_AI_ACTIONS
    media_ai_actions = {
        k: {
            "label": v.get("title", k),
            "media": v["media_type"].value if hasattr(v["media_type"], "value") else str(v["media_type"]),
            "title": v.get("title", k)
        }
        for k, v in MEDIA_AI_ACTIONS.items()
    }

    return templates.TemplateResponse("post_detail.html", {
        "request": request,
        "current_user": user,
        "post": post,
        "status_labels": status_labels,
        "can_approve": can_approve,
        "can_assign": can_assign,
        "can_publish": can_publish,
        "can_edit": can_edit,
        "can_work": can_work,
        "is_owner": is_owner,
        "is_admin": is_admin,
        "flash_msg": msg,
        "flash_err": err,
        "ai_media": ai_media,
        "media_ai_actions": media_ai_actions,
        "msg": msg,
        "err": err,
        "publish_targets": publish_targets,
        "latest_video": latest_video,
        "latest_script": latest_script,
        "last_feedback": last_feedback,
        "staff": staff,
        "voice_jobs": voice_jobs,
        "voice_audio_rel": voice_audio_rel,
        "voice_file": voice_file,
        "latest_ai_script": latest_ai_script,
    })


@router.post("/posts/{post_id}/claim")
def claim_post_action(post_id: int, user: User = Depends(get_current_user)):
    claim_post_atomic(post_id, user.id)
    return RedirectResponse(url=f"/posts/{post_id}", status_code=303)


@router.post("/posts/{post_id}/status")
async def update_status_action(
    post_id: int,
    status: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from app.models import WorkflowStatus
    valid_statuses = {s.value for s in WorkflowStatus}
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Trạng thái không hợp lệ: {status}")
    if user.role_slug not in ("admin", "lead"):
        post = db.query(RawPost).filter(RawPost.id == post_id).first()
        if not post or post.assigned_to != user.id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền cập nhật trạng thái bài viết này")
    update_post_status(post_id, status, user_id=user.id)
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if post and post.assigned_to and post.assigned_to != user.id:
        assigned_user = db.query(User).filter(User.id == post.assigned_to).first()
        if assigned_user and assigned_user.telegram_id:
            try:
                from app.services.staff_notify import notify_user
                await notify_user(
                    assigned_user,
                    f"📌 [Cập Nhật Trạng Thái] Bài #{post.id} ({post.title or ''}) đã chuyển sang: {status} bởi {user.username}."
                )
            except Exception:
                pass
    return RedirectResponse(url=f"/posts/{post_id}", status_code=303)


@router.post("/posts/{post_id}/assign")
async def assign_post_action(
    post_id: int,
    assignee_id: int = Form(...),
    notes: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if post:
        post.assigned_user_id = assignee_id
        if post.workflow_status in (WorkflowStatus.CLAIMED.value, "new"):
            post.workflow_status = WorkflowStatus.CLAIMED.value
        if notes:
            post.editorial_notes = (post.editorial_notes or "") + f"\n[Giao việc bởi {user.username}]: {notes}"

        audit = WorkflowAuditLog(
            raw_post_id=post_id,
            user_id=user.id,
            action=f"assigned_to_user_{assignee_id}",
            note=notes or ""
        )
        db.add(audit)
        db.commit()

        assignee = db.query(User).filter(User.id == assignee_id).first()
        if assignee and assignee.telegram_id:
            try:
                from app.services.staff_notify import notify_user
                await notify_user(
                    assignee,
                    f"📋 [Phân Công Bài Viết] Bạn được giao biên tập bài #{post.id}: {post.title or (post.cleaned_text or '')[:80]}"
                )
            except Exception:
                pass
    return RedirectResponse(url=f"/posts/{post_id}", status_code=303)


@router.post("/posts/{post_id}/edit")
@router.post("/posts/{post_id}/save")
@router.post("/api/posts/{post_id}/save-editor")
async def save_edited_text_action(
    post_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    content_type = request.headers.get("content-type", "")
    edited_text = ""
    editorial_notes = None

    if "application/json" in content_type:
        try:
            body = await request.json()
            edited_text = body.get("edited_text", "")
            editorial_notes = body.get("editorial_notes")
        except Exception:
            pass
    else:
        form = await request.form()
        edited_text = form.get("edited_text", "")
        editorial_notes = form.get("editorial_notes")

    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if post:
        old_text = post.edited_text
        if edited_text is not None:
            post.edited_text = edited_text
        if editorial_notes is not None:
            post.editorial_notes = editorial_notes

        if post.workflow_status == "new":
            post.workflow_status = "editing"
            post.assigned_to = user.id

        if old_text != edited_text:
            hist = RawPostEditHistory(
                raw_post_id=post_id,
                user_id=user.id,
                old_text=old_text,
                new_text=edited_text or ""
            )
            db.add(hist)
        db.commit()

    if "application/json" in content_type or request.headers.get("accept") == "application/json":
        return JSONResponse({"ok": True, "success": True, "post_id": post_id, "edited_text": edited_text})
    return RedirectResponse(url=f"/posts/{post_id}", status_code=303)
