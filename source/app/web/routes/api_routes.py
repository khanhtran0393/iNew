import os
import sys
import copy
import json
import uuid
import asyncio
import logging
import mimetypes
import subprocess
from pathlib import Path
from urllib.parse import quote, unquote
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Union

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query, Body, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from app.config import settings, resolve_media_path, has_path_traversal
from app.database import get_db
from app.models import User, RawPost, RawPostMedia, GeneratedVideo, PublishTarget, WorkflowAuditLog, ActionLog
from app.web.auth import get_current_user, require_editor
from app.services.ai_copilot import run_ai_action, generate_integrated_script, analyze_script_scenes
from app.services.video_languages import default_voice_for
from app.services.video_producer import produce_full_video_pipeline
from app.services.video_remixer import execute_smart_video_remix
from app.services.multi_platform_publisher import dispatch_video_to_targets, PUBLISHABLE_STATUSES
from app.services.article_fetcher import fetch_article_for_post
from app.services.voice_studio import synthesize_to_file
from app.services.ai_image import generate_image
from app.services.web_image_search import search_images_multi_engine, download_image

logger = logging.getLogger("ak_news.api")
router = APIRouter(prefix="", tags=["api"])

ALLOWED_IMAGE_DOWNLOAD_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})


def _resolve_input_media(raw_path: str, label: str) -> Path:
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


class AiAssistRequest(BaseModel):
    post_id: int
    action: Optional[str] = "integrated_script"
    language: Optional[str] = "vi"
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    script_length: Optional[str] = "shorts_60s"
    custom_minutes: Optional[float] = 1.0
    headline_style: Optional[str] = "sensational"
    aspect_ratio: Optional[str] = "9:16"
    prompt: Optional[str] = ""
    target_lang: Optional[str] = "vi"


class ScriptScenesRequest(BaseModel):
    post_id: int
    script_text: Optional[str] = ""
    aspect_ratio: Optional[str] = "9:16"


class GenerateSceneImageRequest(BaseModel):
    post_id: int
    scene_id: int
    prompt: str
    aspect_ratio: Optional[str] = "9:16"


class GenerateAllScenesRequest(BaseModel):
    post_id: int
    scenes: List[Dict[str, Any]]
    aspect_ratio: Optional[str] = "9:16"


class AiActionRequest(BaseModel):
    action: Optional[str] = "summarize"
    text: Optional[str] = ""


class AiMediaRequest(BaseModel):
    post_id: int
    prompt: Optional[str] = ""
    model: Optional[str] = "gemini"
    action: Optional[str] = "image_describe"
    media_item_id: Optional[int] = None
    media_id: Optional[int] = None
    media_path: Optional[str] = None


class ImageSearchRequest(BaseModel):
    query: str
    engines: Optional[List[str]] = None
    max_results: Optional[int] = 20


class ImageDownloadRequest(BaseModel):
    image_url: str
    output_path: Optional[str] = None
    post_id: Optional[int] = None


class PostIdRequest(BaseModel):
    post_id: int


class VideoRequest(BaseModel):
    post_id: int
    theme: Optional[str] = "red"
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    speed: Optional[float] = 1.0
    language: Optional[str] = "vi"
    aspect_ratio: Optional[str] = "9:16"
    script_length: Optional[str] = "shorts_60s"
    custom_minutes: Optional[float] = 1.0
    headline_style: Optional[str] = "sensational"
    image_engine: Optional[str] = "flow"
    flow_model: Optional[str] = None


class EditorVoiceoverRequest(BaseModel):
    post_id: Optional[int] = None
    text: Optional[str] = None
    voiceover_text: Optional[str] = None
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    voice_key: Optional[str] = None
    speed: Optional[float] = 1.0
    voice_speed: Optional[float] = None
    language: Optional[str] = "vi"


class CustomVideoRenderRequest(BaseModel):
    post_id: Optional[int] = None
    layers: Optional[List[Dict[str, Any]]] = None
    media_paths: Optional[List[str]] = None
    image_paths: Optional[List[str]] = None
    framing: Optional[Any] = "fit"
    aspect_ratio: Optional[str] = "9:16"
    header_text: Optional[str] = "BẢN TIN NÓNG 24H"
    headline_text: Optional[str] = ""
    source_text: Optional[str] = "iNew"
    footer_text: Optional[str] = "THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI"
    theme: Optional[str] = "red"
    voice_volume: Optional[float] = 1.0
    original_volume: Optional[float] = 0.2
    start_time: Optional[float] = 0.0
    end_time: Optional[float] = None
    language: Optional[str] = "vi"
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    voice_key: Optional[str] = None
    voiceover_text: Optional[str] = None
    voice_speed: Optional[float] = 1.0
    voiceover_path: Optional[str] = None
    voiceover_audio: Optional[str] = None
    audio_path: Optional[str] = None
    background: Optional[str] = None
    background_asset: Optional[str] = None
    project: Optional[Dict[str, Any]] = None
    timeline_images: Optional[List[Dict[str, Any]]] = None
    subtitles_srt: Optional[str] = None


class AutoStudioPrepareRequest(BaseModel):
    post_id: int
    script_text: Optional[str] = ""
    language: Optional[str] = "vi"
    aspect_ratio: Optional[str] = "9:16"
    script_length: Optional[str] = "shorts_60s"
    custom_minutes: Optional[float] = 1.0
    headline_style: Optional[str] = "sensational"
    voice_key: Optional[str] = None
    voice_speed: Optional[float] = 1.0


class PublishVideoRequest(BaseModel):
    post_id: int
    video_rel_path: Optional[str] = None
    video_path: Optional[str] = None
    target_ids: List[int]
    script_data: Optional[Dict[str, Any]] = None
    script: Optional[Dict[str, Any]] = None


class ExtractVoiceoverRequest(BaseModel):
    post_id: Optional[int] = None
    script_text: Optional[str] = None
    save_to_post: Optional[bool] = True


class RenderSceneVideoRequest(BaseModel):
    post_id: int
    scenes: Optional[List[Dict[str, Any]]] = None
    scene_images: Optional[List[str]] = None
    theme: Optional[str] = "red"
    voice: Optional[str] = None
    speed: Optional[float] = 1.0
    language: Optional[str] = "vi"
    aspect_ratio: Optional[str] = "9:16"
    script_text: Optional[str] = None
    hook_title: Optional[str] = ""


# 1. AI Actions
@router.post("/api/ai/action")
async def ai_action_endpoint(
    req: Optional[AiActionRequest] = None,
    action: Optional[str] = None,
    text: Optional[str] = None,
    user: User = Depends(get_current_user)
):
    act = (req.action if req and req.action else action) or "summarize"
    txt = (req.text if req and req.text else text) or ""
    if not txt or not txt.strip():
        raise HTTPException(status_code=400, detail="Text không được để trống")
    VALID_ACTIONS = {"summarize", "rewrite", "headlines", "translate", "deep_dive_15min", "script", "script_long", "integrated_script"}
    if act not in VALID_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Hành động không hợp lệ: {act}")
    res = await run_ai_action(act, txt, user_id=user.id)
    return {"ok": True, "success": True, "result": res}


@router.post("/api/ai-assist")
async def ai_assist_endpoint(req: AiAssistRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        return {"ok": False, "success": False, "error": "Không tìm thấy bài viết"}
    source_text = post.resolved_text or post.title or ""
    if not source_text or not source_text.strip():
        return {"ok": False, "success": False, "error": "Bài viết không có nội dung để xử lý"}
    
    if req.action == "integrated_script":
        res = await generate_integrated_script(
            text=source_text,
            language=req.language or "vi",
            script_length=req.script_length or "shorts_60s",
            custom_minutes=req.custom_minutes or 1.0,
            headline_style=req.headline_style or "sensational",
            aspect_ratio=req.aspect_ratio or "9:16",
            user_id=user.id
        )
    else:
        res = await run_ai_action(req.action or "summarize", source_text, user_id=user.id)

    # Persist the generated script to ActionLog for reload persistence & audit history
    if res and not res.startswith("Chưa cấu hình API"):
        try:
            action_label_map = {
                "integrated_script": "Kịch bản tích hợp",
                "script": "Kịch bản Shorts 60s",
                "script_long": "Kịch bản YouTube 3-5m",
                "summarize": "Tóm tắt 5W1H",
                "rewrite": "Tháp ngược",
                "headlines": "5 Tiêu đề",
                "translate": "Dịch bài",
                "deep_dive_15min": "Kịch bản chuyên sâu"
            }
            action_label = action_label_map.get(req.action, f"AI ({req.action})")
            log_entry = ActionLog(
                user_id=user.id,
                action="ai_assist",
                entity_type="raw_post",
                entity_id=post.id,
                message=action_label,
                details=res
            )
            db.add(log_entry)
            db.commit()
        except Exception:
            db.rollback()

    return {
        "ok": True,
        "success": True,
        "result": res,
        "usage": {"used": 1, "limit": 9999}
    }


@router.post("/api/ai/script-scenes")
async def get_script_scenes_endpoint(req: ScriptScenesRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    script = req.script_text or post.edited_text or post.resolved_text or ""
    scenes = await analyze_script_scenes(script, aspect_ratio=req.aspect_ratio or "9:16", user_id=user.id)
    return {"ok": True, "success": True, "scenes": scenes}


@router.post("/api/ai/generate-scene-image")
async def generate_scene_image_endpoint(req: GenerateSceneImageRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    from app.services.ai_image import generate_image
    out_dir = settings.outputs_dir / f"post_{req.post_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"scene_{req.post_id}_{req.scene_id}_{int(datetime.now().timestamp())}.png"
    ok = await generate_image(req.prompt, out_file, aspect=req.aspect_ratio or "9:16")
    if ok and out_file.exists():
        media = RawPostMedia(
            raw_post_id=req.post_id,
            media_type="photo",
            local_path=str(out_file),
            file_size_bytes=out_file.stat().st_size,
            origin="manual"
        )
        db.add(media)
        db.commit()
        db.refresh(media)
        return {
            "ok": True,
            "success": True,
            "media_id": media.id,
            "image_url": f"/media/download?path={quote(str(out_file))}",
            "file_path": str(out_file)
        }
    return {"ok": False, "success": False, "error": "Không thể tạo ảnh minh họa bằng AI"}


@router.post("/api/ai/generate-all-scenes")
async def generate_all_scenes_endpoint(req: GenerateAllScenesRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    from app.services.ai_image import generate_image
    out_dir = settings.outputs_dir / f"post_{req.post_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    
    generated = []
    for sc in req.scenes:
        sid = sc.get("scene_id", 1)
        prompt = sc.get("ai_prompt") or sc.get("scene_description") or ""
        if not prompt:
            continue
        out_file = out_dir / f"scene_{req.post_id}_{sid}_{int(datetime.now().timestamp())}.png"
        ok = await generate_image(prompt, out_file, aspect=req.aspect_ratio or "9:16")
        if ok and out_file.exists():
            media = RawPostMedia(
                raw_post_id=req.post_id,
                media_type="photo",
                local_path=str(out_file),
                file_size_bytes=out_file.stat().st_size,
                origin="manual"
            )
            db.add(media)
            db.commit()
            db.refresh(media)
            generated.append({
                "scene_id": sid,
                "media_id": media.id,
                "image_url": f"/media/download?path={quote(str(out_file))}",
                "file_path": str(out_file)
            })
    return {"ok": True, "success": True, "generated": generated, "count": len(generated)}


@router.post("/api/ai/extract-voiceover")
async def extract_voiceover_endpoint(
    req: ExtractVoiceoverRequest,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    from app.services.voice_studio import clean_voiceover_script

    raw_text = req.script_text or ""
    post = None
    if req.post_id:
        post = db.query(RawPost).filter_by(id=req.post_id).first()
        if not raw_text and post:
            raw_text = post.edited_text or post.resolved_text or post.title or ""

    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="Không có nội dung kịch bản để trích xuất lời bình")

    clean_text = clean_voiceover_script(raw_text)

    # Persist clean text to post if requested
    if post and req.save_to_post and clean_text.strip():
        post.edited_text = clean_text.strip()
        db.commit()

    return {
        "ok": True,
        "success": True,
        "voiceover": clean_text,
        "post_id": req.post_id,
        "character_count": len(clean_text),
        "word_count": len(clean_text.split())
    }


@router.post("/api/ai/render-scene-video")
async def render_scene_video_endpoint(
    req: RenderSceneVideoRequest,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    from app.services.voice_studio import clean_voiceover_script
    raw_script = req.script_text or post.edited_text or post.resolved_text or post.title or ""
    clean_voiceover = clean_voiceover_script(raw_script)

    lang = req.language or "vi"
    ratio = req.aspect_ratio or "9:16"
    theme = req.theme or "red"
    voice = req.voice or default_voice_for(lang)
    hook_title = req.hook_title or post.title or ""

    # Resolve scene images from client payload or DB
    resolved_images: List[str] = []
    if req.scene_images and len(req.scene_images) > 0:
        for p in req.scene_images:
            if p:
                resolved_images.append(str(_resolve_input_media(str(p), "ảnh phân cảnh")))

    sanitized_scenes: Optional[List[Dict[str, Any]]] = None
    if req.scenes is not None:
        sanitized_scenes = []
        for sc in req.scenes:
            if not isinstance(sc, dict):
                sanitized_scenes.append(sc)
                continue
            sc_clean = copy.deepcopy(sc)
            first_resolved: Optional[str] = None
            for key in ("file_path", "image_path", "local_path"):
                val = sc_clean.get(key)
                if val:
                    rp = _resolve_input_media(str(val), "ảnh phân cảnh")
                    sc_clean[key] = str(rp)
                    if first_resolved is None:
                        first_resolved = str(rp)
            if not resolved_images and first_resolved:
                resolved_images.append(first_resolved)
            sanitized_scenes.append(sc_clean)

    # Fallback to post media items if no images provided
    if not resolved_images:
        for m in post.media_items:
            if m.media_type == "photo" and m.local_path:
                rp = resolve_media_path(str(m.local_path), media_only=True)
                if rp:
                    resolved_images.append(str(rp))

    res = await produce_full_video_pipeline(
        post_id=post.id,
        script_text=clean_voiceover,
        scenes=sanitized_scenes,
        scene_images=resolved_images,
        hook_title=hook_title,
        theme=theme,
        voice=voice,
        speed=req.speed or 1.0,
        language=lang,
        aspect_ratio=ratio
    )

    if res.get("success"):
        res["script"] = {
            "voiceover": clean_voiceover,
            "hook_title": hook_title,
            "raw": raw_script
        }
        res["download_url"] = f"/media/download?path={quote(str(res.get('file_path', '')))}"
    return res


@router.get("/api/posts/{post_id}/ai-history")
def ai_history_endpoint(post_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    logs = db.query(ActionLog).filter(
        ActionLog.entity_type == "raw_post",
        ActionLog.entity_id == post_id,
        ActionLog.action == "ai_assist"
    ).order_by(ActionLog.id.desc()).limit(30).all()
    
    items = []
    for l in logs:
        user_name = l.user.full_name if (l.user and l.user.full_name) else (l.user.username if l.user else "AI")
        items.append({
            "id": l.id,
            "label": l.message or "Kịch bản AI",
            "user": user_name,
            "created_at": l.created_at.strftime("%H:%M %d/%m") if l.created_at else "",
            "text": l.details or ""
        })
    return {"ok": True, "items": items, "history": items}


# 2. Article Scraping
@router.post("/api/posts/{post_id}/fetch-article")
async def fetch_article_endpoint(post_id: int, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    res = await fetch_article_for_post(post_id)
    return {
        "ok": bool(res),
        "success": bool(res),
        "message": "Đã lấy toàn văn bài viết thành công" if res else "Không trích được nội dung bài (trang video, chặn truy cập hoặc cần đăng nhập)"
    }


# 3. Media Management
@router.post("/api/fetch-original-media")
async def fetch_media_endpoint(req: PostIdRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    from app.services.media_fetcher import download_media_for_post
    await download_media_for_post(post.id)
    return {"ok": True, "success": True, "message": "Đã hoàn thành nạp media gốc"}


@router.post("/api/media/{item_id}/download-from-source")
async def redownload_media_item(item_id: int, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    item = db.query(RawPostMedia).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy mục media")
    from app.services.media_fetcher import download_media_file
    from app.services.media_storage import prepare_media_target_path, file_sha256

    url = item.url or getattr(item, "remote_url", None) or (item.local_path if str(item.local_path or "").startswith("http") else None)
    if not url:
        return {"ok": False, "success": False, "error": "Mục media không có địa chỉ tải từ xa"}

    curr_path = str(item.local_path or "")
    tgt_path: Optional[Path] = None
    if curr_path and not curr_path.startswith("http") and not has_path_traversal(curr_path):
        cand = Path(curr_path)
        if not cand.is_absolute():
            norm_rel = curr_path.replace("\\", "/").lstrip("/")
            if norm_rel.lower().startswith("data/"):
                norm_rel = norm_rel[5:].lstrip("/")
            cand = (settings.data_dir / norm_rel).resolve()
        else:
            cand = cand.resolve()
        allowed_media_roots = (
            settings.raw_media_dir.resolve(),
            settings.outputs_dir.resolve(),
        )
        data_root_res = settings.data_dir.resolve()
        has_dot_segment = True
        if cand.is_relative_to(data_root_res):
            has_dot_segment = any(p.startswith(".") for p in cand.relative_to(data_root_res).parts)
        if any(cand.is_relative_to(r) for r in allowed_media_roots) and not has_dot_segment and not cand.name.startswith("."):
            tgt_path = cand
    if tgt_path is None:
        ext = ".mp4" if item.media_type == "video" else ".jpg"
        tgt_path = prepare_media_target_path(item.raw_post_id, f"media_{item.id}{ext}")

    if str(item.media_type or "").strip().lower() == "video":
        ok = await download_media_file(url, str(tgt_path), media_type=item.media_type)
    else:
        ok = await download_media_file(url, str(tgt_path))
    if ok and tgt_path.exists():
        item.local_path = str(tgt_path)
        item.file_size_bytes = tgt_path.stat().st_size
        item.file_sha256 = file_sha256(tgt_path)
        db.commit()
        return {"ok": True, "success": True, "local_path": str(tgt_path), "file_sha256": item.file_sha256}
    return {"ok": False, "success": False, "error": "Không thể tải tệp tin từ nguồn"}


# 4. AI Media & Vision OCR
_AI_MEDIA_JOBS: Dict[str, Dict[str, Any]] = {}


@router.post("/api/ai-media")
async def ai_media_endpoint(req: AiMediaRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    action = (req.action or "image_describe").strip().lower()

    # If explicit image generation is requested
    if action == "generate_image":
        post = db.query(RawPost).filter_by(id=req.post_id).first()
        if not post:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
        from app.services.ai_image import generate_image
        from app.services.media_storage import file_sha256
        prompt = req.prompt or "Hình ảnh minh họa tin tức chuyên nghiệp, phong cách phóng sự chân thực"
        out_dir = settings.outputs_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"ai_media_{req.post_id}_{int(datetime.now().timestamp())}_{uuid.uuid4().hex[:6]}.png"
        ok = await generate_image(prompt, out_file)
        job_id = f"job_media_{req.post_id}_{uuid.uuid4().hex[:8]}"
        if ok and out_file.exists():
            f_size = out_file.stat().st_size
            f_sha = file_sha256(out_file)
            media = RawPostMedia(
                raw_post_id=req.post_id,
                media_type="photo",
                local_path=str(out_file),
                file_size_bytes=f_size,
                file_sha256=f_sha,
                origin="ai",
            )
            db.add(media)
            db.flush()
            job_data = {
                "id": job_id,
                "status": "completed",
                "action": action,
                "label": "Tạo ảnh minh họa AI",
                "model": req.model or "gemini",
                "result": str(out_file),
                "description": str(out_file),
                "media_path": str(out_file),
                "error": None,
            }
            _AI_MEDIA_JOBS[job_id] = job_data
            try:
                log_entry = ActionLog(
                    user_id=user.id if user else None,
                    action="ai_media",
                    entity_type="raw_post",
                    entity_id=req.post_id,
                    message="Tạo ảnh minh họa AI",
                    details=json.dumps({
                        "job_id": job_id,
                        "label": "Tạo ảnh minh họa AI",
                        "media_item_id": media.id,
                        "status": "completed",
                        "result": str(out_file),
                        "error": None,
                        "result_file": str(out_file),
                    }, ensure_ascii=False),
                )
                db.add(log_entry)
            except Exception as e_log:
                logger.warning(f"Failed to prepare ai_media generate_image log: {e_log}")
            db.commit()
            return {
                "ok": True,
                "success": True,
                "job_id": job_id,
                "media_id": media.id,
                "media_path": str(out_file),
                "file_size_bytes": f_size,
                "file_sha256": f_sha,
            }
        err_msg = "Không thể tạo ảnh minh họa bằng AI"
        _AI_MEDIA_JOBS[job_id] = {
            "id": job_id,
            "status": "failed",
            "action": action,
            "label": "Tạo ảnh minh họa AI",
            "model": req.model or "gemini",
            "result": "",
            "description": "",
            "media_path": None,
            "error": err_msg,
        }
        try:
            log_entry = ActionLog(
                user_id=user.id if user else None,
                action="ai_media",
                entity_type="raw_post",
                entity_id=req.post_id,
                message="Tạo ảnh minh họa AI",
                details=json.dumps({
                    "job_id": job_id,
                    "label": "Tạo ảnh minh họa AI",
                    "media_item_id": None,
                    "status": "failed",
                    "result": "",
                    "error": err_msg,
                    "result_file": None,
                }, ensure_ascii=False),
            )
            db.add(log_entry)
            db.commit()
        except Exception as e_log:
            logger.warning(f"Failed to log ai_media generate_image failure: {e_log}")
        return {"ok": False, "success": False, "job_id": job_id, "error": err_msg}

    # F13: Multimodal Vision/OCR Media Describe Analysis
    from app.services.ai_copilot import describe_media

    # Resolve target media file path
    media_file_path: Optional[str] = None
    if req.media_path:
        media_file_path = str(_resolve_input_media(req.media_path, "media"))
    if not media_file_path:
        mid = req.media_item_id or req.media_id
        if mid:
            m_item = db.query(RawPostMedia).filter_by(id=mid).first()
            if m_item:
                raw_db_path = m_item.local_path or m_item.file_path
                if raw_db_path:
                    media_file_path = str(_resolve_input_media(str(raw_db_path), "media"))
        if not media_file_path:
            first_media = db.query(RawPostMedia).filter_by(raw_post_id=req.post_id).first()
            if first_media:
                raw_db_path = first_media.local_path or first_media.file_path
                if raw_db_path:
                    media_file_path = str(_resolve_input_media(str(raw_db_path), "media"))

    job_id = f"job_media_{req.post_id}_{uuid.uuid4().hex[:8]}"
    desc_result = await describe_media(
        media_path=media_file_path,
        prompt=req.prompt,
        action=action,
        user_id=user.id if user else None
    )

    is_ok = (
        isinstance(desc_result, dict)
        and bool(desc_result.get("ok", desc_result.get("success", True)))
        and bool(desc_result.get("success", desc_result.get("ok", True)))
        and desc_result.get("status") != "failed"
    )
    job_status = "completed" if is_ok else "failed"
    desc_text = (desc_result.get("description") or desc_result.get("result") or "") if isinstance(desc_result, dict) else ""
    err_msg = None if is_ok else (
        (desc_result.get("error") if isinstance(desc_result, dict) else None)
        or desc_text
        or "Không thể phân tích tệp media bằng AI"
    )

    job_data = {
        "id": job_id,
        "status": job_status,
        "action": action,
        "label": "Mô tả ảnh & OCR" if "describe" in action else "Kiểm chứng ảnh",
        "model": req.model or "gemini",
        "result": desc_text if is_ok else "",
        "description": desc_text if is_ok else "",
        "media_path": media_file_path,
        "error": err_msg
    }
    _AI_MEDIA_JOBS[job_id] = job_data

    # Persist AI media analysis to ActionLog for reload persistence
    try:
        log_entry = ActionLog(
            user_id=user.id if user else None,
            action="ai_media",
            entity_type="raw_post",
            entity_id=req.post_id,
            message=job_data["label"],
            details=json.dumps({
                "job_id": job_id,
                "label": job_data["label"],
                "media_item_id": req.media_item_id or req.media_id,
                "status": job_status,
                "result": job_data["result"],
                "error": err_msg,
                "result_file": media_file_path
            }, ensure_ascii=False)
        )
        db.add(log_entry)
        db.commit()
    except Exception as e_log:
        logger.warning(f"Failed to log ai_media action: {e_log}")

    return {
        "ok": is_ok,
        "success": is_ok,
        "status": job_status,
        "job_id": job_id,
        "job": job_data,
        "description": desc_text if is_ok else "",
        "result": desc_text if is_ok else "",
        "error": err_msg,
        "media_path": media_file_path
    }


@router.get("/api/ai-media/jobs/{job_id}")
def ai_media_job_status(job_id: str, user: User = Depends(get_current_user)):
    job = _AI_MEDIA_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy công việc AI media")
    return {"ok": True, "success": True, "job": job}


@router.get("/api/posts/{post_id}/ai-media-history")
def ai_media_history_endpoint(post_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    logs = db.query(ActionLog).filter(
        ActionLog.entity_type == "raw_post",
        ActionLog.entity_id == post_id,
        ActionLog.action == "ai_media"
    ).order_by(ActionLog.id.desc()).all()
    items = []
    for l in logs:
        try:
            payload = json.loads(l.details) if l.details else {}
            items.append({
                "id": l.id,
                "label": payload.get("label", l.message or "AI Xem Ảnh"),
                "media_item_id": payload.get("media_item_id"),
                "created_at": l.created_at.isoformat() if l.created_at else "",
                "status": payload.get("status", "completed"),
                "result": payload.get("result", ""),
                "error": payload.get("error"),
                "result_file": payload.get("result_file")
            })
        except Exception:
            pass
    media_items = db.query(RawPostMedia).filter_by(raw_post_id=post_id).all()
    return {
        "ok": True,
        "success": True,
        "items": items,
        "media": [{"id": m.id, "type": m.media_type, "path": m.local_path} for m in media_items]
    }


# 5. Video Production & Remix
@router.post("/api/produce-video")
async def produce_video_endpoint(req: VideoRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    res = await produce_full_video_pipeline(
        post_id=req.post_id,
        theme=req.theme or "red",
        voice=req.voice or "edge:vi-VN-HoaiMyNeural",
        speed=req.speed or 1.0,
        language=req.language or "vi",
        aspect_ratio=req.aspect_ratio or "9:16"
    )
    if isinstance(res, dict):
        if "ok" in res and "success" not in res:
            res["success"] = res["ok"]
        elif "success" in res and "ok" not in res:
            res["ok"] = res["success"]
    return res


@router.post("/api/remix-video")
async def remix_video_endpoint(req: VideoRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    res = await execute_smart_video_remix(
        post_id=req.post_id,
        language=req.language or "vi",
        aspect_ratio=req.aspect_ratio or "9:16",
        voice_key=req.voice
    )
    if isinstance(res, dict):
        if "ok" in res and "success" not in res:
            res["success"] = res["ok"]
        elif "success" in res and "ok" not in res:
            res["ok"] = res["success"]
    return res


@router.post("/api/full-auto-pipeline")
async def full_auto_pipeline_endpoint(req: VideoRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    lang = req.language or "vi"
    ratio = req.aspect_ratio or "9:16"
    theme = req.theme or "red"
    default_voice = req.voice or default_voice_for(lang)

    # 1. Step 1: Automated Script Generation (5W1H + Inverted Pyramid)
    source_text = post.resolved_text or post.title or ""
    raw_script = post.edited_text or ""
    if not raw_script.strip() or len(raw_script.strip()) < 50:
        raw_script = await generate_integrated_script(
            text=source_text,
            language=lang,
            script_length=req.script_length or "shorts_60s",
            custom_minutes=req.custom_minutes or 1.0,
            headline_style=req.headline_style or "sensational",
            aspect_ratio=ratio,
            user_id=user.id
        )
        # Persist generated script into ActionLog for reload persistence & audit history
        if raw_script and not raw_script.startswith("Chưa cấu hình API"):
            try:
                log_entry = ActionLog(
                    user_id=user.id,
                    action="ai_assist",
                    entity_type="raw_post",
                    entity_id=post.id,
                    message="Kịch bản tích hợp",
                    details=raw_script
                )
                db.add(log_entry)
                db.commit()
            except Exception:
                db.rollback()

    # 2. Step 2: Extract Clean Voiceover & Persist to post.edited_text
    from app.services.voice_studio import clean_voiceover_script
    clean_voiceover = clean_voiceover_script(raw_script)
    if clean_voiceover.strip():
        post.edited_text = clean_voiceover.strip()
        db.commit()
    else:
        clean_voiceover = raw_script.strip()

    # 3. Step 3: Visual Scene Breakdown from HÌNH ẢNH GỢI Ý
    scenes = await analyze_script_scenes(raw_script, aspect_ratio=ratio, user_id=user.id)
    if not scenes:
        # Fallback scene if LLM returns empty
        scenes = [{
            "scene_id": 1,
            "timestamp_estimate": "00:00 - 00:10",
            "spoken_text": clean_voiceover[:120],
            "scene_description": post.title or "Bản tin thời sự",
            "ai_prompt": f"High resolution news documentary editorial photography, 8k: {post.title or 'News'}"
        }]

    # 4. Step 4: Automated Image Generation for ALL Scenes
    from app.services.ai_image import generate_image
    out_dir = settings.outputs_dir / f"post_{post.id}"
    out_dir.mkdir(parents=True, exist_ok=True)

    img_engine = getattr(req, "image_engine", "flow") or "flow"
    img_model = getattr(req, "flow_model", None)

    scene_images: List[str] = []
    generated_media_records = []
    for sc in scenes:
        sid = sc.get("scene_id", 1)
        prompt = sc.get("ai_prompt") or sc.get("scene_description") or post.title or "News report"
        out_file = out_dir / f"scene_{post.id}_{sid}_{int(datetime.now().timestamp())}.png"
        ok = await generate_image(prompt, out_file, aspect=ratio, engine=img_engine, model=img_model)
        if ok and out_file.exists():
            media = RawPostMedia(
                raw_post_id=post.id,
                media_type="photo",
                local_path=str(out_file),
                file_size_bytes=out_file.stat().st_size,
                origin="ai"
            )
            db.add(media)
            db.commit()
            db.refresh(media)
            scene_images.append(str(out_file))
            generated_media_records.append({
                "scene_id": sid,
                "media_id": media.id,
                "file_path": str(out_file),
                "image_url": f"/media/download?path={quote(str(out_file))}"
            })
        else:
            # Fallback to cycling through existing post media if available
            photos = [m.local_path for m in post.media_items if m.media_type == "photo" and m.local_path and not str(m.local_path).startswith("http")]
            if photos:
                scene_images.append(str(photos[(sid - 1) % len(photos)]))

    # 5. Step 5: Multi-Scene Video Assembly with Ken Burns Motion
    res = await produce_full_video_pipeline(
        post_id=post.id,
        script_text=clean_voiceover,
        scenes=scenes,
        scene_images=scene_images,
        theme=theme,
        voice=default_voice,
        speed=req.speed or 1.0,
        language=lang,
        aspect_ratio=ratio
    )

    if res.get("success"):
        res["video_url"] = res.get("video_url") or f"/media/download?path={quote(str(res.get('file_path', '')))}"
        res["download_url"] = res.get("download_url") or f"/media/download?path={quote(str(res.get('file_path', '')))}"
        res["duration"] = res.get("duration") or res.get("duration_seconds", 0.0)
        res["pipeline_steps"] = [
            "1. AI viết kịch bản tích hợp chuẩn 5W1H & Tháp ngược",
            f"2. Bóc tách lời bình sạch & TTS giọng đọc ({default_voice})",
            f"3. Phân tích kịch bản thành {len(scenes)} phân cảnh trực quan",
            f"4. Tự động vẽ {len(scene_images)} ảnh minh họa cho toàn bộ phân cảnh",
            f"5. FFmpeg render video chuyển động Ken Burns ({ratio})"
        ]
        res["scenes"] = scenes
        res["scene_images"] = scene_images
        res["generated_media"] = generated_media_records
        res["script"] = {
            "voiceover": clean_voiceover,
            "raw": raw_script,
            "hook_title": post.title or ""
        }
    return res


# 6. Video Editor Endpoints
@router.post("/api/video-editor/script")
async def video_editor_script_endpoint(req: PostIdRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    content = post.resolved_text or post.title or ""
    res = await run_ai_action("video_script", content, user_id=user.id)
    from app.services.voice_studio import clean_voiceover_script
    clean_voice = clean_voiceover_script(res)
    hook_title = post.title or ""
    return {
        "ok": True,
        "success": True,
        "script": {
            "voiceover": clean_voice,
            "hook_title": hook_title,
            "raw": res
        }
    }


@router.post("/api/video-editor/voiceover")
async def video_editor_voiceover_endpoint(req: EditorVoiceoverRequest, user: User = Depends(require_editor)):
    out_dir = settings.outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"voiceover_editor_{int(datetime.now().timestamp())}.mp3"
    spoken_text = req.voiceover_text or req.text or ""
    if not spoken_text.strip():
        raise HTTPException(status_code=400, detail="Vui lòng cung cấp nội dung giọng đọc")
    chosen_voice = req.voice_key or req.voice or "edge:vi-VN-HoaiMyNeural"
    chosen_speed = req.voice_speed or req.speed or 1.0
    ok = await synthesize_to_file(spoken_text.strip(), chosen_voice, out_file, chosen_speed)
    if not ok or not out_file.exists():
        raise HTTPException(status_code=500, detail="Không thể tạo voiceover")
    from app.services.video_remixer import get_media_duration_seconds
    dur = get_media_duration_seconds(out_file)
    v_url = f"/media/download?path={quote(str(out_file))}"
    return {
        "ok": True,
        "success": True,
        "duration": dur,
        "duration_seconds": dur,
        "audio_url": v_url,
        "audio_path": str(out_file)
    }


@router.post("/api/video-editor/prepare-auto")
async def prepare_auto_video_studio(
    req: AutoStudioPrepareRequest,
    user: User = Depends(require_editor),
    db: Session = Depends(get_db),
):
    """Prepare the real script, narration, scene images, and subtitle cues for Video Studio."""
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")

    language = req.language or "vi"
    aspect = req.aspect_ratio or "9:16"
    raw_script = (req.script_text or "").strip()
    if len(raw_script) < 50:
        source = post.resolved_text or post.title or ""
        raw_script = await generate_integrated_script(
            text=source,
            language=language,
            script_length=req.script_length or "shorts_60s",
            custom_minutes=req.custom_minutes or 1.0,
            headline_style=req.headline_style or "sensational",
            aspect_ratio=aspect,
            user_id=user.id,
        )
    if not raw_script or raw_script.startswith(("Chưa cấu hình API key", "Lỗi kết nối")):
        raise HTTPException(status_code=502, detail=raw_script or "AI chưa tạo được kịch bản")

    from app.services.voice_studio import clean_voiceover_script, list_voices, get_default_video_voice, resolve_voice
    from app.services.video_languages import default_voice_for, language_of_voice
    from app.services.video_remixer import get_media_duration_seconds, generate_srt_subtitles, parse_srt_subtitles
    from app.services.flow_service import get_flow_config

    clean_voiceover = clean_voiceover_script(raw_script).strip()
    if len(clean_voiceover) < 20:
        raise HTTPException(status_code=422, detail="Không tách được lời bình có thể đọc từ kịch bản")
    post.edited_text = clean_voiceover
    db.commit()

    voice_key = req.voice_key or get_default_video_voice(db)
    if ":" not in voice_key and not voice_key.startswith(("profile:", "clone:")):
        voice_key = f"edge:{voice_key}"
    voice_info = resolve_voice(voice_key, db)
    voice_language = "vi" if voice_info.get("type") in ("profile", "vieneu") else language_of_voice(voice_info.get("key") or "")
    if voice_language != language:
        voice_key = f"edge:{default_voice_for(language)}"
    allowed_voices = {str(item.get("key")) for item in list_voices(user)}
    if voice_key not in allowed_voices:
        raise HTTPException(status_code=422, detail="Giọng đọc đã lưu không còn khả dụng cho tài khoản này")

    output_dir = settings.outputs_dir / f"post_{post.id}"
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(datetime.now().timestamp() * 1000)
    voice_path = output_dir / f"studio_auto_voice_{post.id}_{stamp}.mp3"
    ok = await synthesize_to_file(clean_voiceover, voice_key, voice_path, req.voice_speed or 1.0)
    if not ok or not voice_path.is_file():
        raise HTTPException(status_code=502, detail="Không tạo được tệp TTS; video chưa được xuất")
    voice_duration = get_media_duration_seconds(str(voice_path))
    if voice_duration <= 0:
        raise HTTPException(status_code=502, detail="Không đọc được thời lượng của tệp TTS")

    scenes = await analyze_script_scenes(raw_script, aspect_ratio=aspect, user_id=user.id)
    if not scenes:
        raise HTTPException(status_code=502, detail="AI chưa tạo được danh sách phân cảnh")
    for index, scene in enumerate(scenes, start=1):
        scene["scene_id"] = index
        scene["ai_prompt"] = (scene.get("ai_prompt") or scene.get("scene_description") or "").strip()
        if not scene["ai_prompt"]:
            raise HTTPException(status_code=422, detail=f"Phân cảnh {index} chưa có prompt ảnh")

    flow_config = get_flow_config()
    image_engine = str(flow_config.get("engine") or "flow")
    image_model = str(flow_config.get("model") or "") or None
    scene_weights = [max(1, len(str(scene.get("spoken_text") or "").split())) for scene in scenes]
    total_weight = sum(scene_weights)
    timeline_images = []
    cursor = 0.0
    for index, (scene, weight) in enumerate(zip(scenes, scene_weights), start=1):
        end = voice_duration if index == len(scenes) else cursor + voice_duration * weight / total_weight
        image_path = output_dir / f"studio_auto_scene_{post.id}_{stamp}_{index}.png"
        generated = await generate_image(
            scene["ai_prompt"], image_path, aspect=aspect, engine=image_engine, model=image_model
        )
        if not generated or not image_path.is_file():
            raise HTTPException(
                status_code=502,
                detail=f"Không tạo được ảnh cho phân cảnh {index} bằng cấu hình {image_engine}/{image_model or 'mặc định'}",
            )
        media = RawPostMedia(
            raw_post_id=post.id,
            media_type="photo",
            local_path=str(image_path),
            file_size_bytes=image_path.stat().st_size,
            origin="ai",
        )
        db.add(media)
        db.commit()
        db.refresh(media)
        timeline_images.append({
            "scene_id": index,
            "path": str(image_path),
            "url": f"/media/download?path={quote(str(image_path))}",
            "start": round(cursor, 3),
            "end": round(end, 3),
            "prompt": scene["ai_prompt"],
            "media_id": media.id,
        })
        scene["file_path"] = str(image_path)
        cursor = end

    srt_path = output_dir / f"studio_auto_subtitles_{post.id}_{stamp}.srt"
    generate_srt_subtitles(clean_voiceover, voice_duration, srt_path)
    srt_text = srt_path.read_text(encoding="utf-8") if srt_path.is_file() else ""
    subtitle_cues = parse_srt_subtitles(srt_text)
    if not subtitle_cues:
        raise HTTPException(status_code=502, detail="Không tạo được phụ đề SRT đồng bộ với giọng đọc")

    headline = post.title or ""
    for line in raw_script.splitlines():
        candidate = line.strip().lstrip("#*0123456789.-) ").strip()
        if candidate and len(candidate) < 140 and any(token in line.lower() for token in ("tiêu đề", "headline", "tít đề xuất")):
            headline = candidate.split(":", 1)[-1].strip() or headline
            break

    from app.services import studio_store
    saved_project = studio_store.save_project({
        "version": 1,
        "aspect": aspect,
        "bg": {"source": "color", "asset": None, "fit": "cover", "fill": "blur", "color": "#0F172A", "scale": 1, "dx": 0, "dy": 0},
        "trim": {"start": 0, "end": 0},
        "objects": [],
        "voice": {
            "language": language,
            "voice_key": voice_key,
            "text": clean_voiceover,
            "speed": req.voice_speed or 1.0,
            "voice_volume": 1.0,
            "original_volume": 0.0,
        },
        "timeline_images": timeline_images,
        "subtitle_cues": subtitle_cues,
        "subtitles_srt": srt_text,
        "headline": headline,
    }, user.username, post.id)

    return {
        "ok": True,
        "success": True,
        "post_id": post.id,
        "script": raw_script,
        "voiceover": clean_voiceover,
        "voice_key": voice_key,
        "voice_speed": req.voice_speed or 1.0,
        "voice_audio_path": str(voice_path),
        "voice_duration": voice_duration,
        "scenes": scenes,
        "timeline_images": timeline_images,
        "subtitle_cues": subtitle_cues,
        "subtitles_srt": srt_text,
        "headline": headline,
        "aspect_ratio": aspect,
        "language": language,
        "image_engine": image_engine,
        "image_model": image_model,
        "project_id": saved_project,
    }


@router.post("/api/video-editor/render")
async def custom_video_render_endpoint(req: CustomVideoRenderRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    out_dir = settings.outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"custom_video_{int(datetime.now().timestamp())}.mp4"

    extracted_images: List[str] = []
    if req.media_paths:
        for p in req.media_paths:
            if p:
                extracted_images.append(str(_resolve_input_media(str(p), "media")))
    if req.image_paths:
        for p in req.image_paths:
            if p:
                extracted_images.append(str(_resolve_input_media(str(p), "hình ảnh")))
    if req.background_asset:
        extracted_images.append(str(_resolve_input_media(str(req.background_asset), "ảnh nền")))

    stored_layers = []
    if req.layers:
        from app.services.studio_store import store_layers
        from app.services.video_editor_service import FRAME_SIZES
        frame_w, frame_h = FRAME_SIZES.get(req.aspect_ratio or "9:16", (1080, 1920))
        layer_dir = out_dir / f"layers_{int(datetime.now().timestamp() * 1000)}"
        stored_layers = store_layers(req.layers, frame_w, frame_h, layer_dir)

    # Generate or resolve voiceover audio
    resolved_audio_inputs: List[Path] = []
    for audio_field in (req.voiceover_audio, req.voiceover_path, req.audio_path):
        if audio_field:
            resolved_audio_inputs.append(_resolve_input_media(str(audio_field), "âm thanh"))

    voiceover_file = None
    if not req.media_paths and not req.image_paths and not req.background_asset and not req.layers and not req.voiceover_text and not resolved_audio_inputs:
        raise HTTPException(status_code=400, detail="Cần ít nhất một nguồn media, hình ảnh, lớp hoặc văn bản giọng đọc")
    if req.voiceover_text and req.voiceover_text.strip():
        v_voice = req.voice_key or req.voice or "edge:vi-VN-HoaiMyNeural"
        v_speed = req.voice_speed or 1.0
        voiceover_file = out_dir / f"voiceover_editor_{int(datetime.now().timestamp())}.mp3"
        synthesized = await synthesize_to_file(req.voiceover_text.strip(), v_voice, voiceover_file, v_speed)
        if not synthesized or not voiceover_file.is_file():
            raise HTTPException(status_code=502, detail="Không tạo được tệp TTS; video chưa được xuất")
    elif resolved_audio_inputs:
        voiceover_file = resolved_audio_inputs[0]

    # Save project if passed
    if req.project and req.post_id:
        try:
            from app.services import studio_store
            studio_store.save_project(req.project, user.username, req.post_id)
        except Exception:
            pass

    from app.services.video_editor_service import render_custom_edited_video
    scene_timeline = []
    for scene in req.timeline_images or []:
        if not isinstance(scene, dict) or not scene.get("path"):
            continue
        scene_path = _resolve_input_media(str(scene["path"]), "ảnh phân cảnh")
        start = max(0.0, float(scene.get("start", 0) or 0))
        end = float(scene.get("end", 0) or 0)
        if end <= start:
            raise HTTPException(status_code=422, detail="Khoảng thời gian của ảnh phân cảnh không hợp lệ")
        scene_timeline.append({"path": str(scene_path), "start": start, "end": end})
    subtitles_text = req.subtitles_srt or ""
    if len(subtitles_text.encode("utf-8")) > 1_000_000:
        raise HTTPException(status_code=413, detail="Tệp phụ đề vượt quá giới hạn cho phép")
    spec = {
        "post_id": req.post_id or 0,
        "aspect_ratio": req.aspect_ratio or "9:16",
        "header_text": req.header_text or "BẢN TIN NÓNG 24H",
        "headline_text": req.headline_text or "",
        "source_text": req.source_text or "iNew",
        "footer_text": req.footer_text or "iNew • THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI",
        "theme": req.theme or "red",
        "source_media": extracted_images,
        "scene_timeline": scene_timeline,
        "voiceover_audio": str(voiceover_file) if voiceover_file and voiceover_file.exists() else None,
        "layers": stored_layers if stored_layers else None,
        "start_time": req.start_time or 0.0,
        "end_time": req.end_time,
        "voice_volume": req.voice_volume if req.voice_volume is not None else 1.0,
        "original_volume": req.original_volume if req.original_volume is not None else 0.2,
        "output_path": str(out_file)
    }
    rendered_path = await asyncio.to_thread(render_custom_edited_video, spec)
    if not rendered_path.is_file() or rendered_path.stat().st_size < 1000:
        raise HTTPException(status_code=502, detail="FFmpeg không tạo được video hoàn chỉnh")
    from app.services.proc import FFPROBE_BIN, CREATE_NO_WINDOW
    try:
        probe_kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "check": False,
            "timeout": 20,
        }
        if sys.platform == "win32":
            probe_kwargs["creationflags"] = CREATE_NO_WINDOW
        probe = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name", "-of", "json", str(rendered_path)],
            **probe_kwargs,
        )
        if probe.returncode != 0:
            raise HTTPException(status_code=502, detail="FFprobe không xác nhận được video đầu ra")
        probe_data = json.loads(probe.stdout or "{}")
        streams = probe_data.get("streams", [])
        video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
        audio_stream = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
        verified_duration = float((probe_data.get("format") or {}).get("duration") or 0)
    except HTTPException:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError, ValueError, TypeError) as e:
        logger.warning(f"FFprobe verification failed for {rendered_path}: {e}")
        raise HTTPException(status_code=502, detail="FFprobe không xác nhận được video đầu ra")
    if not video_stream or verified_duration <= 0:
        raise HTTPException(status_code=502, detail="FFprobe không xác nhận được video đầu ra")
    if voiceover_file and (not audio_stream or audio_stream.get("codec_name") != "aac"):
        raise HTTPException(status_code=502, detail="FFprobe không xác nhận được âm thanh TTS AAC")

    subtitles_path = None
    if subtitles_text.strip():
        subtitles_path = rendered_path.with_suffix(".srt")
        subtitles_path.write_text(subtitles_text, encoding="utf-8")

    vid_id = None
    if req.post_id:
        try:
            rec = GeneratedVideo(
                raw_post_id=req.post_id,
                status="ready",
                video_type="custom_editor",
                file_path=str(rendered_path),
                hook_title=req.headline_text or req.header_text or "Video Tùy Chỉnh"
            )
            db.add(rec)
            db.commit()
            db.refresh(rec)
            vid_id = rec.id
        except Exception:
            db.rollback()

    dur = verified_duration
    v_url = f"/media/download?path={quote(str(rendered_path))}"

    return {
        "ok": True,
        "success": True,
        "video_id": vid_id,
        "file_path": str(rendered_path),
        "video_url": v_url,
        "download_url": v_url,
        "duration": dur,
        "duration_seconds": dur,
        "subtitles_srt": str(subtitles_path) if subtitles_path else None,
        "subtitles_url": f"/media/download?path={quote(str(subtitles_path))}" if subtitles_path else None,
    }


# 7. AI Media - Enhanced with Free Image Generation & Web Image Search
# POST /api/ai-media-free - Generate images using Pollinations.ai (free tier)
@router.post("/api/ai-media-free")
async def ai_media_free_endpoint(req: AiMediaRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    prompt = req.prompt or "Hình ảnh minh họa tin tức chuyên nghiệp, phong cách phóng sự chân thực"
    out_dir = settings.outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"ai_media_{req.post_id}_{int(datetime.now().timestamp())}.png"
    
    try:
        ok = await generate_image(prompt, out_file)
        if not ok or not out_file.exists():
            raise HTTPException(status_code=500, detail="Không thể tạo ảnh miễn phí")
        
        return {
            "success": True,
            "asset": str(out_file),
            "message": "Ảnh đã được tạo thành công bằng Pollinations.ai"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi tạo ảnh miễn phí: {str(e)}")


# POST /api/image-search - Search for real images from web
@router.post("/api/image-search")
async def image_search_endpoint(req: ImageSearchRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    query = req.query
    engines = req.engines or ["bing", "duckduckgo"]
    max_results = req.max_results or 20
    
    if not query or not query.strip():
        raise HTTPException(status_code=400, detail="Cần có truy vấn tìm kiếm")
    
    try:
        results = await search_images_multi_engine(query, engines, max_results)
        return {
            "success": True,
            "results": results,
            "query": query,
            "engines": engines,
            "count": len(results)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi tìm kiếm ảnh: {str(e)}")


# POST /api/image-search/download - Download an image
@router.post("/api/image-search/download")
async def download_image_endpoint(req: ImageDownloadRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    if not req.image_url:
        raise HTTPException(status_code=400, detail="Cần có URL ảnh")

    from app.services.media_fetcher import is_public_http_url
    if not is_public_http_url(req.image_url):
        raise HTTPException(status_code=403, detail="Đường dẫn ảnh không được phép tải xuống")

    output_path = req.output_path
    if not output_path:
        out_dir = settings.outputs_dir / (f"post_{req.post_id}" if req.post_id else "web_images")
        out_dir.mkdir(parents=True, exist_ok=True)
        filename = f"web_img_{int(datetime.now().timestamp())}_{uuid.uuid4().hex[:6]}.jpg"
        output_path = str(out_dir / filename)
    else:
        if has_path_traversal(output_path):
            raise HTTPException(status_code=403, detail="Đường dẫn không hợp lệ")
        decoded_out = unquote(output_path.strip())
        out_p = Path(decoded_out)
        data_root = settings.data_dir.resolve()
        if not out_p.is_absolute():
            norm_rel = decoded_out.replace("\\", "/").lstrip("/")
            if norm_rel.lower().startswith("data/"):
                norm_rel = norm_rel[5:].lstrip("/")
            out_p = (data_root / norm_rel).resolve()
        else:
            out_p = out_p.resolve()
        allowed_dl_roots = (
            settings.outputs_dir.resolve(),
            settings.raw_media_dir.resolve(),
            settings.edited_media_dir.resolve(),
            settings.avatars_dir.resolve(),
            (settings.data_dir / "studio" / "assets").resolve(),
        )
        if not any(out_p.is_relative_to(r) for r in allowed_dl_roots):
            raise HTTPException(status_code=403, detail="Đường dẫn nằm ngoài thư mục media được phép")
        rel_parts = [p.lower() for p in out_p.relative_to(data_root).parts]
        if (
            any(p.startswith(".") or p.startswith("flow_login_tmp_") for p in rel_parts)
            or out_p.name.lower().startswith("ak_news.db")
            or out_p.suffix.lower() not in ALLOWED_IMAGE_DOWNLOAD_SUFFIXES
        ):
            raise HTTPException(status_code=403, detail="Tên tệp hoặc định dạng ảnh đích không hợp lệ")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        output_path = str(out_p)

    try:
        success = await download_image(req.image_url, output_path)
        if success:
            from app.services.ai_image import validate_image_bytes
            if not validate_image_bytes(Path(output_path).read_bytes()):
                Path(output_path).unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="Nội dung tải xuống không phải là ảnh hợp lệ")
            media_item_id = None
            if req.post_id:
                post = db.query(RawPost).filter_by(id=req.post_id).first()
                if post:
                    f_size = Path(output_path).stat().st_size if Path(output_path).exists() else 0
                    media = RawPostMedia(
                        raw_post_id=post.id,
                        media_type="photo",
                        file_path=output_path,
                        file_size_bytes=f_size,
                        origin="web_search",
                        remote_url=req.image_url
                    )
                    db.add(media)
                    db.commit()
                    db.refresh(media)
                    media_item_id = media.id
            return {
                "ok": True,
                "success": True,
                "message": "Ảnh đã được tải về và gắn vào bài viết",
                "file_path": output_path,
                "media_id": media_item_id
            }
        else:
            raise HTTPException(status_code=500, detail="Không thể tải ảnh")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi tải ảnh: {str(e)}")


# 8. Publishing & System
@router.get("/api/publish-targets")
def get_publish_targets(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    targets = db.query(PublishTarget).filter_by(is_active=True).all()
    return {"ok": True, "targets": [{"id": t.id, "name": t.name, "platform": t.platform} for t in targets]}


@router.post("/api/publish-video")
async def publish_video_endpoint(req: PublishVideoRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    v_path_str = req.video_rel_path or req.video_path or ""
    if has_path_traversal(v_path_str):
        raise HTTPException(status_code=403, detail="Đường dẫn không hợp lệ")
    video_abs = resolve_media_path(v_path_str, media_only=True)
    if not video_abs or not video_abs.exists():
        raise HTTPException(status_code=404, detail="Tệp video không tồn tại")

    if not req.target_ids:
        raise HTTPException(status_code=400, detail="Cần chọn ít nhất một nền tảng xuất bản")
    results = await dispatch_video_to_targets(
        post_id=req.post_id,
        video_path=video_abs,
        target_ids=req.target_ids,
        script_data=req.script_data or req.script
    )
    return {"ok": True, "success": True, "results": results}


@router.post("/api/open-in-finder")
def open_in_finder_endpoint(req: PostIdRequest, user: User = Depends(get_current_user)):
    pack_dir = settings.outputs_dir / f"capcut_pack_post_{req.post_id}"
    if not pack_dir.exists():
        pack_dir = settings.outputs_dir
    pack_dir.mkdir(parents=True, exist_ok=True)
    try:
        if hasattr(os, "startfile"):
            os.startfile(str(pack_dir))
        elif sys.platform == "darwin":
            subprocess.run(["open", str(pack_dir)])
        else:
            subprocess.run(["xdg-open", str(pack_dir)])
        return {"ok": True, "success": True}
    except Exception as e:
        logger.warning(f"Could not open directory on system: {e}")
        return {"ok": True, "success": True, "path": str(pack_dir)}


@router.get("/api/media/download")
@router.get("/media/download")
def download_media_file(
    path: str = Query(...),
    download: bool = Query(False),
    user: User = Depends(get_current_user)
):
    if has_path_traversal(path):
        raise HTTPException(status_code=400, detail="Đường dẫn không hợp lệ")
    target = resolve_media_path(path, media_only=True)
    if not target or not target.is_file():
        raise HTTPException(status_code=404, detail="Tệp tin không tồn tại trên máy chủ")

    mime_type, _ = mimetypes.guess_type(str(target))
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(target),
        media_type=mime_type or "application/octet-stream",
        filename=target.name,
        content_disposition_type=disposition
    )
