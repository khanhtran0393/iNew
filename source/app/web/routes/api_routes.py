import os
import sys
import copy
import json
import uuid
import asyncio
import logging
import mimetypes
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, unquote
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Union

from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query, Body, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import update

from app.config import settings, resolve_media_path, has_path_traversal
from app.database import get_db
from app.models import User, RawPost, RawPostMedia, GeneratedVideo, PublishTarget, PublishLog, WorkflowAuditLog, ActionLog, AiUsageLog
from app.services.publish_platforms import PUBLISH_PLATFORMS, get_publish_target_metadata
from app.web.auth import get_current_user, require_editor
from app.services.ai_copilot import run_ai_action, generate_integrated_script, analyze_script_scenes
from app.services.video_languages import default_voice_for
from app.services.video_producer import produce_full_video_pipeline
from app.services.video_remixer import execute_smart_video_remix
from app.services.video_library_activity import guard_manual_video_render
from app.services.multi_platform_publisher import dispatch_video_to_targets, PUBLISHABLE_STATUSES
from app.services.article_fetcher import fetch_article_for_post
from app.services.voice_studio import synthesize_to_file
from app.services.ai_image import generate_image
from app.services.web_image_search import search_images_multi_engine, download_image

logger = logging.getLogger("ak_news.api")
router = APIRouter(prefix="", tags=["api"])


def _require_ai_result(result):
    if not isinstance(result, str) or not result.strip() or result.strip().startswith((
            'Chưa cấu hình API', 'Lỗi kết nối', 'Không thể kết nối')):
        raise HTTPException(502, 'AI chưa trả nội dung hợp lệ. Kiểm tra kết nối AI và thử lại; nội dung bài được giữ nguyên.')
    return result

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
    require_library_save: bool = False
    defer_library_save: bool = False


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
    video_id: Optional[int] = None
    video_rel_path: Optional[str] = None
    video_path: Optional[str] = None
    target_ids: List[int]
    script_data: Optional[Dict[str, Any]] = None
    script: Optional[Dict[str, Any]] = None
    editorial_revision: Optional[str] = None
    review_token: Optional[str] = None


class ExtractVoiceoverRequest(BaseModel):
    post_id: Optional[int] = None
    script_text: Optional[str] = None
    save_to_post: Optional[bool] = False
    editorial_revision: Optional[str] = None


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
    res = _require_ai_result(await run_ai_action(act, txt, user_id=user.id))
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

    _require_ai_result(res)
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
    if not script.strip():
        raise HTTPException(status_code=422, detail="Kịch bản chưa có nội dung để phân cảnh")
    try:
        import hashlib
        scene_key = hashlib.sha256((script + (req.aspect_ratio or "9:16")).encode("utf-8")).hexdigest()
        response_path = settings.outputs_dir / "scene_breakdowns" / str(post.id) / scene_key / "scenes.json"
        response_path.parent.mkdir(parents=True, exist_ok=True)
        scenes = await analyze_script_scenes(script, aspect_ratio=req.aspect_ratio or "9:16", user_id=user.id,
                                              response_path=str(response_path))
        if not scenes or any(not isinstance(scene, dict) or not str(scene.get("spoken_text") or "").strip()
                             or not str(scene.get("ai_prompt") or "").strip() for scene in scenes):
            raise ValueError("AI chưa trả đủ lời đọc và mô tả ảnh cho các cảnh")
    except Exception:
        logger.exception("Scene breakdown failed for post %s", post.id)
        return JSONResponse(status_code=502, content={"ok": False, "success": False,
            "stage": "scenes", "error_code": "scene_generation_failed",
            "error": "AI chưa tạo được phân cảnh hợp lệ. Kịch bản đã được giữ lại; kiểm tra kết nối AI và thử lại bước phân cảnh."})
    return {"ok": True, "success": True, "scenes": scenes}


async def _checked_scene_breakdown(script, aspect_ratio, user_id, post_id):
    import hashlib
    key = hashlib.sha256((script + aspect_ratio).encode('utf-8')).hexdigest()
    path = settings.outputs_dir/'scene_breakdowns'/str(post_id)/key/'scenes.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        scenes = await analyze_script_scenes(script, aspect_ratio=aspect_ratio, user_id=user_id, response_path=str(path))
        if not scenes or any(not str(s.get('spoken_text') or '').strip() or not str(s.get('ai_prompt') or '').strip() for s in scenes):
            raise ValueError('AI chưa trả đủ phân cảnh')
        return scenes
    except Exception as exc:
        logger.exception('Invalid AI scenes for post %s', post_id)
        raise HTTPException(502, 'AI chưa tạo được phân cảnh hợp lệ. Kịch bản được giữ lại để thử lại bước phân cảnh.') from exc


async def _configured_scene_image(prompt, post_id, scene_id, aspect):
    import hashlib
    from app.services.flow_service import get_flow_config
    from app.services.ai_image import ImageJobTerminalError, ImageJobPendingError, validate_image_bytes
    config = get_flow_config()
    engine = str(config.get('engine') or 'flow')
    model = config.get('model') or None
    key = hashlib.sha256(json.dumps([prompt, aspect, engine, model], ensure_ascii=False).encode()).hexdigest()[:24]
    path = settings.outputs_dir/f'post_{post_id}'/f'scene_{scene_id}_{key}.png'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and validate_image_bytes(path.read_bytes()):
        return path
    try:
        ok = await generate_image(prompt, path, aspect=aspect, engine=engine, model=model, strict=True)
        if not ok or not path.is_file():
            raise RuntimeError('Không có ảnh hợp lệ')
        return path
    except ImageJobTerminalError as exc:
        raise HTTPException(502, 'Nhà cung cấp đã từ chối tác vụ ảnh này. Prompt và kết quả được giữ lại; xem thông báo trong tác vụ trước khi chỉnh sửa hoặc chọn cách tạo khác.') from exc
    except ImageJobPendingError as exc:
        raise HTTPException(502, 'Tác vụ ảnh đã được nhận nhưng chưa tải được kết quả. Thử lại cùng cảnh để tiếp tục tác vụ đã có; iNew giữ mã tác vụ.') from exc
    except Exception as exc:
        logger.warning('Configured image generation failed: %s', exc)
        raise HTTPException(502, 'Chưa tạo được ảnh bằng cấu hình đã chọn. Kiểm tra kết nối tạo ảnh và thử lại cảnh này.') from exc


@router.post("/api/ai/generate-scene-image")
async def generate_scene_image_endpoint(req: GenerateSceneImageRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    if not req.prompt.strip():
        raise HTTPException(422, 'Prompt ảnh không được để trống')
    out_file = await _configured_scene_image(req.prompt, req.post_id, req.scene_id, req.aspect_ratio or '9:16')
    ok = out_file.is_file()
    if ok and out_file.exists():
        media = db.query(RawPostMedia).filter_by(raw_post_id=req.post_id, local_path=str(out_file)).first() or RawPostMedia(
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
    if not req.scenes or len(req.scenes) > 100:
        raise HTTPException(422, 'Cần từ 1 đến 100 cảnh hợp lệ')
    identifiers = []
    for scene in req.scenes:
        identifier = scene.get('scene_id')
        if not isinstance(identifier, int) or isinstance(identifier, bool) or identifier < 1 or not str(scene.get('ai_prompt') or scene.get('scene_description') or '').strip():
            raise HTTPException(422, 'Mỗi cảnh cần mã số dương và prompt không rỗng')
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise HTTPException(422, 'Mã cảnh không được trùng nhau')
    from app.services.ai_image import generate_image
    out_dir = settings.outputs_dir / f"post_{req.post_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    
    generated = []
    for sc in req.scenes:
        sid = sc.get("scene_id", 1)
        prompt = sc.get("ai_prompt") or sc.get("scene_description") or ""
        if not prompt:
            continue
        try:
            out_file = await _configured_scene_image(prompt, req.post_id, sid, req.aspect_ratio or '9:16')
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={'ok': False, 'success': False, 'stage': 'images',
                'failed_scene': sid, 'generated': generated, 'count': len(generated), 'error': exc.detail})
        ok = out_file.is_file()
        if ok and out_file.exists():
            media = db.query(RawPostMedia).filter_by(raw_post_id=req.post_id, local_path=str(out_file)).first() or RawPostMedia(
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
        if user.role_slug not in ("admin", "lead") and post.assigned_to != user.id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa bài viết này")
        from app.services.editorial_workflow import save_editorial_content, EditorialConflict
        try:
            save_editorial_content(db, post, user.id, clean_text.strip(), expected_revision=req.editorial_revision)
        except EditorialConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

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
    downloaded = await download_media_for_post(post.id)
    return {
        "ok": bool(downloaded),
        "success": bool(downloaded),
        "message": "Đã hoàn thành nạp media gốc" if downloaded else "Không tải được media gốc; hãy kiểm tra đường dẫn nguồn hoặc thử lại.",
    }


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

    # The post editor uses durable, action-specific image/video jobs.
    from app.services.ai_media import MEDIA_AI_ACTIONS, MediaAIError, start_media_job
    selected_media_id = req.media_item_id or req.media_id
    if action in MEDIA_AI_ACTIONS and (selected_media_id or not req.media_path):
        if not selected_media_id:
            spec = MEDIA_AI_ACTIONS[action]
            media_type = spec["media_type"].value
            allowed_types = ("photo", "image") if media_type == "photo" else (media_type,)
            selected = db.query(RawPostMedia).filter(
                RawPostMedia.raw_post_id == req.post_id,
                RawPostMedia.media_type.in_(allowed_types),
            ).order_by(RawPostMedia.id).first()
            if not selected:
                raise HTTPException(status_code=404, detail="Không tìm thấy tệp media của bài này")
            selected_media_id = selected.id
        try:
            job_id = start_media_job(action, req.post_id, selected_media_id, user.id)
        except MediaAIError as exc:
            return {"ok": False, "success": False, "error": str(exc)}
        return {"ok": True, "success": True, "status": "running", "job_id": job_id}
    if selected_media_id:
        selected = db.query(RawPostMedia).filter_by(
            id=selected_media_id, raw_post_id=req.post_id,
        ).first()
        if not selected:
            raise HTTPException(status_code=404, detail="Không tìm thấy tệp media của bài này")
    if action not in ("image_describe", "media_describe"):
        return {"ok": False, "success": False, "error": "Hãy chọn tệp media của bài cho chế độ AI này."}

    # Preserve the direct image-path API used outside the post editor.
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
    from app.services.ai_media import job_status
    job = job_status(job_id) if job_id.isdecimal() else _AI_MEDIA_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy công việc AI media")
    return {"ok": True, "success": True, "job": job}


@router.get("/api/posts/{post_id}/ai-media-history")
def ai_media_history_endpoint(post_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.ai_media import MEDIA_AI_ACTIONS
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
    jobs = db.query(AiUsageLog).filter(
        AiUsageLog.raw_post_id == post_id,
        AiUsageLog.action.in_(list(MEDIA_AI_ACTIONS)),
    ).order_by(AiUsageLog.id.desc()).all()
    items.extend({
        "id": job.id,
        "job_id": job.id,
        "label": MEDIA_AI_ACTIONS[job.action]["title"],
        "media_item_id": job.media_item_id,
        "created_at": job.created_at.isoformat() if job.created_at else "",
        "status": job.status,
        "result": job.output_text or "",
        "error": job.error_message,
        "result_file": job.result_file,
    } for job in jobs)
    items.sort(key=lambda item: item["created_at"], reverse=True)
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
@guard_manual_video_render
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

    _require_ai_result(raw_script)
    # Narration belongs to the generation draft; editorial text changes only
    # through an explicit reviewed save.
    from app.services.voice_studio import clean_voiceover_script
    clean_voiceover = clean_voiceover_script(raw_script)
    if not clean_voiceover.strip():
        clean_voiceover = raw_script.strip()

    # 3. Step 3: Visual Scene Breakdown from HÌNH ẢNH GỢI Ý
    scenes = await _checked_scene_breakdown(raw_script, ratio, user.id, post.id)
    if not scenes:
        raise HTTPException(status_code=502, detail="AI chưa trả phân cảnh hợp lệ; kịch bản đã được giữ lại để thử lại.")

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
    res = _require_ai_result(await run_ai_action("video_script", content, user_id=user.id))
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
    out_file = out_dir / f"voiceover_editor_{uuid.uuid4().hex}.mp3"
    spoken_text = req.voiceover_text or req.text or ""
    if not spoken_text.strip():
        raise HTTPException(status_code=400, detail="Vui lòng cung cấp nội dung giọng đọc")
    chosen_voice = req.voice_key or req.voice or "edge:vi-VN-HoaiMyNeural"
    chosen_speed = req.voice_speed or req.speed or 1.0
    ok = await synthesize_to_file(spoken_text.strip(), chosen_voice, out_file, chosen_speed)
    if not ok or not out_file.exists():
        raise HTTPException(status_code=500, detail="Không thể tạo voiceover")
    from app.services.video_remixer import get_media_duration_seconds
    dur = await asyncio.to_thread(get_media_duration_seconds, out_file)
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
    voice_duration = await asyncio.to_thread(get_media_duration_seconds, str(voice_path))
    if voice_duration <= 0:
        raise HTTPException(status_code=502, detail="Không đọc được thời lượng của tệp TTS")

    scenes = await _checked_scene_breakdown(raw_script, aspect, user.id, post.id)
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
@guard_manual_video_render
async def custom_video_render_endpoint(req: CustomVideoRenderRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    out_dir = settings.outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"custom_video_{uuid.uuid4().hex}.mp4"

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
    layer_dir = None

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
        voiceover_file = out_dir / f"voiceover_editor_{uuid.uuid4().hex}.mp3"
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
        except Exception as exc:
            if req.require_library_save:
                raise HTTPException(status_code=500, detail="Không lưu được thiết kế Studio; video chưa được xuất") from exc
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
        "layers": stored_layers if req.layers is not None else None,
        "studio_canvas": bool(req.project is not None and req.layers is not None),
        "background_color": (req.project or {}).get("bg", {}).get("color") or "#0F172A",
        "background_source": req.background or (req.project or {}).get("bg", {}).get("source", "color"),
        "framing": req.framing,
        "start_time": req.start_time or 0.0,
        "end_time": req.end_time,
        "voice_volume": req.voice_volume if req.voice_volume is not None else 1.0,
        "original_volume": req.original_volume if req.original_volume is not None else 0.2,
        "output_path": str(out_file)
    }
    if not spec["studio_canvas"]:
        spec["subtitles_srt"] = subtitles_text
    if spec["studio_canvas"] and spec["background_source"] == "post":
        post = db.query(RawPost).filter_by(id=req.post_id).first()
        if post:
            media = [m for m in post.media_items if m.media_type in ("photo", "video")]
            resolved = []
            for item in media:
                if item.local_path and not str(item.local_path).startswith("http"):
                    try:
                        resolved.append(str(_resolve_input_media(str(item.local_path), "nền bài viết")))
                    except HTTPException:
                        continue
            spec["post_background_media"] = resolved
            from app.services.video_remixer import get_media_duration_seconds
            video_background = next((p for p in resolved if Path(p).suffix.lower() in (".mp4", ".mov", ".avi", ".mkv", ".webm")), None)
            if video_background:
                spec["post_background_media"] = [video_background]
            elif resolved and voiceover_file:
                photos = [p for p in resolved if Path(p).suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
                duration = await asyncio.to_thread(get_media_duration_seconds, str(voiceover_file))
                per_image = max(2.5, duration / max(1, len(photos)))
                scene_timeline = []
                cursor = 0.0
                for photo in photos:
                    if cursor >= duration:
                        break
                    end = min(duration, cursor + per_image)
                    scene_timeline.append({"path": photo, "start": cursor, "end": end})
                    cursor = end
                spec["scene_timeline"] = scene_timeline
    try:
        if req.layers:
            from app.services.studio_store import store_layers
            from app.services.video_editor_service import FRAME_SIZES
            frame_w, frame_h = FRAME_SIZES.get(req.aspect_ratio or "9:16", (1080, 1920))
            layer_dir = out_dir / f"layers_{uuid.uuid4().hex}"
            stored_layers = store_layers(req.layers, frame_w, frame_h, layer_dir)
            spec["layers"] = stored_layers
        from app.services.tasks import run_blocking
        rendered_path = await run_blocking(render_custom_edited_video, spec)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        if layer_dir is not None:
            shutil.rmtree(layer_dir, ignore_errors=True)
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
        probe = await asyncio.to_thread(subprocess.run,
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
        from app.services.video_editor_service import trim_subtitles_srt
        render_start = float(req.start_time or 0.0)
        subtitles_path.write_text(trim_subtitles_srt(subtitles_text, render_start,
                                                     render_start + verified_duration), encoding="utf-8")

    vid_id = None
    if req.post_id and not req.defer_library_save:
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
        except Exception as exc:
            db.rollback()
            if getattr(req, "require_library_save", False):
                raise HTTPException(status_code=500, detail="Video đã xuất nhưng chưa lưu được vào Kho video; hãy thử lại") from exc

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
    from app.services.web_image_search import SEARCH_ENGINES
    query = req.query
    engines = list(dict.fromkeys(engine.strip().lower() for engine in (req.engines or ["bing", "duckduckgo"])))
    max_results = req.max_results if req.max_results is not None else 20
    if not query or not query.strip():
        raise HTTPException(status_code=400, detail="Cần có truy vấn tìm kiếm")
    if any(engine not in SEARCH_ENGINES for engine in engines):
        raise HTTPException(status_code=422, detail="Nguồn tìm ảnh không được hỗ trợ; chọn bing, duckduckgo hoặc google.")
    if not 1 <= max_results <= 100:
        raise HTTPException(status_code=422, detail="Số ảnh cần tìm phải từ 1 đến 100.")
    engine_errors = []
    results = await search_images_multi_engine(query, engines, max_results, engine_errors=engine_errors)
    unavailable = {error["engine"] for error in engine_errors}
    all_unavailable = not results and all(engine in unavailable for engine in engines)
    response = {
        "success": not all_unavailable,
        "results": results,
        "query": query,
        "engines": engines,
        "count": len(results),
        "engine_errors": engine_errors,
    }
    if all_unavailable:
        response["error"] = "Các nguồn đã chọn chưa cung cấp kết quả tìm ảnh."
        response["message"] = " ".join(error["message"] for error in engine_errors)
        return JSONResponse(status_code=503, content=response)
    return response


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
    return {"ok": True, "targets": [get_publish_target_metadata(t) for t in targets]}


def _require_publishable_post(post):
    if post.deleted_at is not None or post.status in ("duplicate", "rejected") or post.workflow_status not in ("approved", "completed"):
        raise HTTPException(status_code=403, detail="Chỉ xuất bản video của bài đã duyệt hoặc hoàn thành, chưa bị xóa hay từ chối.")


def _selected_publish_video(db, post_id, video_id=None, supplied_path=None):
    query = db.query(GeneratedVideo).filter_by(raw_post_id=post_id, status="ready")
    if video_id is not None:
        video = query.filter_by(id=video_id).first()
    elif supplied_path:
        supplied = resolve_media_path(supplied_path, media_only=True)
        video = None
        if supplied:
            for candidate in query.order_by(GeneratedVideo.id.desc()).all():
                resolved = resolve_media_path(candidate.file_path, media_only=True)
                if resolved and resolved.resolve() == supplied.resolve():
                    video = candidate
                    break
    else:
        video = query.order_by(GeneratedVideo.id.desc()).first()
    if video is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy video đã hoàn tất thuộc bài viết này.")
    if has_path_traversal(video.file_path):
        raise HTTPException(status_code=403, detail="Đường dẫn video không hợp lệ.")
    path = resolve_media_path(video.file_path, media_only=True)
    if not path or not path.is_file() or path.stat().st_size == 0:
        raise HTTPException(status_code=404, detail="Tệp video không tồn tại.")
    if supplied_path:
        supplied = resolve_media_path(supplied_path, media_only=True)
        if not supplied or supplied.resolve() != path.resolve():
            raise HTTPException(status_code=422, detail="Tệp video không khớp video đã chọn.")
    return video, path


def _publication_selection(req, user, db):
    post = db.query(RawPost).filter_by(id=req.post_id).first()
    if not post:
        raise HTTPException(404, "Không tìm thấy bài viết")
    _require_publishable_post(post)
    if not req.target_ids:
        raise HTTPException(400, "Cần chủ động chọn ít nhất một kênh trước khi xem lại.")
    if len(req.target_ids) != len(set(req.target_ids)) or any(value <= 0 for value in req.target_ids):
        raise HTTPException(422, "Danh sách kênh không hợp lệ hoặc trùng lặp.")
    if req.video_id is None:
        raise HTTPException(422, "Cần chọn đúng video trong Kho video trước khi xem lại.")
    video, path = _selected_publish_video(db, post.id, req.video_id, req.video_rel_path or req.video_path)
    targets = db.query(PublishTarget).filter(PublishTarget.id.in_(req.target_ids), PublishTarget.is_active.is_(True)).all()
    if len(targets) != len(req.target_ids):
        raise HTTPException(404, "Một kênh đã tắt hoặc không còn tồn tại; hãy chọn lại đích đăng.")
    if any(target.platform not in PUBLISH_PLATFORMS for target in targets):
        raise HTTPException(422, "Có kênh thuộc nền tảng chưa được hỗ trợ.")
    by_id = {target.id: target for target in targets}
    return post, video, path, [by_id[value] for value in req.target_ids]


@router.post("/api/publish-video/preflight")
def publication_preflight(req: PublishVideoRequest, request: Request, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    """Read-only local review. No upload, paid provider probe or publish log."""
    from app.web.routes.settings_routes import _require_publish_origin
    from app.services.publication_review import build_review, issue_review
    _require_publish_origin(request)
    post, video, path, targets = _publication_selection(req, user, db)
    review, fingerprint = build_review(db, req, user, post, video, path, targets)
    return {"ok": True, "success": True, "review": review,
            "review_token": issue_review(user.id, fingerprint), "expires_in_seconds": 900,
            "notice": "Đã kiểm cấu hình cục bộ. Kết nối và tài khoản nhà cung cấp chưa được xác minh bằng bước này."}


class PublishTargetGroupRequest(BaseModel):
    name: str
    target_ids: List[int]


@router.get("/api/publish-target-groups")
def publish_target_groups(user: User = Depends(require_editor), db: Session = Depends(get_db)):
    from app.models import AppSetting
    row = db.query(AppSetting).filter_by(key=f"publish_target_groups:{user.id}").first()
    try: groups = json.loads(row.value) if row else {}
    except (TypeError, ValueError): groups = {}
    return {"ok": True, "groups": groups if isinstance(groups, dict) else {}}


@router.post("/api/publish-target-groups")
def save_publish_target_group(req: PublishTargetGroupRequest, request: Request,
                              user: User = Depends(require_editor), db: Session = Depends(get_db)):
    from app.models import AppSetting
    from app.web.routes.settings_routes import _require_publish_origin
    _require_publish_origin(request)
    name = req.name.strip()
    if not name or len(name) > 80 or not req.target_ids or len(req.target_ids) != len(set(req.target_ids)):
        raise HTTPException(422, "Cần tên nhóm (tối đa 80 ký tự) và các kênh được chọn rõ ràng.")
    targets = db.query(PublishTarget.id).filter(PublishTarget.id.in_(req.target_ids), PublishTarget.is_active.is_(True)).all()
    if len(targets) != len(req.target_ids): raise HTTPException(404, "Nhóm có kênh đã tắt hoặc không còn tồn tại.")
    key = f"publish_target_groups:{user.id}"
    row = db.query(AppSetting).filter_by(key=key).first()
    try: groups = json.loads(row.value) if row else {}
    except (TypeError, ValueError): groups = {}
    if not isinstance(groups, dict): groups = {}
    if name not in groups and len(groups) >= 30: raise HTTPException(422, "Đã có 30 nhóm; hãy cập nhật một nhóm đã lưu.")
    groups[name] = req.target_ids
    encoded = json.dumps(groups, ensure_ascii=False)
    if row: row.value = encoded
    else: db.add(AppSetting(key=key, value=encoded))
    db.commit()
    return {"ok": True, "success": True, "groups": groups}


@router.get("/api/posts/{post_id}/publish-package/{target_id}")
def download_publish_package(post_id: int, target_id: int, video_id: Optional[int] = None,
                             user: User = Depends(require_editor), db: Session = Depends(get_db)):
    import tempfile
    import zipfile
    post = db.query(RawPost).filter_by(id=post_id).first()
    target = db.query(PublishTarget).filter_by(id=target_id, is_active=True).first()
    if post is None or target is None or target.platform not in PUBLISH_PLATFORMS:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết hoặc kênh xuất bản.")
    _require_publishable_post(post)
    video, video_path = _selected_publish_video(db, post_id, video_id)
    from app.services.publication_review import package_content
    title, caption = package_content(post, video)
    spec = PUBLISH_PLATFORMS[target.platform]
    package = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.write(video_path, "video" + video_path.suffix.lower())
            archive.writestr("title.txt", title)
            archive.writestr("caption.txt", caption)
            archive.writestr("metadata.json", json.dumps({"post_id": post.id, "video_id": video.id,
                "platform": target.platform, "channel_name": target.name, "title": title,
                "upload_url": spec["upload_url"], "status": "manual_ready"}, ensure_ascii=False, indent=2))
            archive.writestr("README.txt", f"Đăng thủ công lên {spec['display_name']}\n\n1. Mở {spec['upload_url']} và đăng nhập đúng tài khoản.\n2. Tải video trong gói này lên, sao chép title.txt và caption.txt.\n3. Kiểm tra quyền riêng tư và hoàn tất trên nền tảng.\n\nGói tải này chưa đăng video lên nền tảng và không chứa thông tin cấp quyền.\n")
        package.seek(0)
    except Exception:
        package.close()
        raise
    def chunks():
        try:
            while True:
                chunk = package.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            package.close()
    return StreamingResponse(chunks(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="publish-{post.id}-{target.platform}.zip"',
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/api/publish-targets/{target_id}/creator-info")
async def publish_creator_info(target_id: int, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    from app.services.security_crypto import decrypt_secret
    from app.services.platform_uploads import get_tiktok_creator_info, parse_access_token
    target = db.query(PublishTarget).filter_by(id=target_id, is_active=True).first()
    if target is None:
        raise HTTPException(status_code=404, detail="Kênh không còn tồn tại.")
    if target.platform != "tiktok" or not target.access_token:
        raise HTTPException(status_code=400, detail="Kênh chưa có thông tin cấp quyền TikTok.")
    try:
        from app.services.social_oauth import refresh_if_needed
        await refresh_if_needed(db, target)
        token, _ = parse_access_token(decrypt_secret(target.access_token))
        creator = await get_tiktok_creator_info(token)
    except Exception:
        raise HTTPException(status_code=400, detail="Chưa lấy được thông tin tài khoản TikTok. Kiểm tra token và quyền Content Posting.") from None
    return {"ok": True, "creator": creator}


@router.post("/api/publish-logs/{log_id}/status")
async def check_publish_status(log_id: int, request: Request, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    from app.web.routes.settings_routes import _require_publish_origin
    from app.services.platform_uploads import get_upload_status
    from app.services.security_crypto import decrypt_secret
    _require_publish_origin(request)
    log = db.query(PublishLog).filter_by(id=log_id).first()
    if log is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy lượt xuất bản.")
    target = db.query(PublishTarget).filter_by(id=log.publish_target_id).first()
    if target is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh.")
    if log.status != "processing":
        return {"ok": True, "result": {"status": log.status, "success": log.status == "success", "name": target.name,
            "log_id": log.id, "target_id": target.id,
            "platform": target.platform, "url": log.published_url if log.status == "success" else "",
            "upload_url": PUBLISH_PLATFORMS.get(target.platform, {}).get("upload_url", ""),
            "message": "Đã xác nhận trên nền tảng." if log.status == "success" else "Lượt xuất bản chưa sẵn sàng kiểm tra hoặc đang được kiểm tra."}}
    # A continuation may create a Zalo article after video conversion. Review
    # permission can be revoked while the provider is processing the video.
    post = db.query(RawPost).filter_by(id=log.raw_post_id).first()
    if post is None or not target.is_active:
        raise HTTPException(status_code=403, detail="Bài hoặc kênh không còn được phép tiếp tục xuất bản.")
    _require_publishable_post(post)
    if not target.access_token:
        raise HTTPException(status_code=400, detail="Kênh chưa có thông tin cấp quyền.")
    try:
        from app.services.social_oauth import refresh_if_needed
        await refresh_if_needed(db, target)
    except Exception:
        raise HTTPException(400, "Không thể gia hạn quyền. Hãy kết nối lại kênh.") from None
    try:
        state = json.loads(log.error_message or "{}")
        if not isinstance(state, dict):
            state = {}
    except (TypeError, ValueError):
        state = {}
    claimed = db.execute(update(PublishLog).where(PublishLog.id == log_id, PublishLog.status == "processing").values(status="checking").execution_options(synchronize_session=False))
    db.commit()
    if claimed.rowcount != 1:
        raise HTTPException(status_code=409, detail="Lượt xuất bản đang được kiểm tra ở cửa sổ khác.")
    try:
        result = await get_upload_status(target.platform, decrypt_secret(target.access_token), log.platform_post_id,
                                         options={"resume_state": state.get("resume_state")})
        resume = result.pop("resume_state", None)
        if not resume and result.get("status") in ("processing", "checking"):
            resume = state.get("resume_state")
        log.status = result.get("status", "processing")
        log.platform_post_id = result.get("platform_post_id") or log.platform_post_id
        log.published_url = result.get("published_url") or None
        log.error_message = json.dumps({"message": result.get("message", ""), "resume_state": resume}) if resume else result.get("message")
        if log.status == "success" or (log.status == "failed" and not result.get("indeterminate")):
            from app.models import AppSetting
            db.query(AppSetting).filter_by(key=f"publish_upload_lock:{log.raw_post_id}:{target.id}").delete(synchronize_session=False)
            db.query(AppSetting).filter_by(key=f"auto_publish_dispatch:{log.raw_post_id}:{target.id}").delete(synchronize_session=False)
        db.commit()
    except Exception:
        # A status lookup can complete an asynchronous provider operation. Keep
        # the checking marker on unknown outcomes; never silently send again.
        db.rollback()
        raise HTTPException(status_code=502, detail="Chưa xác nhận được trạng thái. Hãy kiểm tra trực tiếp trên nền tảng trước khi gửi lại.") from None
    return {"ok": True, "result": {"status": log.status, "success": log.status == "success", "name": target.name,
        "target_id": target.id,
        "platform": target.platform, "url": log.published_url if log.status == "success" else "",
        "message": result.get("message", ""), "log_id": log.id,
        "upload_url": PUBLISH_PLATFORMS.get(target.platform, {}).get("upload_url", "")}}


@router.post("/api/publish-video")
async def publish_video_endpoint(req: PublishVideoRequest, request: Request, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    from app.web.routes.settings_routes import _require_publish_origin
    from app.services.publication_review import build_review, require_review, freeze_dispatch_intent
    _require_publish_origin(request)
    post, selected_video, video_abs, selected_targets = _publication_selection(req, user, db)
    # Recompute the review immediately before dispatch. Changes to the file,
    # caption, article approval or target config require another human review.
    review, fingerprint = await asyncio.to_thread(build_review, db, req, user, post, selected_video, video_abs, selected_targets)
    require_review(req.review_token, user.id, fingerprint)
    reviewed_intent = freeze_dispatch_intent(req, user, post, selected_video, video_abs, selected_targets, review)
    # The dispatcher independently reloads every target immediately before I/O.
    db.commit()
    results = await dispatch_video_to_targets(
        post_id=req.post_id,
        video_path=video_abs,
        target_ids=req.target_ids,
        script_data=req.script_data or req.script,
        reviewed_intent=reviewed_intent,
    )
    names = {t.id: t.name for t in selected_targets}
    for result in results:
        status = result.get("status") or ("success" if result.get("ok") else "failed")
        result["status"] = status
        result["success"] = status == "success" and bool(result.get("ok"))
        result["published"] = result["success"]
        result["name"] = names.get(result.get("target_id"), "Kênh")
        result["url"] = result.get("published_url", "") if result["success"] else ""
        result.setdefault("upload_url", PUBLISH_PLATFORMS.get(result.get("platform"), {}).get("upload_url", ""))
        if status == "manual_ready":
            result["package_url"] = f"/api/posts/{post.id}/publish-package/{result['target_id']}?video_id={selected_video.id}"
            result["upload_url"] = PUBLISH_PLATFORMS.get(result.get("platform"), {}).get("upload_url", "")
    confirmed = sum(1 for result in results if result["published"])
    return {"ok": True, "success": True, "published": bool(results) and confirmed == len(results),
            "confirmed_count": confirmed, "results": results,
            "notice": "Chỉ mục được nền tảng xác nhận mới tính là đã đăng. Đang xử lý và gói thủ công chưa phải bài đã đăng."}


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
