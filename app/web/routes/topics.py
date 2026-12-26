from typing import Optional
import re
from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import Topic, User, EditorialGroup, AppSetting, AiApiKey
from app.web.templating import templates
from app.web.auth import get_current_user, require_roles, require_admin
from app.services.telegram_groups import discard_detected_group, list_detected_groups

router = APIRouter(prefix="", tags=["topics"])


@router.get("/topics")
def topics_view(
    request: Request,
    notice: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    topics = db.query(Topic).order_by(Topic.name.asc()).all()
    groups = db.query(EditorialGroup).order_by(EditorialGroup.id.asc()).all()
    topic_map = {topic.id: topic for topic in topics}
    links = {row.key: row.value for row in db.query(AppSetting).filter(
        AppSetting.key.startswith("editorial_group_topic:")
    ).all()}
    for group in groups:
        raw_topic = str(group.topic_id) if group.topic_id is not None else links.get(f"editorial_group_topic:{group.id}", "")
        group.topic = topic_map.get(int(raw_topic)) if raw_topic.isdigit() else None
    detected_groups = list_detected_groups(db) if user.is_admin else []
    return templates.TemplateResponse(
        "topics.html",
        {
            "request": request,
            "current_user": user,
            "topics": topics,
            "groups": groups,
            "editorial_groups": groups,
            "detected_groups": detected_groups,
            "notice": notice,
        }
    )


@router.post("/topics/create")
def create_topic(
    name: str = Form(...),
    slug: Optional[str] = Form(""),
    description: Optional[str] = Form(None),
    keywords: Optional[str] = Form(None),
    user: User = Depends(require_roles(["admin", "lead"])),
    db: Session = Depends(get_db)
):
    clean_name = name.strip()
    clean_slug = (slug or "").strip().lower()
    if not clean_slug:
        clean_slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-")

    desc = (description or keywords or "").strip()
    existing = db.query(Topic).filter((Topic.name == clean_name) | (Topic.slug == clean_slug)).first()
    if not existing:
        topic = Topic(name=clean_name, slug=clean_slug, description=desc or None)
        db.add(topic)
        db.commit()
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/topics/delete/{topic_id}")
@router.post("/topics/{topic_id}/delete")
def delete_topic(
    topic_id: int,
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    topic = db.query(Topic).filter(Topic.id == topic_id).first()
    if topic:
        referenced_group = db.query(EditorialGroup.id).filter_by(topic_id=topic_id).first()
        if not referenced_group:
            legacy_links = db.query(AppSetting.key).filter(
                AppSetting.key.like("editorial_group_topic:%"), AppSetting.value == str(topic_id)
            ).all()
            group_ids = []
            for (key,) in legacy_links:
                try:
                    group_ids.append(int(key.rsplit(":", 1)[-1]))
                except ValueError:
                    continue
            if group_ids:
                referenced_group = db.query(EditorialGroup.id).filter(
                    EditorialGroup.id.in_(group_ids), EditorialGroup.topic_id.is_(None)
                ).first()
        if referenced_group:
            raise HTTPException(status_code=409, detail="Chủ đề đang được nhóm biên tập sử dụng. Vui lòng chuyển hoặc xóa nhóm biên tập trước khi xóa chủ đề.")
        if db.query(AiApiKey.id).filter_by(topic_id=topic_id).first():
            raise HTTPException(status_code=409, detail="Chủ đề đang được tài khoản AI sử dụng. Vui lòng chuyển hoặc xóa tài khoản AI trước khi xóa chủ đề.")
        links = db.query(AppSetting).filter(
            AppSetting.key.startswith("editorial_group_topic:")
        ).all()
        for link in links:
            if link.value == str(topic_id):
                db.delete(link)
        db.delete(topic)
        db.commit()
    return RedirectResponse(url="/topics", status_code=303)


# Editorial Groups Handlers
@router.post("/editorial-groups/create")
def create_editorial_group(
    title: Optional[str] = Form(None),
    name: Optional[str] = Form(None),
    telegram_chat_id: int = Form(...),
    topic_id: Optional[int] = Form(None),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    if topic_id is None or not db.get(Topic, topic_id):
        raise HTTPException(status_code=422, detail="Chủ đề không tồn tại")
    grp_title = (title or name or "").strip()
    if not grp_title:
        grp_title = f"Nhóm Telegram {telegram_chat_id}"
    grp = EditorialGroup(
        title=grp_title,
        topic_id=topic_id,
        telegram_chat_id=telegram_chat_id,
        is_active=True
    )
    db.add(grp)
    db.flush()
    if topic_id is not None:
        db.add(AppSetting(key=f"editorial_group_topic:{grp.id}", value=str(topic_id)))
    discard_detected_group(telegram_chat_id, db=db)
    db.commit()
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/editorial-groups/{grp_id}/toggle")
def toggle_editorial_group(grp_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    grp = db.query(EditorialGroup).filter_by(id=grp_id).first()
    if grp:
        grp.is_active = not grp.is_active
        db.commit()
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/editorial-groups/{grp_id}/delete")
def delete_editorial_group(grp_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    grp = db.query(EditorialGroup).filter_by(id=grp_id).first()
    if grp:
        link = db.query(AppSetting).filter_by(key=f"editorial_group_topic:{grp.id}").first()
        if link:
            db.delete(link)
        db.delete(grp)
        db.commit()
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/editorial-groups/{grp_id}/test")
async def test_editorial_group(grp_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    grp = db.query(EditorialGroup).filter_by(id=grp_id).first()
    if grp and grp.telegram_chat_id:
        from app.services.telegram_bot import send_telegram_message
        await send_telegram_message(
            grp.telegram_chat_id,
            f"🔔 <b>Thông báo thử nghiệm từ iNew</b>\nNhóm biên tập <b>{grp.title}</b> đã kết nối thành công!"
        )
    return RedirectResponse(url="/topics", status_code=303)
