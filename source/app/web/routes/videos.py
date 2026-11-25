from typing import Optional
from fastapi import APIRouter, Request, Depends, Query
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import GeneratedVideo, MediaItem, SourceChannel, User, RawPost
from app.web.templating import templates
from app.web.auth import get_current_user

router = APIRouter(prefix="/videos", tags=["videos"])


@router.get("")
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
    sources = db.query(SourceChannel).filter(SourceChannel.is_active == True).all()

    items = []
    generated = []
    total_count = 0
    s_id = int(source_id) if source_id and str(source_id).strip().isdigit() else None
    limit = 60
    page_num = max(1, page)
    offset = (page_num - 1) * limit

    if tab == "source":
        q = db.query(MediaItem)
        if s_id:
            q = q.join(RawPost, MediaItem.raw_post_id == RawPost.id).filter(RawPost.source_id == s_id)
        if media != "all":
            q = q.filter(MediaItem.media_type == media)
        total_count = q.count()
        items = q.order_by(MediaItem.id.desc()).offset(offset).limit(limit).all()
    else:
        q = db.query(GeneratedVideo)
        if s_id:
            q = q.join(RawPost, GeneratedVideo.raw_post_id == RawPost.id).filter(RawPost.source_id == s_id)
        if state != "all":
            q = q.filter(GeneratedVideo.status == state)
        total_count = q.count()
        generated = q.order_by(GeneratedVideo.id.desc()).offset(offset).limit(limit).all()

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
            "has_next": has_next,
            "can_edit": can_edit,
            "pending_marker": "pending",
            "items": items,
            "generated": generated,
            "videos": items if tab == "source" else generated,
            "sources": sources,
        }
    )
