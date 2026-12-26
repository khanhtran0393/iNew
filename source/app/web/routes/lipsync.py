import os
import re
import shutil
import asyncio
import uuid
from pathlib import Path
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File, Form, Body
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import (
    settings,
    PROJECT_ROOT,
    resolve_media_path,
    has_path_traversal,
)
from app.database import get_db
from app.models import User, LipsyncJob, GeneratedVideo
from app.web.templating import templates
from app.web.auth import get_current_user, require_editor
from app.services import lipsync_service

router = APIRouter(prefix="", tags=["lipsync"])


class LipsyncRenderRequest(BaseModel):
    mode: str = lipsync_service.MODE_TALKING_PHOTO
    avatar_id: Optional[str] = None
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
    video_id: Optional[int] = None,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    from app.models import RawPost, MediaItem
    from app.config import settings
    from app.services import video_languages
    from app.services import voice_studio
    from app.services.one_click_video import studio_config
    from app.services.flow_service import get_flow_config

    post = None
    if post_id is not None:
        post = db.query(RawPost).filter(RawPost.id == post_id, RawPost.deleted_at.is_(None)).first()
        if post is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    elif video_id is not None:
        raise HTTPException(status_code=404, detail="Không tìm thấy video đã chọn của bài viết")
    else:
        post = db.query(RawPost).filter(RawPost.deleted_at.is_(None)).order_by(RawPost.id.desc()).first()
    if not post:
        post = RawPost(id=0, original_text="Video mới", edited_text="Video mới")

    avatars = lipsync_service.list_preset_avatars()
    langs = list(video_languages.LANGUAGES.values())
    default_lang = "vi"
    voices_flat = voice_studio.list_voices(user)
    saved_voice = voice_studio.get_default_video_voice(db)
    visible_voice_keys = {voice.get("key") for voice in voices_flat}
    if saved_voice not in visible_voice_keys:
        saved_voice = "edge:vi-VN-HoaiMyNeural"
    voice_info = voice_studio.resolve_voice(saved_voice, db)
    if voice_info.get("type") in ("profile", "vieneu"):
        default_lang = "vi"
    else:
        default_lang = video_languages.language_of_voice(voice_info.get("key") or saved_voice.removeprefix("edge:"))

    latest_video = None
    source_media = None
    if post.id:
        video_query = db.query(GeneratedVideo).filter_by(raw_post_id=post.id, status="ready")
        if video_id is not None:
            latest_video = video_query.filter_by(id=video_id).first()
            if latest_video is None or resolve_media_path(str(latest_video.file_path or ""), media_only=True) is None:
                raise HTTPException(status_code=404, detail="Không tìm thấy video đã chọn của bài viết")
        else:
            latest_video = next((video for video in video_query.order_by(GeneratedVideo.id.desc()).all()
                                 if resolve_media_path(str(video.file_path or ""), media_only=True) is not None), None)
        source_media = next((item for item in db.query(MediaItem).filter_by(raw_post_id=post.id, media_type="video").all()
                             if resolve_media_path(str(item.file_path or ""), media_only=True) is not None), None)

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
            "default_voice": saved_voice,
            "voiceover_text": clean_voice,
            "studio": {**studio_config(post, default_lang, saved_studio), **{
                "image_engine": get_flow_config().get("engine", "flow"),
                "image_model": get_flow_config().get("model", "GEM_PIX_2"),
            }},
            "latest_video": latest_video,
            "selected_video_id": video_id,
            "source_video_item": source_media,
            "app_version": getattr(settings, "APP_VERSION", "1.0.0")
        }
    )


@router.get("/api/lipsync/avatars")
def get_avatars(user: User = Depends(get_current_user)):
    presets = lipsync_service.list_preset_avatars()
    return {"ok": True, "avatars": presets}


def _resolve_lipsync_media_file(raw_path: str, label: str) -> Path:
    if has_path_traversal(raw_path):
        raise HTTPException(status_code=403, detail=f"Đường dẫn {label} không hợp lệ")
    rp = resolve_media_path(raw_path, media_only=True)
    if rp:
        return rp
    if (
        Path(raw_path).is_absolute()
        or os.path.exists(raw_path)
        or resolve_media_path(raw_path, media_only=False) is not None
    ):
        raise HTTPException(status_code=403, detail=f"Đường dẫn {label} nằm ngoài thư mục media được phép")
    raise HTTPException(status_code=404, detail=f"Không tìm thấy tệp {label}")


def _validate_lipsync_media_ref(val: Optional[str], label: str) -> Optional[str]:
    if not val:
        return val
    s = val.strip()
    if not s:
        return s
    if has_path_traversal(s):
        raise HTTPException(status_code=403, detail=f"Đường dẫn {label} không hợp lệ")
    if s.startswith("upload:"):
        sub = s[len("upload:"):]
        if not sub or "/" in sub or "\\" in sub or has_path_traversal(sub):
            raise HTTPException(status_code=403, detail=f"Đường dẫn {label} không hợp lệ")
        avatar_dir = settings.avatars_dir.resolve()
        cand = (avatar_dir / sub).resolve()
        if not cand.is_relative_to(avatar_dir) or cand.name.startswith("."):
            raise HTTPException(status_code=403, detail=f"Đường dẫn {label} nằm ngoài thư mục avatars")
        return f"upload:{cand.name}"
    if s.startswith("http://") or s.startswith("https://"):
        return s
    is_path_like = ("/" in s or "\\" in s or ":" in s or Path(s).is_absolute())
    resolved = resolve_media_path(s, media_only=True)
    if resolved:
        return str(resolved)
    if not is_path_like:
        avatar_cand = (settings.avatars_dir / s).resolve()
        if avatar_cand.is_relative_to(settings.avatars_dir.resolve()) and avatar_cand.is_file():
            resolved_av = resolve_media_path(str(avatar_cand), media_only=True)
            if resolved_av:
                return str(resolved_av)
    if is_path_like or os.path.exists(s) or resolve_media_path(s, media_only=False) is not None:
        raise HTTPException(status_code=403, detail=f"Đường dẫn {label} nằm ngoài thư mục media được phép")
    return s


@router.post("/api/lipsync/avatars/upload")
async def upload_avatar(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    user: User = Depends(require_editor)
):
    avatar_dir = settings.avatars_dir.resolve()
    avatar_dir.mkdir(parents=True, exist_ok=True)
    orig_name = Path(file.filename or "avatar.png").name
    safe_name = orig_name if orig_name and orig_name not in (".", "..") else "avatar.png"
    filename = f"user_{user.id}_{safe_name}"
    out_path = (avatar_dir / filename).resolve()
    if not out_path.is_relative_to(avatar_dir) or out_path.name.startswith("."):
        raise HTTPException(status_code=403, detail="Đường dẫn ảnh đại diện không hợp lệ")
    with open(out_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    return {
        "ok": True,
        "success": True,
        "rel_path": out_path.relative_to(settings.data_dir.resolve()).as_posix(),
        "avatar": {
            "id": f"upload:{filename}",
            "name": name or safe_name,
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
    if req.mode not in (lipsync_service.MODE_TALKING_PHOTO, lipsync_service.MODE_VIDEO_LIPSYNC):
        raise HTTPException(status_code=400, detail="Chế độ ghép giọng không hợp lệ")
    safe_source_path = _validate_lipsync_media_ref(req.source_media_path, "nguồn media")
    safe_source_url = _validate_lipsync_media_ref(req.source_media_url, "URL media")
    raw_avatar = safe_source_path or safe_source_url or req.avatar_id or "local"
    if not safe_source_path and not safe_source_url and req.avatar_id:
        raw_avatar = next((p["path"] for p in lipsync_service.list_preset_avatars() if p["id"] == req.avatar_id), raw_avatar)
    avatar = _validate_lipsync_media_ref(raw_avatar, "ảnh đại diện") or "local"
    if not (req.text or "").strip() and not req.audio_path:
        raise HTTPException(status_code=400, detail="Văn bản lipsync không được để trống")

    safe_audio_path: Optional[str] = None
    if req.audio_path:
        if has_path_traversal(req.audio_path):
            raise HTTPException(status_code=403, detail="Đường dẫn âm thanh không hợp lệ")
        resolved_audio = resolve_media_path(req.audio_path, media_only=True)
        if resolved_audio:
            safe_audio_path = str(resolved_audio)
        elif (
            Path(req.audio_path).is_absolute()
            or os.path.exists(req.audio_path)
            or resolve_media_path(req.audio_path, media_only=False) is not None
        ):
            raise HTTPException(status_code=403, detail="Đường dẫn âm thanh nằm ngoài thư mục media được phép")
        else:
            raise HTTPException(status_code=400, detail="Không tìm thấy tệp âm thanh đã chọn")

    if not Path(avatar).is_file() and not avatar.startswith("upload:"):
        raise HTTPException(status_code=400, detail="Vui lòng chọn hoặc tải lên tệp ảnh/video có sẵn trên máy")
    if avatar.startswith("upload:") and not (settings.avatars_dir / avatar[len("upload:"):]).is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp MC đã tải lên")

    job = lipsync_service.dispatch_lipsync_job(
        mode=req.mode,
        avatar_path=avatar,
        text=req.text or "",
        voice=req.voice or "edge:vi-VN-HoaiMyNeural",
        speed=req.speed or 1.0,
        source_media_path=safe_source_path or safe_source_url,
        layout=req.layout or lipsync_service.LAYOUT_PIP_BR,
        post_id=req.post_id or req.raw_post_id,
        audio_path=safe_audio_path,
        user_id=user.id,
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
    resolved_out = resolve_media_path(output_path, media_only=True) if output_path else None
    if resolved_out and resolved_out.exists():
        from app.services.video_remixer import get_media_duration_seconds
        duration = get_media_duration_seconds(resolved_out)
        from urllib.parse import quote
        try:
            rel_url_path = str(resolved_out.resolve().relative_to(settings.data_dir.resolve()))
        except ValueError:
            try:
                rel_url_path = str(resolved_out.resolve().relative_to((PROJECT_ROOT / "data").resolve()))
            except ValueError:
                rel_url_path = str(resolved_out)
        video_url = f"/media/download?path={quote(rel_url_path)}"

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
    response_data["animation"] = ("audio_energy" if status_info.get("engine") == "audio_energy_illustration" else "audio_composition")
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

    anchor_path = _resolve_lipsync_media_file(anchor, "video MC")
    bg_path = _resolve_lipsync_media_file(bg, "media nền") if bg else None

    safe_stem = re.sub(r"[^\w\-]", "_", anchor_path.stem).strip("_") or "anchor"
    out_video = settings.outputs_dir / f"composite_{safe_stem}_{uuid.uuid4().hex[:10]}.mp4"
    ok = await asyncio.to_thread(lipsync_service.composite_video,
        talking_video_path=anchor_path,
        background_media_path=bg_path,
        output_path=out_video,
        layout=req.layout or lipsync_service.LAYOUT_PIP_BR,
        aspect_ratio=req.aspect_ratio or "9:16"
    )
    if not ok or not out_video.exists():
        raise HTTPException(status_code=500, detail="Không thể ghép nối video nhân vật ảo")

    try:
        rel_out = str(out_video.resolve().relative_to(settings.data_dir.resolve()))
    except ValueError:
        rel_out = str(out_video)

    if pid:
        record = GeneratedVideo(
            raw_post_id=pid,
            status="ready",
            video_type="composite_lipsync",
            file_path=rel_out
        )
        db.add(record)
        db.commit()

    from app.services.video_remixer import get_media_duration_seconds
    from urllib.parse import quote
    dur = get_media_duration_seconds(out_video)
    v_url = f"/media/download?path={quote(rel_out)}"

    return {
        "ok": True,
        "success": True,
        "video_path": rel_out,
        "output_path": rel_out,
        "video_url": v_url,
        "duration_seconds": dur,
        "duration": dur
    }
