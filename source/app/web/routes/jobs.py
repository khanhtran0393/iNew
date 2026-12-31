"""Authenticated, durable production history and explicit safe controls."""
import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.services import job_registry as registry
from app.web.auth import require_editor
from app.web.templating import templates

router = APIRouter(tags=["jobs"])


def privileged(user):
    return bool(user.role and user.role.slug in {"admin", "lead"})


def owned(key, user):
    row = registry.get(key)
    if not row or (row["user_id"] != user.id and not privileged(user)):
        raise HTTPException(404, "Không tìm thấy tác vụ")
    return row


@router.get("/jobs")
def jobs_view(request: Request, user: User = Depends(require_editor)):
    return templates.TemplateResponse("jobs.html", {"request": request, "current_user": user})


@router.get("/api/jobs")
def jobs_list(user: User = Depends(require_editor),
              limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
              status: str | None = None, since: float | None = Query(None, ge=0),
              since_key: str | None = Query(None, max_length=120), active_only: bool = False):
    """Read the durable registry without reconciling filesystem history.

    Reconciliation runs during startup/maintenance. ``since`` lets the Jobs
    screen fetch only rows that changed after its last cursor.
    """
    result = registry.list_jobs(user.id, privileged(user), limit, offset, status,
                                updated_since=since, updated_key=since_key, active_only=active_only)
    from app.models import VoiceJob
    from app.database import SessionLocal
    from app.services.voice_studio import can_restart_local
    candidates={int(r["ref"]) for r in result["jobs"] if r["kind"]=="voice" and r["ref"].isdecimal()
                and r["user_id"]==user.id and r["status"] in ("interrupted","cancelled","failed") and r["resume_count"]<3}
    eligible=set()
    if candidates:
        with SessionLocal() as db:
            eligible={str(j.id) for j in db.query(VoiceJob).filter(VoiceJob.id.in_(candidates)) if can_restart_local(j,user.id)}
    for row in result["jobs"]:
        if row["kind"]=="voice" and row["ref"] in eligible:
            row["can_resume"]=True
        row["can_resume"] = row["can_resume"] and row["user_id"] == user.id
    return {"ok": True, **result}


@router.post("/api/jobs/{key}/cancel")
def cancel(key: str, user: User = Depends(require_editor)):
    row = owned(key, user)
    try:
        state = registry.request_cancel(key)
    except registry.JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    from app.services.tasks import cancel_local
    cancel_local(key)
    if row["kind"] == "one_click" and row["status"] == "prepared":
        from app.services.one_click_video import RunStore
        store = RunStore()
        run = store.read(row["ref"], row["user_id"])
        store.fail(run, "Người dùng đã dừng tại checkpoint; đầu ra được giữ để tiếp tục")
    return {"ok": True, "status": state["status"],
            "message": "Đã gửi yêu cầu dừng; chờ công việc đang xử lý hoàn tất việc dọn dẹp" if state["status"] == "cancel_requested" else "Đã dừng tác vụ"}


@router.post("/api/jobs/{key}/resume")
async def resume(key: str, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    row = owned(key, user)
    if row["kind"]=="voice" and row["user_id"]==user.id and row["ref"].isdecimal():
        from app.services.voice_studio import restart_local_job
        try:
            restart_local_job(db,int(row["ref"]),user.id)
        except (registry.JobConflict,RuntimeError) as exc:
            raise HTTPException(409,str(exc)) from exc
        return {"ok":True,"message":"Đã xếp hàng dựng lại giọng đọc tại máy."}
    if row["kind"] != "one_click" or row["user_id"] != user.id:
        raise HTTPException(409, "Hãy mở trang gốc và tạo lại với cài đặt đã lưu; tác vụ này chưa có checkpoint tiếp tục an toàn")
    # This calls the real finite checkpoint implementation. It never publishes,
    # and a completed render is reused rather than invoking providers twice.
    from app.web.routes.one_click import retry
    result = await retry(row["ref"], user, db)
    return {**result, "ok": True, "studio_url": f"/editor/video?post_id={row['post_id']}&run={row['ref']}"}
