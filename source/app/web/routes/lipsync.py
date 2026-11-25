import os
import shutil
from pathlib import Path
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File, Form, Body
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, LipsyncJob, GeneratedVideo
from app.web.templating import templates
from app.web.auth import get_current_user, require_editor
from app.services import lipsync_service

router = APIRouter(prefix="", tags=["lipsync"])


class LipsyncRenderRequest(BaseModel):
    mode: str = lipsync_service.MODE_TALKING_PHOTO
    avatar_id: Optional[str] = "local"
    text: Optional[str] = ""
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    speed: Optional[float] = 1.0
    layout: Optional[str] = lipsync_service.LAYOUT_PIP_BR
    source_media_url: Optional[str] = None
    source_media_path: Optional[str] = None
    post_id: Optional[int] = None
    raw_post_id: Optional[int] = None
    audio_path: Optional[str] = None
    engine: Optional[str] = "local"


class CompositeRequest(BaseModel):
    talking_video_path: Optional[str] = None
    anchor_video_path: Optional[str] = None
    background_media_path: Optional[str] = None
    news_video_path: Optional[str] = None
    layout: Optional[str] = lipsync_service.LAYOUT_PIP_BR
    aspect_ratio: Optional[str] = "9:16"
    post_id: Optional[int] = None
    raw_post_id: Optional[int] = None


@router.get("/editor/video")
@router.get("/lipsync")
def lipsync_view(
    request: Request,
    post_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from app.models import RawPost, MediaItem
    from app.config import settings
    from app.services import video_languages

    post = None
    if post_id:
        post = db.query(RawPost).filter(RawPost.id == post_id).first()
    if not post:
        post = db.query(RawPost).order_by(RawPost.id.desc()).first()
    if not post:
        post = RawPost(id=0, original_text="Video mới", edited_text="Video mới")

    avatars = lipsync_service.list_preset_avatars()
    langs = list(video_languages.LANGUAGES.values())
    default_lang = "vi"
    voices_flat = []
    for lcode, ldata in video_languages.LANGUAGES.items():
        for v in ldata.get("voices", []):
            voices_flat.append({
                "lang": lcode,
                "key": v["id"],
                "label": v["name"]
            })

    latest_video = None
    source_media = None
    if post.id:
        latest_video = db.query(GeneratedVideo).filter(GeneratedVideo.raw_post_id == post.id).order_by(GeneratedVideo.id.desc()).first()
        source_media = db.query(MediaItem).filter(MediaItem.raw_post_id == post.id).first()

    from app.services.voice_studio import clean_voiceover_script
    raw_text = post.resolved_text or ""
    clean_voice = clean_voiceover_script(raw_text)

    saved_studio = {}
    if post.id:
        try:
            from app.services import studio_store
            saved_studio = studio_store.load_project(post.id)
        except Exception:
            pass

    return templates.TemplateResponse(
        "video_editor.html",
        {
            "request": request,
            "current_user": user,
            "post": post,
            "avatars": avatars,
            "languages": langs,
            "video_language": default_lang,
            "voices": voices_flat,
            "default_voice": "vi-VN-HoaiMyNeural",
            "voiceover_text": clean_voice,
            "studio": saved_studio,
            "latest_video": latest_video,
            "source_video_item": source_media,
            "app_version": getattr(settings, "APP_VERSION", "1.0.0")
        }
    )


@router.get("/api/lipsync/avatars")
def get_avatars(user: User = Depends(get_current_user)):
    presets = lipsync_service.list_preset_avatars()
    return {"ok": True, "avatars": presets}


@router.post("/api/lipsync/avatars/upload")
async def upload_avatar(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    user: User = Depends(require_editor)
):
    avatar_dir = Path("data/avatars")
    avatar_dir.mkdir(parents=True, exist_ok=True)
    filename = f"user_{user.id}_{file.filename}"
    out_path = avatar_dir / filename
    with open(out_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    return {
        "ok": True,
        "avatar": {
            "id": f"upload:{filename}",
            "name": name or file.filename,
            "image_path": str(out_path),
            "custom": True
        }
    }


@router.post("/api/lipsync/render")
async def render_lipsync_job(
    req: LipsyncRenderRequest,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    avatar = req.avatar_id or req.source_media_path or req.source_media_url or "local"
    job = lipsync_service.dispatch_lipsync_job(
        mode=req.mode,
        avatar_path=avatar,
        text=req.text or "",
        voice=req.voice or "edge:vi-VN-HoaiMyNeural",
        speed=req.speed or 1.0,
        source_media_path=req.source_media_path or req.source_media_url,
        layout=req.layout or lipsync_service.LAYOUT_PIP_BR,
        post_id=req.post_id or req.raw_post_id,
        audio_path=req.audio_path
    )
    return {"ok": True, "success": True, "job_id": job.id, "status": job.status}


@router.get("/api/lipsync/jobs/{job_id}")
def get_lipsync_job_status(job_id: int, user: User = Depends(get_current_user)):
    status_info = lipsync_service.get_job_status(job_id)
    if not status_info:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ lipsync")

    st_val = status_info.get("status", "")
    norm_status = "done" if st_val == "completed" else st_val
    output_path = status_info.get("output_path", "")

    duration = 0.0
    video_url = ""
    if output_path and os.path.exists(output_path):
        from app.services.video_remixer import get_media_duration_seconds
        duration = get_media_duration_seconds(output_path)
        from urllib.parse import quote
        video_url = f"/media/download?path={quote(str(output_path))}"

    response_data = {
        "ok": True,
        "success": True,
        "job": status_info,
        "status": norm_status,
        "raw_status": st_val,
        "output_path": output_path,
        "duration_seconds": duration,
        "duration": duration,
        "video_url": video_url,
        "error": status_info.get("error")
    }
    return response_data


@router.post("/api/lipsync/composite")
async def composite_talking_video(
    req: CompositeRequest,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    anchor = req.talking_video_path or req.anchor_video_path or ""
    bg = req.background_media_path or req.news_video_path or ""
    pid = req.post_id or req.raw_post_id
    if not anchor:
        raise HTTPException(status_code=400, detail="Thiếu đường dẫn video MC (anchor_video_path)")

    out_video = Path("data/outputs") / f"composite_{Path(anchor).stem}.mp4"
    ok = lipsync_service.composite_video(
        talking_video_path=Path(anchor),
        background_media_path=Path(bg) if bg else None,
        output_path=out_video,
        layout=req.layout or lipsync_service.LAYOUT_PIP_BR,
        aspect_ratio=req.aspect_ratio or "9:16"
    )
    if not ok or not out_video.exists():
        raise HTTPException(status_code=500, detail="Không thể ghép nối video nhân vật ảo")

    if pid:
        record = GeneratedVideo(
            raw_post_id=pid,
            status="ready",
            video_type="composite_lipsync",
            file_path=str(out_video)
        )
        db.add(record)
        db.commit()

    from app.services.video_remixer import get_media_duration_seconds
    from urllib.parse import quote
    dur = get_media_duration_seconds(out_video)
    v_url = f"/media/download?path={quote(str(out_video))}"

    return {
        "ok": True,
        "success": True,
        "video_path": str(out_video),
        "output_path": str(out_video),
        "video_url": v_url,
        "duration_seconds": dur,
        "duration": dur
    }
