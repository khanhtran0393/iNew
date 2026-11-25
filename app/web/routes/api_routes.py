import os
import json
import asyncio
import mimetypes
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Union

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query, Body, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from app.config import settings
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

router = APIRouter(prefix="", tags=["api"])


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
    output_path: str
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
    voice: Optional[str] = "edge:vi-VN-HoaiMyNeural"
    aspect_ratio: Optional[str] = "9:16"
    script_text: Optional[str] = None
    hook_title: Optional[str] = ""


class AiActionRequest(BaseModel):
    action: Optional[str] = "summarize"
    text: Optional[str] = ""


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
    res = await run_ai_action(act, txt, user_id=user.id)
    return {"ok": True, "success": True, "result": res}


@router.post("/api/ai-assist")
async def ai_assist_endpoint(req: AiAssistRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        return {"ok": False, "success": False, "error": "Không tìm thấy bài viết"}
    source_text = post.resolved_text or post.title or ""
    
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
    out_dir = Path("data/outputs") / f"post_{req.post_id}"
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
    out_dir = Path("data/outputs") / f"post_{req.post_id}"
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
        resolved_images = [str(p) for p in req.scene_images if p and os.path.exists(str(p))]
    elif req.scenes and len(req.scenes) > 0:
        for sc in req.scenes:
            img_path = sc.get("file_path") or sc.get("image_path") or sc.get("local_path")
            if img_path and os.path.exists(str(img_path)):
                resolved_images.append(str(img_path))

    # Fallback to post media items if no images provided
    if not resolved_images:
        for m in post.media_items:
            if m.media_type == "photo" and m.local_path and os.path.exists(str(m.local_path)):
                resolved_images.append(str(m.local_path))

    res = await produce_full_video_pipeline(
        post_id=post.id,
        script_text=clean_voiceover,
        scenes=req.scenes,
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
    from app.services.media_storage import prepare_media_target_path

    url = item.url or getattr(item, "remote_url", None) or (item.local_path if str(item.local_path or "").startswith("http") else None)
    if not url:
        return {"ok": False, "success": False, "error": "Mục media không có địa chỉ tải từ xa"}

    curr_path = str(item.local_path or "")
    if not curr_path or curr_path.startswith("http"):
        ext = ".mp4" if item.media_type == "video" else ".jpg"
        tgt_path = prepare_media_target_path(item.raw_post_id, f"media_{item.id}{ext}")
    else:
        tgt_path = Path(curr_path)

    ok = await download_media_file(url, str(tgt_path))
    if ok and tgt_path.exists():
        item.local_path = str(tgt_path)
        item.file_size_bytes = tgt_path.stat().st_size
        db.commit()
        return {"ok": True, "success": True, "local_path": str(tgt_path)}
    return {"ok": False, "success": False, "error": "Không thể tải tệp tin từ nguồn"}


# 4. AI Media & Vision OCR
_AI_MEDIA_JOBS: Dict[str, Dict[str, Any]] = {}


@router.post("/api/ai-media")
async def ai_media_endpoint(req: AiMediaRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    action = (req.action or "image_describe").strip().lower()

    # If explicit image generation is requested
    if action == "generate_image":
        from app.services.ai_image import generate_image
        prompt = req.prompt or "Hình ảnh minh họa tin tức chuyên nghiệp, phong cách phóng sự chân thực"
        out_dir = Path("data/outputs")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"ai_media_{req.post_id}_{int(datetime.now().timestamp())}.png"
        ok = await generate_image(prompt, out_file)
        if ok and out_file.exists():
            media = RawPostMedia(
                raw_post_id=req.post_id,
                media_type="photo",
                local_path=str(out_file),
                is_downloaded=True
            )
            db.add(media)
            db.commit()
            return {"ok": True, "success": True, "media_path": str(out_file)}
        return {"ok": False, "success": False, "error": "Không thể tạo ảnh minh họa bằng AI"}

    # F13: Multimodal Vision/OCR Media Describe Analysis
    from app.services.ai_copilot import describe_media
    import uuid

    # Resolve target media file path
    media_file_path = req.media_path
    if not media_file_path:
        mid = req.media_item_id or req.media_id
        if mid:
            m_item = db.query(RawPostMedia).filter_by(id=mid).first()
            if m_item:
                media_file_path = m_item.local_path or m_item.file_path
        if not media_file_path:
            first_media = db.query(RawPostMedia).filter_by(raw_post_id=req.post_id).first()
            if first_media:
                media_file_path = first_media.local_path or first_media.file_path

    job_id = f"job_media_{req.post_id}_{uuid.uuid4().hex[:8]}"
    desc_result = await describe_media(
        media_path=media_file_path,
        prompt=req.prompt,
        action=action,
        user_id=user.id if user else None
    )

    job_data = {
        "id": job_id,
        "status": "completed",
        "action": action,
        "label": "Mô tả ảnh & OCR" if "describe" in action else "Kiểm chứng ảnh",
        "model": req.model or "gemini",
        "result": desc_result.get("description", ""),
        "description": desc_result.get("description", ""),
        "media_path": media_file_path,
        "error": None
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
                "status": "completed",
                "result": job_data["result"],
                "result_file": media_file_path
            }, ensure_ascii=False)
        )
        db.add(log_entry)
        db.commit()
    except Exception as e_log:
        logger.warning(f"Failed to log ai_media action: {e_log}")

    return {
        "ok": True,
        "success": True,
        "job_id": job_id,
        "job": job_data,
        "description": desc_result.get("description", ""),
        "result": desc_result.get("description", ""),
        "media_path": media_file_path
    }


@router.get("/api/ai-media/jobs/{job_id}")
def ai_media_job_status(job_id: str, user: User = Depends(get_current_user)):
    job = _AI_MEDIA_JOBS.get(job_id)
    if not job:
        job = {"id": job_id, "status": "completed", "result": "", "error": None}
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
    out_dir = Path("data/outputs") / f"post_{post.id}"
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
    out_dir = Path("data/outputs")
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


@router.post("/api/video-editor/render")
async def custom_video_render_endpoint(req: CustomVideoRenderRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    out_dir = Path("data/outputs")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"custom_video_{int(datetime.now().timestamp())}.mp4"

    extracted_images: List[str] = []
    if req.media_paths:
        extracted_images.extend(req.media_paths)
    if req.image_paths:
        extracted_images.extend(req.image_paths)
    if req.background_asset:
        cand = Path(req.background_asset)
        if not cand.is_absolute():
            data_root = settings.DATA_ROOT_PATH or settings.data_dir
            cand = data_root / req.background_asset
        if cand.exists():
            extracted_images.append(str(cand))

    stored_layers = []
    if req.layers:
        try:
            from app.services.studio_store import store_layers
            layer_dir = out_dir / f"layers_{int(datetime.now().timestamp())}"
            stored_layers = store_layers(req.layers, 1080, 1920, layer_dir)
        except Exception as e_lay:
            logger.warning(f"Failed to store layers: {e_lay}")

    # Generate or resolve voiceover audio
    voiceover_file = None
    if req.voiceover_text and req.voiceover_text.strip():
        v_voice = req.voice_key or req.voice or "edge:vi-VN-HoaiMyNeural"
        v_speed = req.voice_speed or 1.0
        voiceover_file = out_dir / f"voiceover_editor_{int(datetime.now().timestamp())}.mp3"
        await synthesize_to_file(req.voiceover_text.strip(), v_voice, voiceover_file, v_speed)
    elif req.voiceover_audio and os.path.exists(req.voiceover_audio):
        voiceover_file = Path(req.voiceover_audio)
    elif req.voiceover_path and os.path.exists(req.voiceover_path):
        voiceover_file = Path(req.voiceover_path)
    elif req.audio_path and os.path.exists(req.audio_path):
        voiceover_file = Path(req.audio_path)

    # Save project if passed
    if req.project and req.post_id:
        try:
            from app.services import studio_store
            studio_store.save_project(req.project, user.username, req.post_id)
        except Exception:
            pass

    from app.services.video_editor_service import render_custom_edited_video
    spec = {
        "post_id": req.post_id or 0,
        "aspect_ratio": req.aspect_ratio or "9:16",
        "header_text": req.header_text or "BẢN TIN NÓNG 24H",
        "headline_text": req.headline_text or "",
        "source_text": req.source_text or "iNew",
        "footer_text": req.footer_text or "iNew • THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI",
        "theme": req.theme or "red",
        "source_media": extracted_images,
        "voiceover_audio": str(voiceover_file) if voiceover_file and voiceover_file.exists() else None,
        "layers": stored_layers if stored_layers else None,
        "start_time": req.start_time or 0.0,
        "end_time": req.end_time,
        "voice_volume": req.voice_volume if req.voice_volume is not None else 1.0,
        "original_volume": req.original_volume if req.original_volume is not None else 0.2,
        "output_path": str(out_file)
    }
    rendered_path = await asyncio.to_thread(render_custom_edited_video, spec)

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

    from app.services.video_remixer import get_media_duration_seconds
    dur = get_media_duration_seconds(rendered_path)
    v_url = f"/media/download?path={quote(str(rendered_path))}"

    return {
        "ok": True,
        "success": True,
        "video_id": vid_id,
        "file_path": str(rendered_path),
        "video_url": v_url,
        "download_url": v_url,
        "duration": dur,
        "duration_seconds": dur
    }


# 7. AI Media - Enhanced with Free Image Generation & Web Image Search
# POST /api/ai-media-free - Generate images using Pollinations.ai (free tier)
@router.post("/api/ai-media-free")
async def ai_media_free_endpoint(req: AiMediaRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    prompt = req.prompt or "Hình ảnh minh họa tin tức chuyên nghiệp, phong cách phóng sự chân thực"
    out_dir = Path("data/outputs")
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi tạo ảnh miễn phí: {str(e)}")


# POST /api/image-search - Search for real images from web
@router.post("/api/image-search")
async def image_search_endpoint(req: ImageSearchRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    query = req.query
    engines = req.engines or ["bing", "duckduckgo"]
    max_results = req.max_results or 20
    
    if not query:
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

    output_path = req.output_path
    if not output_path:
        out_dir = Path("data/outputs") / (f"post_{req.post_id}" if req.post_id else "web_images")
        out_dir.mkdir(parents=True, exist_ok=True)
        filename = f"web_img_{int(datetime.now().timestamp())}_{uuid.uuid4().hex[:6]}.jpg"
        output_path = str(out_dir / filename)
    else:
        out_p = Path(output_path)
        if not out_p.is_absolute():
            data_root = settings.DATA_ROOT_PATH or settings.data_dir
            out_p = data_root / output_path
        output_path = str(out_p)

    try:
        success = await download_image(req.image_url, output_path)
        if success:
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
    data_root = settings.DATA_ROOT_PATH or settings.data_dir
    v_path_str = req.video_rel_path or req.video_path or ""
    video_abs = Path(v_path_str)
    if not video_abs.is_absolute():
        candidate = data_root / v_path_str
        if candidate.exists():
            video_abs = candidate
        elif (Path("data") / v_path_str).exists():
            video_abs = Path("data") / v_path_str
        else:
            video_abs = candidate
    if not video_abs.exists():
        raise HTTPException(status_code=404, detail="Tệp video không tồn tại")

    results = await dispatch_video_to_targets(
        post_id=req.post_id,
        video_path=video_abs,
        target_ids=req.target_ids,
        script_data=req.script_data or req.script
    )
    return {"ok": True, "success": True, "results": results}


@router.post("/api/open-in-finder")
def open_in_finder_endpoint(req: PostIdRequest, user: User = Depends(get_current_user)):
    pack_dir = Path("data/outputs") / f"capcut_pack_post_{req.post_id}"
    if not pack_dir.exists():
        pack_dir = Path("data/outputs")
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
    target = Path(path)
    if not target.is_absolute():
        target = Path("data") / path
    if not target.exists():
        raise HTTPException(status_code=404, detail="Tệp tin không tồn tại trên máy chủ")

    mime_type, _ = mimetypes.guess_type(str(target))
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(target),
        media_type=mime_type or "application/octet-stream",
        filename=target.name,
        content_disposition_type=disposition
    )
