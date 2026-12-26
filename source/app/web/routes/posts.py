import json
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import urlencode, urlparse
from fastapi import APIRouter, Request, Depends, Form, Query, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import and_, func, or_

from app.config import resolve_media_path
from app.database import get_db
from app.models import MediaItem, RawPost, SourceChannel, Topic, User, WorkflowStatus, RawPostStatus, GeneratedVideo, PublishTarget, WorkflowAuditLog, VoiceJob, RawPostEditHistory, ActionLog
from app.web.templating import templates
from app.web.auth import get_current_user
from app.services.editorial_workflow import (claim_post_atomic, update_post_status,
    editorial_revision, save_editorial_content, EditorialConflict)
from app.services.multi_platform_publisher import PUBLISHABLE_STATUSES
from app.services.publish_platforms import PUBLISH_PLATFORMS, get_publish_target_metadata

router = APIRouter(prefix="", tags=["posts"])


def _review_video(db: Session, post_id: int, video_id: Optional[int] = None):
    query = db.query(GeneratedVideo).filter_by(raw_post_id=post_id, status="ready")
    if video_id is not None:
        video = query.filter_by(id=video_id).first()
        if video is None or resolve_media_path(str(video.file_path or ""), media_only=True) is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy video đã chọn của bài viết")
        return video
    for video in query.order_by(GeneratedVideo.id.desc()).all():
        if resolve_media_path(str(video.file_path or ""), media_only=True) is not None:
            return video
    return None


def _review_url(db: Session, post_id: int, video_id: Optional[int] = None, return_to: str = ""):
    params = {}
    if video_id is not None:
        _review_video(db, post_id, video_id)
        params["video_id"] = video_id
    # A breadcrumb may only return to this app's article list.
    parsed = urlparse(return_to)
    if not parsed.scheme and not parsed.netloc and parsed.path in ("/feed", "/posts"):
        params["return_to"] = return_to
    return f"/posts/{post_id}" + ("?" + urlencode(params) if params else "")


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
    query = db.query(RawPost).filter(RawPost.deleted_at.is_(None))

    if assignee == "me":
        query = query.filter(RawPost.assigned_to == user.id)
    elif assignee == "none":
        query = query.filter(RawPost.assigned_to.is_(None))
    elif assignee and assignee.isdigit():
        query = query.filter(RawPost.assigned_to == int(assignee))

    if status and status != "all":
        if status == "active":
            query = query.filter(
                or_(RawPost.status.is_(None), RawPost.status != RawPostStatus.DUPLICATE.value),
                (
                (RawPost.workflow_status.is_(None)) |
                (RawPost.workflow_status.notin_([
                    WorkflowStatus.COMPLETED.value,
                    WorkflowStatus.ARCHIVED.value,
                    WorkflowStatus.REJECTED.value,
                    WorkflowStatus.SKIPPED.value
                ]))
                )
            )
        elif status == WorkflowStatus.NEW.value:
            query = query.filter(or_(
                and_(RawPost.status == RawPostStatus.NEW.value, RawPost.workflow_status == WorkflowStatus.NEW.value),
                and_(RawPost.status == RawPostStatus.NEW.value,
                     RawPost.workflow_status == WorkflowStatus.CLAIMED.value,
                     RawPost.assigned_to.is_(None)),
            ))
        elif status == WorkflowStatus.CLAIMED.value:
            query = query.filter(
                RawPost.workflow_status == WorkflowStatus.CLAIMED.value,
                ~and_(RawPost.status == RawPostStatus.NEW.value, RawPost.assigned_to.is_(None)),
            )
        elif status in [s.value for s in WorkflowStatus]:
            query = query.filter(RawPost.workflow_status == status)
        else:
            query = query.filter((RawPost.status == status) | (RawPost.workflow_status == status))

    if source_id and source_id.isdigit():
        query = query.filter(RawPost.source_channel_id == int(source_id))

    t_id = int(topic_id) if topic_id and topic_id.isdigit() else None
    if t_id:
        topic_sources = db.query(TopicSource.source_channel_id).filter_by(topic_id=t_id)
        query = query.filter(RawPost.source_channel_id.in_(topic_sources))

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
        term = q.strip()
        fields = (RawPost.title, RawPost.original_text, RawPost.edited_text,
                  RawPost.ai_translation, RawPost.article_text, RawPost.source_url)
        query = query.filter(or_(*(field.contains(term, autoescape=True) for field in fields)))

    total = query.with_entities(func.count(RawPost.id)).scalar()
    limit = 25
    total_pages = max(1, (total + limit - 1) // limit)
    page = min(max(1, page), total_pages)
    posts = query.options(
        joinedload(RawPost.source_channel).load_only(SourceChannel.title),
        joinedload(RawPost.assigned_user).load_only(User.full_name),
        selectinload(RawPost.media_items).load_only(MediaItem.id, MediaItem.raw_post_id),
    ).order_by(RawPost.created_at.desc(), RawPost.id.desc()).offset((page - 1) * limit).limit(limit).all()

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
        return urlencode(params)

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
        "pending": "Chờ Xử Lý",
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
        "has_next": page < total_pages,
        "page_qs": page_qs,
        "f": f,
        "status_labels": status_labels,
        "sources": sources,
        "topics": topics,
        "users": users,
        "staff": users,
        "selected_topic_id": t_id,
        "can_claim": user.role_slug in ("admin", "lead", "editor"),
    })


@router.get("/api/posts/{post_id}")
def post_detail_json(
    post_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    post = db.query(RawPost).filter_by(id=post_id).first()
    if not post or post.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    return {"ok": True, "post": {
        "id": post.id, "title": post.title,
        "edited_text": post.edited_text,
        "resolved_text": post.resolved_text,
        "editorial_notes": post.editorial_notes, "revision": editorial_revision(post),
        "workflow_status": post.workflow_status,
    }}


@router.get("/posts/{post_id}")
def post_detail_view(
    post_id: int,
    request: Request,
    msg: Optional[str] = Query(None),
    err: Optional[str] = Query(None),
    video_id: Optional[int] = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    post = db.query(RawPost).filter(
        RawPost.id == post_id,
        RawPost.deleted_at.is_(None),
    ).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    publish_targets = db.query(PublishTarget).filter_by(is_active=True).all()
    latest_video = _review_video(db, post_id, video_id)
    latest_video_unavailable = (
        latest_video is None
        and db.query(GeneratedVideo).filter_by(raw_post_id=post_id, status="ready").count() > 0
    )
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
            voice_audio_rel = str(resolved_vid)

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
    can_edit = (user.role_slug in ("admin", "lead") or (is_owner and user.role_slug == "editor"))
    can_approve = is_lead
    can_assign = is_lead
    can_claim = user.role_slug in ("admin", "lead", "editor")
    can_skip = user.role_slug in ("admin", "lead", "monitor")
    can_publish = (post.deleted_at is None and post.status not in ("duplicate", "rejected")
                   and post.workflow_status in ("approved", "completed"))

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
    for media_item in post.media_items or []:
        media_item.local_media_available = (
            resolve_media_path(str(media_item.file_path or ""), media_only=True) is not None
        )
        file_path = (media_item.file_path or "").strip()
        media_item.remote_media_url = (
            file_path if file_path.lower().startswith(("http://", "https://")) else (media_item.remote_url or "")
        )

    from app.services.ai_media import MEDIA_AI_ACTIONS
    from app.services.one_click_video import RunStore
    narration_runs = []
    for manifest in RunStore().root.glob("*/manifest.json"):
        try:
            run = json.loads(manifest.read_text(encoding="utf-8"))
            if run.get("post_id") == post.id and run.get("user_id") == user.id and (manifest.parent / "02-narration.txt").is_file():
                narration_runs.append({"id": run["id"], "updated_at": run.get("updated_at", ""), "status": run.get("status", "")})
        except (OSError, ValueError):
            continue
    narration_runs.sort(key=lambda item: item["updated_at"], reverse=True)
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
        "can_claim": can_claim,
        "can_skip": can_skip,
        "is_owner": is_owner,
        "is_admin": is_admin,
        "flash_msg": msg,
        "flash_err": err,
        "ai_media": ai_media,
        "media_ai_actions": media_ai_actions,
        "msg": msg,
        "err": err,
        "publish_targets": publish_targets,
        "publish_platforms": PUBLISH_PLATFORMS,
        "publish_metadata": {t.id: get_publish_target_metadata(t) for t in publish_targets},
        "latest_video": latest_video,
        "latest_video_unavailable": latest_video_unavailable,
        "selected_video_id": latest_video.id if latest_video else None,
        "latest_script": latest_script,
        "last_feedback": last_feedback,
        "staff": staff,
        "voice_jobs": voice_jobs,
        "voice_audio_rel": voice_audio_rel,
        "voice_file": voice_file,
        "latest_ai_script": latest_ai_script,
        "editorial_revision": editorial_revision(post),
        "narration_runs": narration_runs[:10],
    })


@router.post("/posts/{post_id}/claim")
def claim_post_action(post_id: int, video_id: Optional[int] = Query(None), return_to: str = Query(""),
                      user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.role_slug not in ("admin", "lead", "editor"):
        return RedirectResponse(
            url="/feed?" + urlencode({"err": "Bạn không có quyền nhận xử lý bài viết"}),
            status_code=303,
        )
    post = db.query(RawPost).filter_by(id=post_id).first()
    if not post or post.deleted_at is not None or post.workflow_display_status != WorkflowStatus.NEW.value:
        return RedirectResponse(
            url="/feed?" + urlencode({"err": "Bài viết không còn ở trạng thái chờ nhận xử lý"}),
            status_code=303,
        )
    review_url = _review_url(db, post_id, video_id, return_to)
    if not claim_post_atomic(post_id, user.id):
        return RedirectResponse(
            url="/feed?" + urlencode({"err": "Bài viết đã được người khác nhận xử lý"}),
            status_code=303,
        )
    return RedirectResponse(url=review_url, status_code=303)


@router.post("/posts/{post_id}/status")
async def update_status_action(
    post_id: int,
    status: str = Form(...),
    notes: str = Form(""),
    expected_revision: Optional[str] = Form(None),
    return_to: str = Query(""),
    published_url: str = Form(""),
    video_id: Optional[int] = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    review_url = _review_url(db, post_id, video_id, return_to)
    from app.models import WorkflowStatus
    valid_statuses = {s.value for s in WorkflowStatus}
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Trạng thái không hợp lệ: {status}")
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if not post or post.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    role = user.role_slug
    is_lead = role in ("admin", "lead")
    can_work = post.assigned_to == user.id or is_lead
    if status == "approved" and not is_lead:
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được duyệt bài")
    if status == "skipped":
        if role not in ("admin", "lead", "monitor"):
            raise HTTPException(status_code=403, detail="Bạn không có quyền bỏ qua bài viết")
        if post.workflow_status not in ("new", "claimed") or (post.workflow_status == "claimed" and not can_work):
            raise HTTPException(status_code=409, detail="Bài viết không thể bỏ qua ở trạng thái hiện tại")
    elif role not in ("admin", "lead") and (not can_work or role != "editor"):
        raise HTTPException(status_code=403, detail="Bạn không có quyền cập nhật trạng thái bài viết này")

    current = post.workflow_status or "new"
    transitions = {
        "new": {"rejected", "skipped"},
        "claimed": {"verifying", "editing", "new", "rejected", "skipped"},
        "verifying": {"editing", "claimed", "rejected"},
        "editing": {"reviewing", "claimed", "rejected"},
        "reviewing": {"approved", "editing"},
        "approved": {"completed"},
        "rejected": {"new"},
        "skipped": {"new"},
        "archived": {"new"},
    }
    if status not in transitions.get(current, set()):
        raise HTTPException(status_code=409, detail="Bài viết không thể chuyển sang trạng thái đã chọn")
    if current == "reviewing" and status == "editing" and role not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được trả bài về sửa")
    if status == "completed":
        parsed_url = urlparse((published_url or "").strip())
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise HTTPException(status_code=422, detail="Cần nhập đường dẫn bài đã đăng hợp lệ")
    if status == "rejected" and not notes.strip():
        raise HTTPException(status_code=422, detail="Cần ghi lý do bác bỏ")
    if status == "editing" and current == "reviewing" and not notes.strip():
        raise HTTPException(status_code=422, detail="Cần ghi nhận xét yêu cầu sửa")

    try:
        update_post_status(post_id, status, user_id=user.id, note=notes.strip(),
                           published_url=published_url.strip() if status == "completed" else None,
                           expected_revision=expected_revision or editorial_revision(post))
    except EditorialConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    db.expire(post)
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
    return RedirectResponse(url=review_url, status_code=303)


@router.post("/posts/{post_id}/assign")
async def assign_post_action(
    post_id: int,
    assignee_id: int = Form(...),
    notes: Optional[str] = Form(None),
    video_id: Optional[int] = Query(None),
    return_to: str = Query(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if user.role_slug not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được phân công bài viết")
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if not post or post.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    review_url = _review_url(db, post_id, video_id, return_to)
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
    return RedirectResponse(url=review_url, status_code=303)


@router.post("/posts/{post_id}/edit")
@router.post("/posts/{post_id}/save")
@router.post("/api/posts/{post_id}/save-editor")
async def save_edited_text_action(
    post_id: int,
    request: Request,
    video_id: Optional[int] = Query(None),
    return_to: str = Query(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if not post or post.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    if user.role_slug not in ("admin", "lead") and (user.role_slug != "editor" or post.assigned_to != user.id):
        raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa bài viết này")
    review_url = _review_url(db, post_id, video_id, return_to)
    content_type = request.headers.get("content-type", "")
    edited_text = None
    editorial_notes = None
    expected_revision = None

    if "application/json" in content_type:
        try:
            body = await request.json()
            edited_text = body.get("edited_text")
            editorial_notes = body.get("editorial_notes")
            expected_revision = body.get("expected_revision")
        except (ValueError, AttributeError):
            raise HTTPException(422, "Dữ liệu lưu không hợp lệ")
    else:
        form = await request.form()
        edited_text = form.get("edited_text")
        editorial_notes = form.get("editorial_notes")
        expected_revision = form.get("expected_revision")

    if not isinstance(edited_text, str) or (editorial_notes is not None and not isinstance(editorial_notes, str)):
        raise HTTPException(422, "Cần nội dung văn bản hợp lệ; bản cũ chưa bị thay đổi")
    try:
        result = save_editorial_content(db, post, user.id, edited_text, editorial_notes, expected_revision)
    except EditorialConflict as exc:
        db.rollback()
        db.refresh(post)
        return JSONResponse({"ok": False, "success": False, "conflict": True, "error": str(exc),
                             "draft": {"edited_text": edited_text, "editorial_notes": editorial_notes,
                                       "expected_revision": expected_revision},
                             "current": {"edited_text": post.edited_text, "editorial_notes": post.editorial_notes,
                                         "revision": editorial_revision(post)}}, status_code=409)

    if "application/json" in content_type or request.headers.get("accept") == "application/json":
        return JSONResponse(result)
    return RedirectResponse(url=review_url, status_code=303)


async def _editor_draft(post_id: int, request: Request, user: User, db: Session):
    """Private, per-tab recovery. Drafts never change editorial/approval state."""
    import re
    from app.models import AppSetting
    post = db.query(RawPost).filter_by(id=post_id).first()
    if not post or post.deleted_at:
        raise HTTPException(404, "Không tìm thấy bài viết")
    if user.role_slug not in ("admin", "lead") and (user.role_slug != "editor" or post.assigned_to != user.id):
        raise HTTPException(403, "Bạn không có quyền lưu nháp bài viết này")
    tab = request.query_params.get("tab", "default")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tab):
        raise HTTPException(422, "Mã cửa sổ không hợp lệ")
    key = f"editor_draft:{user.id}:{post_id}:{tab}"
    row = db.query(AppSetting).filter_by(key=key).first()
    if request.method == "GET":
        return {"success": True, "draft": json.loads(row.value) if row and row.value else None}
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("edited_text"), str) or not isinstance(body.get("editorial_notes", ""), str):
        raise HTTPException(422, "Bản nháp không hợp lệ")
    if len(body["edited_text"]) > 500000:
        raise HTTPException(422, "Bản nháp vượt giới hạn 500.000 ký tự")
    value = json.dumps({"edited_text": body["edited_text"], "editorial_notes": body.get("editorial_notes", ""),
                        "expected_revision": body.get("expected_revision"),
                        "saved_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()
    return {"success": True, "draft_saved": True}


@router.get("/api/posts/{post_id}/editor-draft")
async def editor_draft_get(post_id: int, request: Request, user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    return await _editor_draft(post_id, request, user, db)


@router.post("/api/posts/{post_id}/editor-draft")
async def editor_draft_post(post_id: int, request: Request, user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    return await _editor_draft(post_id, request, user, db)
