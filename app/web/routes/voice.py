from pathlib import Path
from typing import Optional
from urllib.parse import quote
from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File, Form, Body
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.database import get_db
from app.config import settings
from app.models import User, VoiceProfile, VoiceJob
from app.web.templating import templates
from app.web.auth import get_current_user, require_admin
from app.services.video_languages import choices as video_languages, normalize_edge_voice_key
from app.services import voice_studio

router = APIRouter(prefix="", tags=["voice"])
SAMPLE_SCRIPT = "Chào mừng bạn đến với hệ thống xuất bản tin tức đa nền tảng iNew."
ACTIVE_JOB_STATUSES = ("pending", "processing", "queued", "running")


def _validate_voice_choice(voice_key: str, user: User, db: Session) -> str:
    key = normalize_edge_voice_key(voice_key)
    if key.startswith(("profile:", "clone:")):
        try:
            profile_id = int(key.split(":", 1)[1])
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Mẫu giọng không hợp lệ") from error
        profile = db.query(VoiceProfile).filter_by(id=profile_id).first()
        if not profile or not voice_studio.can_use_profile(profile, user):
            raise HTTPException(status_code=403, detail="Không có quyền dùng mẫu giọng này")
        if not profile.is_active or not Path(profile.ref_audio_path or "").is_file():
            raise HTTPException(status_code=422, detail="Tệp mẫu của giọng nhân bản không còn khả dụng")
        return f"profile:{profile_id}"
    preset_keys = {voice["key"] for voice in voice_studio.list_preset_voices()}
    if key not in preset_keys and f"edge:{key}" in preset_keys:
        key = f"edge:{key}"
    if key not in preset_keys:
        raise HTTPException(status_code=422, detail="Giọng đã chọn không còn khả dụng")
    return key


@router.get("/voice")
def voice_studio_view(
    request: Request,
    post_id: Optional[int] = None,
    tab: str = "studio",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from app.models import RawPost
    from app.services.voice_studio import clean_voiceover_script

    voices = voice_studio.list_voices(user)
    profiles = voice_studio.visible_profiles(db, user)
    creator_ids = {profile.created_by_id for profile in profiles if profile.created_by_id is not None}
    creator_names = dict(db.query(User.id, User.full_name).filter(User.id.in_(creator_ids)).all()) if creator_ids else {}
    engine_stat = voice_studio.engine_status()

    post = None
    prefill = ""
    is_admin = user.role_slug == "admin"
    is_lead = user.role_slug in ("admin", "lead")
    history_query = db.query(VoiceJob)
    if not is_admin:
        history_query = history_query.filter(VoiceJob.user_id == user.id)
    history = history_query.order_by(VoiceJob.id.desc()).limit(50).all()
    if post_id:
        post = db.query(RawPost).filter(RawPost.id == post_id).first()
        if post:
            raw = post.edited_text or post.article_text or post.original_text or post.title or ""
            prefill = clean_voiceover_script(raw)

    return templates.TemplateResponse(
        "voice.html",
        {
            "request": request,
            "current_user": user,
            "tab": tab,
            "post": post,
            "prefill": prefill,
            "voices": voices,
            "default_voice": voice_studio.get_default_video_voice(db),
            "default_video_voices": [v for v in voices if v.get("engine") != "clone" or v.get("is_shared")],
            "video_languages": video_languages,
            "ref_min": getattr(settings, "VOICE_REF_MIN_SECONDS", 3),
            "ref_max": getattr(settings, "VOICE_REF_MAX_SECONDS", 30),
            "max_chars": getattr(settings, "VOICE_MAX_TEXT_CHARS", 10000),
            "retention_days": getattr(settings, "VOICE_OUTPUT_RETENTION_DAYS", 30),
            "max_upload_mb": getattr(settings, "VOICE_REF_MAX_UPLOAD_MB", 100),
            "profiles": [voice_studio.profile_dict(p) for p in profiles],
            "creator_names": creator_names,
            "sample_script": SAMPLE_SCRIPT,
            "history": [voice_studio.job_dict(job) for job in history],
            "is_admin": is_admin,
            "is_lead": is_lead,
            "can_manage": {p.id: voice_studio.can_manage_profile(p, user) for p in profiles},
            "engine": engine_stat,
            "engine_status": engine_stat,
            "voice_variation_supported": True,
        }
    )


@router.get("/api/voice/status")
def voice_status(user: User = Depends(get_current_user)):
    state = voice_studio.engine_status()
    voices = voice_studio.list_voices(user)
    default_video_voices = [
        voice for voice in voices
        if voice.get("engine") != "clone" or voice.get("is_shared")
    ]
    return {
        **state,
        "engine": state,
        "voices": voices,
        "default_video_voices": default_video_voices,
    }


@router.post("/api/voice/engine/load")
async def voice_engine_load(user: User = Depends(get_current_user)):
    voice_studio.start_engine_loading()
    return {"ok": True, "engine": voice_studio.engine_status()}


@router.post("/api/voice/jobs")
async def voice_job_start(
    text: str = Body(..., embed=True),
    voice_key: str = Body(..., embed=True),
    post_id: Optional[int] = Body(None, embed=True),
    speed: float = Body(1.0, embed=True, ge=0.5, le=2.0),
    expressiveness: float = Body(0.8, embed=True, ge=0.2, le=1.5),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from app.services.voice_studio import clean_voiceover_script
    cleaned_text = clean_voiceover_script(text)
    if not cleaned_text or not cleaned_text.strip():
        raise HTTPException(status_code=400, detail="Văn bản giọng nói không được để trống")
    max_chars = max(1, int(getattr(settings, "VOICE_MAX_TEXT_CHARS", 10000)))
    if len(cleaned_text) > max_chars:
        raise HTTPException(status_code=422, detail=f"Văn bản vượt quá giới hạn {max_chars} ký tự")
    voice_key = _validate_voice_choice(voice_key, user, db)
    try:
        job = voice_studio.start_job(db, user.id, cleaned_text, voice_key, post_id, speed, expressiveness)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "job": voice_studio.job_dict(job), "job_id": job.id}


def _own_job(job_id: int, user: User, db: Session) -> VoiceJob:
    job = db.query(VoiceJob).filter_by(id=job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ giọng nói")
    if job.user_id != user.id and user.role_slug not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập tác vụ này")
    return job


@router.get("/api/voice/jobs/{job_id}")
def voice_job_status(job_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    job = _own_job(job_id, user, db)
    return {"ok": True, "job": voice_studio.job_dict(job)}


@router.get("/api/voice/jobs/{job_id}/audio")
def voice_job_audio(job_id: int, download: bool = False, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    job = _own_job(job_id, user, db)
    if job.status != "done" or not job.audio_path or not Path(job.audio_path).exists():
        raise HTTPException(status_code=404, detail="File audio chưa sẵn sàng")
    return FileResponse(
        job.audio_path, media_type="audio/mpeg", filename=f"voice_{job_id}.mp3",
        content_disposition_type="attachment" if download else "inline",
    )


@router.post("/api/voice/jobs/{job_id}/cancel")
async def voice_job_cancel(job_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _own_job(job_id, user, db)
    ok = voice_studio.cancel_job(db, job_id)
    return {"ok": ok}


@router.delete("/api/voice/jobs/{job_id}/delete")
@router.post("/api/voice/jobs/{job_id}/delete")
def voice_job_delete(job_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    job = _own_job(job_id, user, db)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="Hãy hủy lượt tạo giọng đang chạy trước khi xóa")
    if job.audio_path and Path(job.audio_path).exists():
        try:
            Path(job.audio_path).unlink()
        except OSError:
            pass
    db.delete(job)
    db.commit()
    return {"ok": True}


@router.post("/api/voice/preview")
async def voice_preview(
    voice_key: str = Body(..., embed=True), text: str = Body(..., embed=True),
    speed: float = Body(1.0, embed=True, ge=0.5, le=2.0),
    expressiveness: float = Body(0.8, embed=True, ge=0.2, le=1.5),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    from app.services.voice_studio import clean_voiceover_script
    cleaned_text = clean_voiceover_script(text if text.strip() else SAMPLE_SCRIPT)
    if not cleaned_text.strip():
        raise HTTPException(status_code=400, detail="Văn bản không có nội dung để nghe thử")
    voice_key = _validate_voice_choice(voice_key, user, db)
    preview_text = cleaned_text[:voice_studio.VOICE_PREVIEW_MAX_CHARS]
    try:
        path = await voice_studio.render_preview(voice_key, preview_text, speed, expressiveness)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    if not path or not path.exists():
        raise HTTPException(status_code=503, detail="Chưa tạo được đoạn nghe thử. Hãy kiểm tra trạng thái giọng và thử lại.")
    return FileResponse(str(path), media_type="audio/mpeg", headers={"X-Preview-Text": quote(preview_text)})


@router.get("/api/voice/profiles")
def voice_profiles_list(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    profiles = voice_studio.visible_profiles(db, user)
    return {"ok": True, "profiles": [voice_studio.profile_dict(p) for p in profiles]}


@router.post("/api/voice/profiles")
async def voice_profile_create(
    name: str = Form(..., min_length=1, max_length=150),
    is_shared: bool = Form(False),
    speaker_name: Optional[str] = Form(None, max_length=150),
    gender: str = Form(""),
    consent_note: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    consent_confirmed: bool = Form(False),
    audio: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    max_upload_bytes = max(0, int(getattr(settings, "VOICE_REF_MAX_UPLOAD_MB", 100))) * 1024 * 1024
    content = await audio.read(max_upload_bytes + 1)
    if len(content) > max_upload_bytes:
        raise HTTPException(status_code=413, detail="Tệp mẫu giọng vượt quá giới hạn dung lượng.")
    if len(content) < 1000:
        raise HTTPException(status_code=400, detail="File mẫu giọng quá ngắn hoặc không hợp lệ")
    if not consent_confirmed or len((consent_note or "").strip()) < 10:
        raise HTTPException(status_code=400, detail="Cần xác nhận đồng ý và ghi rõ cách người nói đã đồng ý")
    if is_shared and user.role_slug not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được chia sẻ giọng")
    try:
        p = await run_in_threadpool(
            voice_studio.create_profile, db, user.id, name, content, audio.filename or "sample.wav", is_shared,
            speaker_name=speaker_name, gender=gender, consent_note=consent_note, description=description,
        )
    except voice_studio.VoiceProfileValidationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"ok": True, "profile": voice_studio.profile_dict(p),
            "voice_key": f"profile:{p.id}", "reference_seconds": p.reference_seconds}


@router.get("/api/voice/profiles/{profile_id}/sample")
def voice_profile_sample(profile_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p or not voice_studio.can_use_profile(p, user):
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu giọng")
    if not p.ref_audio_path or not Path(p.ref_audio_path).exists():
        raise HTTPException(status_code=404, detail="File mẫu âm thanh không tồn tại")
    return FileResponse(p.ref_audio_path)


@router.delete("/api/voice/profiles/{profile_id}/delete")
@router.post("/api/voice/profiles/{profile_id}/delete")
def voice_profile_delete(profile_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p or not voice_studio.can_manage_profile(p, user):
        raise HTTPException(status_code=403, detail="Không có quyền xóa hồ sơ này")
    active_job = db.query(VoiceJob.id).filter(
        VoiceJob.voice_key.in_((f"profile:{profile_id}", f"clone:{profile_id}")),
        VoiceJob.status.in_(ACTIVE_JOB_STATUSES),
    ).first()
    if active_job:
        raise HTTPException(status_code=409, detail="Hãy đợi hoặc hủy lượt tạo giọng dùng mẫu này trước khi xóa")
    ok = voice_studio.delete_profile(db, profile_id)
    return {"ok": ok}


@router.post("/api/voice/profiles/{profile_id}/share")
def voice_profile_share(profile_id: int, shared: bool = Body(..., embed=True), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p or not voice_studio.can_manage_profile(p, user):
        raise HTTPException(status_code=403, detail="Không có quyền thay đổi chia sẻ")
    if shared != p.is_shared and user.role_slug not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được thay đổi chia sẻ giọng")
    ok = voice_studio.set_profile_shared(db, profile_id, shared)
    return {"ok": ok}


@router.post("/api/voice/profiles/{profile_id}/update")
def voice_profile_update(profile_id: int, name: str = Body(..., embed=True, min_length=1, max_length=150), is_shared: Optional[bool] = Body(None, embed=True), gender: Optional[str] = Body(None, embed=True), description: Optional[str] = Body(None, embed=True), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p or not voice_studio.can_manage_profile(p, user):
        raise HTTPException(status_code=403, detail="Không có quyền cập nhật")
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Hãy đặt tên cho giọng")
    requested_shared = p.is_shared if is_shared is None else is_shared
    if requested_shared != p.is_shared and user.role_slug not in ("admin", "lead"):
        raise HTTPException(status_code=403, detail="Chỉ trưởng ban hoặc quản trị viên được thay đổi chia sẻ giọng")
    updated = voice_studio.update_profile(db, profile_id, name, requested_shared, gender, description)
    return {"ok": True, "profile": voice_studio.profile_dict(updated) if updated else None}


@router.post("/api/voice/profiles/{profile_id}/test")
async def voice_profile_test(profile_id: int, text: str = Body("Đây là bản thử nghiệm giọng đọc nhân bản.", embed=True), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p or not voice_studio.can_use_profile(p, user):
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ")
    voice_key = _validate_voice_choice(f"profile:{profile_id}", user, db)
    cleaned_text = voice_studio.clean_voiceover_script(text).strip()[:voice_studio.VOICE_PREVIEW_MAX_CHARS]
    job = voice_studio.start_job(db, user.id, cleaned_text or "Đây là bản thử nghiệm giọng đọc nhân bản.", voice_key)
    return {"ok": True, "job_id": job.id}


@router.post("/api/voice/default")
def voice_set_default(
    voice_key: str = Body(..., embed=True),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    voice_key = normalize_edge_voice_key(voice_key)
    visible_keys = {str(item.get("key")) for item in voice_studio.list_voices(user)
                    if not (str(item.get("key", "")).startswith("profile:") and not item.get("is_shared"))}
    if voice_key not in visible_keys:
        raise HTTPException(status_code=422, detail="Giọng đã chọn không còn khả dụng")
    try:
        label = voice_studio.save_default_video_voice(db, voice_key)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "default_voice": voice_key, "label": label}
