import logging
from typing import Annotated, Literal, Optional
from urllib.parse import urlsplit
from fastapi import APIRouter, Request, Depends, Query, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session, joinedload
from app.config import resolve_media_path
from app.database import get_db
from app.models import GeneratedVideo, MediaItem, SourceChannel, User, RawPost
from app.web.templating import templates
from app.web.auth import get_current_user, require_editor

router = APIRouter(tags=["videos"])
logger = logging.getLogger(__name__)


class VideoDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tab: Literal["generated", "source"]
    ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list, max_length=2000)
    delete_all: StrictBool = False
    confirm: StrictBool = False


@router.post("/api/videos/delete")
def delete_videos(request: Request, body: VideoDeleteRequest,
                  user: User = Depends(require_editor), db: Session = Depends(get_db)):
    origin = request.headers.get("origin")
    if origin:
        try:
            parsed = urlsplit(origin)
            same_origin = (parsed.scheme, parsed.netloc) == (request.url.scheme, request.url.netloc)
        except ValueError:
            same_origin = False
        if not same_origin:
            raise HTTPException(status_code=403, detail="Yêu cầu xóa phải được gửi từ iNew.")
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Vui lòng xác nhận trước khi xóa video.")
    if body.delete_all == bool(body.ids):
        raise HTTPException(status_code=400, detail="Chọn danh sách mục hoặc xóa toàn bộ một tab.")
    from app.services.video_library import delete_library_entries
    try:
        return delete_library_entries(db, tab=body.tab, ids=body.ids,
                                      delete_all=body.delete_all, actor_id=user.id)
    except Exception:
        logger.exception("Video library deletion failed for user %s", user.id)
        raise HTTPException(status_code=500, detail="Chưa xóa được video. Dữ liệu đã được giữ lại; vui lòng thử lại.")


def _has_local_media(item: MediaItem) -> bool:
    local_path = resolve_media_path(str(item.file_path or ""), media_only=True)
    return local_path is not None


@router.get("/videos")
def videos_view(
    request: Request,
    tab: str = Query("generated"),
    media: str = Query("all"),
    state: str = Query("all"),
    source_id: Optional[str] = Query(None),
    page: int = Query(1),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    tab = tab if tab in ("source", "generated") else "generated"
    sources = db.query(SourceChannel).filter(SourceChannel.is_active == True).all()

    if tab == "generated":
        # Source-only filters must not hide generated videos when switching tabs.
        state = state if state in ("ready", "failed", "processing") else "all"
        media = "all"
    else:
        media = media if media in ("video", "photo") else "all"
        state = state if state in ("downloaded", "pending") else "all"

    items = []
    generated = []
    total_count = 0
    try:
        s_id = int(str(source_id).strip()) if source_id else None
    except (TypeError, ValueError):
        s_id = None
    if s_id is not None and not 0 < s_id <= 9223372036854775807:
        s_id = None
    limit = 60
    page_num = max(1, page)
    offset = (page_num - 1) * limit
    library_total = db.query(MediaItem if tab == "source" else GeneratedVideo).count()

    if tab == "source":
        q = db.query(MediaItem).options(
            joinedload(MediaItem.raw_post)
            .load_only(RawPost.original_text, RawPost.created_at, RawPost.deleted_at,
                       RawPost.source_url, RawPost.source_channel_id)
            .joinedload(RawPost.source_channel).load_only(SourceChannel.title, SourceChannel.source_type)
        )
        if s_id:
            q = q.join(RawPost, MediaItem.raw_post_id == RawPost.id).filter(RawPost.source_id == s_id)
        if media != "all":
            q = q.filter(MediaItem.media_type == media)
        if state in ("downloaded", "pending"):
            from app.services.media_catalog import MediaAvailability, refresh_availability
            refresh_availability(db)
            q = q.join(MediaAvailability, MediaAvailability.media_id == MediaItem.id).filter(
                MediaAvailability.available == (state == "downloaded")
            )
            total_count = q.count()
            page_num = min(page_num, max(1, (total_count + limit - 1) // limit))
            offset = (page_num - 1) * limit
            items = q.order_by(MediaItem.id.desc()).offset(offset).limit(limit).all()
            for item in items:
                item.local_media_available = state == "downloaded"
        else:
            total_count = q.count()
            page_num = min(page_num, max(1, (total_count + limit - 1) // limit))
            offset = (page_num - 1) * limit
            items = q.order_by(MediaItem.id.desc()).offset(offset).limit(limit).all()
            for item in items:
                item.local_media_available = _has_local_media(item)
    else:
        q = db.query(GeneratedVideo).options(
            joinedload(GeneratedVideo.raw_post)
            .load_only(RawPost.deleted_at, RawPost.source_channel_id)
            .joinedload(RawPost.source_channel).load_only(SourceChannel.title)
        )
        if s_id:
            q = q.join(RawPost, GeneratedVideo.raw_post_id == RawPost.id).filter(RawPost.source_id == s_id)
        if state != "all":
            if state == "processing":
                q = q.filter(GeneratedVideo.status.in_(("pending", "queued", "processing", "running", "rendering")))
            else:
                q = q.filter(GeneratedVideo.status == state)
        total_count = q.count()
        page_num = min(page_num, max(1, (total_count + limit - 1) // limit))
        offset = (page_num - 1) * limit
        generated = q.order_by(GeneratedVideo.id.desc()).offset(offset).limit(limit).all()
        for video in generated:
            video.local_media_available = resolve_media_path(str(video.file_path or ""), media_only=True) is not None

    total_pages = max(1, (total_count + limit - 1) // limit)
    has_next = page_num < total_pages
    can_edit = bool(user and (user.role in ("admin", "lead", "editor") or getattr(user.role, "slug", "") in ("admin", "lead", "editor")))

    return templates.TemplateResponse(
        "videos.html",
        {
            "request": request,
            "current_user": user,
            "tab": tab,
            "media": media,
            "state": state,
            "source_id": s_id,
            "page": page_num,
            "total_pages": total_pages,
            "current_page": page_num,
            "total": total_count,
            "library_total": library_total,
            "has_next": has_next,
            "can_edit": can_edit,
            "pending_marker": "pending",
            "items": items,
            "generated": generated,
            "videos": items if tab == "source" else generated,
            "sources": sources,
        }
    )
