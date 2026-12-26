from datetime import datetime, timezone
from typing import Optional
from app.database import SessionLocal
from app.models import RawPost, WorkflowStatus, WorkflowAuditLog, User
import hashlib
import json


class EditorialConflict(ValueError):
    """The editor no longer represents the current saved article."""


def editorial_revision(post):
    # Include the update clock to detect A -> B -> A and approval/assignment changes.
    value = [post.id, post.edited_text, post.editorial_notes, post.workflow_status,
             post.assigned_to, post.deleted_at.isoformat() if post.deleted_at else None,
             post.updated_at.isoformat() if post.updated_at else None]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def conditional_post_update(db, post, values, expected_revision=None):
    if expected_revision is not None and expected_revision != editorial_revision(post):
        raise EditorialConflict("Bài đã thay đổi ở cửa sổ khác. Bản nháp của bạn vẫn được giữ; hãy đối chiếu bản mới trước khi lưu.")
    conditions = [RawPost.id == post.id, RawPost.deleted_at.is_(None)]
    for name in ("updated_at", "edited_text", "editorial_notes", "workflow_status", "assigned_to"):
        column, value = getattr(RawPost, name), getattr(post, name)
        conditions.append(column.is_(None) if value is None else column == value)
    values = {**values, "updated_at": datetime.now(timezone.utc).replace(tzinfo=None)}
    if db.query(RawPost).filter(*conditions).update(values, synchronize_session=False) != 1:
        db.rollback()
        raise EditorialConflict("Bài vừa thay đổi. Bản nháp vẫn được giữ; tải bản mới để đối chiếu.")


def save_editorial_content(db, post, user_id, edited_text, editorial_notes=None, expected_revision=None):
    old_text, old_status = post.edited_text, post.workflow_status
    values = {"edited_text": edited_text}
    if editorial_notes is not None:
        values["editorial_notes"] = editorial_notes
    changed = old_text != edited_text or (editorial_notes is not None and post.editorial_notes != editorial_notes)
    invalidated = changed and old_status in ("approved", "completed", "reviewing", "pending_review")
    if invalidated:
        values["workflow_status"] = "editing"
    elif old_status == "new":
        values.update(workflow_status="editing", assigned_to=user_id)
    conditional_post_update(db, post, values, expected_revision)
    if old_text != edited_text:
        from app.models import RawPostEditHistory
        db.add(RawPostEditHistory(raw_post_id=post.id, user_id=user_id, old_text=old_text, new_text=edited_text))
    if invalidated:
        db.add(WorkflowAuditLog(raw_post_id=post.id, user_id=user_id, action="approval_invalidated",
                               from_status=old_status, to_status="editing",
                               note="Nội dung hoặc ghi chú đã đổi; cần gửi duyệt lại trước khi đăng."))
    db.commit()
    db.refresh(post)
    return {"ok": True, "success": True, "post_id": post.id, "edited_text": post.edited_text,
            "revision": editorial_revision(post), "workflow_status": post.workflow_status,
            "approval_invalidated": invalidated}


def claim_post_atomic(post_id: int, user_id: int) -> bool:
    db = SessionLocal()
    try:
        rows = db.query(RawPost).filter(
            RawPost.id == post_id,
            RawPost.deleted_at.is_(None),
            RawPost.workflow_status.in_(("new", "claimed")),
            RawPost.status == "new",
            (RawPost.assigned_to.is_(None)) | (RawPost.assigned_to == user_id)
        ).update({
            RawPost.assigned_to: user_id,
            RawPost.workflow_status: WorkflowStatus.EDITING.value
        }, synchronize_session=False)

        if rows == 0:
            db.rollback()
            return False

        log = WorkflowAuditLog(
            raw_post_id=post_id,
            user_id=user_id,
            action="claim",
            to_status=WorkflowStatus.EDITING.value
        )
        db.add(log)
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False
    finally:
        db.close()


def update_post_status(
    post_id: int,
    new_status: str,
    user_id: Optional[int] = None,
    note: str = "",
    published_url: Optional[str] = None,
    expected_revision: Optional[str] = None,
) -> bool:
    db = SessionLocal()
    try:
        post = db.query(RawPost).filter_by(id=post_id).first()
        if not post:
            return False
        old_status = post.workflow_status
        values = {"workflow_status": new_status}
        if new_status == WorkflowStatus.NEW.value:
            values["assigned_to"] = None
        if new_status == WorkflowStatus.COMPLETED.value and published_url:
            values["published_url"] = published_url
        conditional_post_update(db, post, values, expected_revision)
        log = WorkflowAuditLog(
            raw_post_id=post.id,
            user_id=user_id,
            action="update_status",
            from_status=old_status,
            to_status=new_status,
            note=note
        )
        db.add(log)
        db.commit()
        return True
    finally:
        db.close()
