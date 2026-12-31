"""Editor-only access to local bulletin drafts. No publishing side effects."""

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from app.database import get_db
from app.models import AppSetting
from app.services import digest_video as dv, newsroom as n
from app.services.voice_studio import _load_vieneu_presets_meta
from app.web.auth import require_editor
from app.web.routes.newsroom import channels
from app.web.templating import templates

router = APIRouter(prefix="/newsroom/video-digest", tags=["newsroom"])


@router.get("")
def home(
    request: Request, target: int = 0, db=Depends(get_db), user=Depends(require_editor)
):
    options = channels(db, target)
    jobs = [
        json.loads(value)
        for (value,) in db.query(AppSetting.value)
        .filter(AppSetting.key.like("newsroom." + dv.PREFIX + "%"))
        .order_by(AppSetting.created_at.desc())
    ]
    jobs = [job for job in jobs if job["target"] == target][:25]
    return templates.TemplateResponse(
        "digest_video.html",
        dict(
            request=request,
            current_user=user,
            channels=options,
            target=target,
            jobs=jobs,
            voices=list(_load_vieneu_presets_meta()),
            config=n.read(db, dv.OPTIONS + str(target)),
            slots=n.profile(db, target).get("slots", []),
            busy=any(job["state"] in {"running", "queued"} for job in jobs),
        ),
    )


@router.post("")
def submit(
    target: int = Form(...),
    count: int = Form(..., ge=1, le=10),
    voice: str = Form(...),
    extended: bool = Form(False),
    aspect: str = Form(...),
    action: str = Form(...),
    db=Depends(get_db),
    user=Depends(require_editor),
):
    channels(db, target)
    if voice not in _load_vieneu_presets_meta() or aspect not in (
        "9:16",
        "16:9",
        "1:1",
    ):
        raise HTTPException(400, "Giọng hoặc tỷ lệ khung hình không hợp lệ")
    options = dict(voice=voice, count=count, aspect=aspect, extended=extended)
    if action in ("enable", "disable"):
        if not user.is_admin:
            raise HTTPException(403, "Chỉ quản trị viên được đổi lịch")
        options.update(enabled=action == "enable", since=n.utc().isoformat())
        n.save(db, dv.OPTIONS + str(target), options)
    elif action == "draft":
        digest = n.digest(db, target, n.profile(db, target).get("hours", 24))
        try:
            dv.enqueue(db, target, digest, options)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    else:
        raise HTTPException(400)
    return RedirectResponse(f"/newsroom/video-digest?target={target}", 303)


def lookup(db, key):
    try:
        dv.folder(key)
    except ValueError as exc:
        raise HTTPException(404) from exc
    job = n.read(db, dv.PREFIX + key)
    if not job:
        raise HTTPException(404)
    return job


@router.post("/{key}/retry")
def retry(key: str, db=Depends(get_db), user=Depends(require_editor)):
    job = lookup(db, key)
    if job["state"] != "failed":
        raise HTTPException(409, "Chỉ thử lại bản tin lỗi")
    job.update(state="queued", note="Chờ tiếp tục từ đoạn đã lưu")
    n.save(db, dv.PREFIX + key, job)
    return RedirectResponse(f"/newsroom/video-digest?target={job['target']}", 303)


@router.get("/{key}/{ext}")
def download(key: str, ext: str, db=Depends(get_db), user=Depends(require_editor)):
    if ext not in ("mp4", "srt") or lookup(db, key)["state"] != "done":
        raise HTTPException(404)
    path = dv.folder(key) / ("digest." + ext)
    if not path.is_file():
        raise HTTPException(404, "Tệp không còn trên máy")
    return FileResponse(path, filename=f"ban-tin-{key[:8]}.{ext}")
