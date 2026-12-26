import os
import re
import json
import logging
import base64
import binascii
import uuid
from io import BytesIO
from typing import Optional, List, Dict, Any
from pathlib import Path
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Depends, HTTPException, Body
from fastapi.responses import JSONResponse, FileResponse
from sqlalchemy.orm import Session
from PIL import Image, UnidentifiedImageError

from app.database import get_db
from app.config import settings
from app.models import User, RawPost
from app.web.templating import templates
from app.web.auth import get_current_user, require_editor
from app.services.flow_service import get_flow_config
from app.services import ai_image
from app.services.ai_image import ASPECTS
from app.services.video_producer import assemble_flow_video

logger = logging.getLogger("ak_news.image_studio")

router = APIRouter(prefix="", tags=["image_studio"])

OUTPUTS_STUDIO_DIR = settings.outputs_dir / "image_studio"
OUTPUTS_STUDIO_DIR.mkdir(parents=True, exist_ok=True)
MAX_STUDIO_IMAGE_BYTES = 20 * 1024 * 1024


def _image_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if str(value).strip().lower() in ("true", "1", "on"):
        return True
    if str(value).strip().lower() in ("false", "0", "off"):
        return False
    raise HTTPException(400, "Giá trị bật/tắt không hợp lệ.")


def _studio_png(data: bytes) -> bytes:
    if not isinstance(data, bytes) or not data or len(data) > MAX_STUDIO_IMAGE_BYTES:
        raise HTTPException(400, "Ảnh trống hoặc vượt giới hạn 20 MB.")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP") or image.width * image.height > 40_000_000:
                raise HTTPException(400, "Chỉ nhận ảnh PNG, JPEG hoặc WebP có kích thước hợp lệ.")
            image.verify()
        with Image.open(BytesIO(data)) as image:
            output = BytesIO()
            image.convert("RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB").save(output, format="PNG")
        result = output.getvalue()
        if len(result) > MAX_STUDIO_IMAGE_BYTES:
            raise HTTPException(400, "Ảnh sau khi giải mã vượt giới hạn 20 MB.")
        return result
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(400, "Ảnh không hợp lệ hoặc bị hỏng.") from exc


def _studio_filename(name: Any = "") -> str:
    if not isinstance(name, str):
        raise HTTPException(400, "Tên ảnh không hợp lệ.")
    stem = re.sub(r"\.(?:png|jpe?g|webp)$", "", name, flags=re.IGNORECASE)
    clean = re.sub(r"[^\w\-]", "_", stem).strip("_")[:100] or "studio_img"
    return f"{clean}_{uuid.uuid4().hex[:12]}.png"


def _save_studio_png(data: bytes, filename: str) -> Dict[str, Any]:
    target = OUTPUTS_STUDIO_DIR / filename
    temporary = OUTPUTS_STUDIO_DIR / f".{uuid.uuid4().hex}.tmp"
    try:
        OUTPUTS_STUDIO_DIR.mkdir(parents=True, exist_ok=True)
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    except OSError as exc:
        raise HTTPException(503, "Không lưu được ảnh vào Kho Ảnh máy chủ.") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "ok": True, "success": True, "auto_saved": True,
        "filename": filename, "url": f"/outputs/image_studio/{filename}",
        "download_url": f"/api/media/download?path=outputs/image_studio/{filename}",
        "size_kb": round(len(data) / 1024, 1),
        "created_at": datetime.now().strftime("%H:%M %d/%m/%Y"),
    }


def _safe_image_error(error: Exception) -> str:
    message = str(error)
    try:
        from app.services.ai_key_router import resolve_candidates
        secrets = [c.get("api_key") for c in resolve_candidates("image_gen")]
        secrets.extend(v for k, v in get_flow_config().items() if "key" in k or "token" in k)
        for secret in secrets:
            if isinstance(secret, str) and len(secret) >= 6:
                message = message.replace(secret, "[ẩn]")
    except Exception:
        pass
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_.-]+", r"\1[ẩn]", message)[:1800]


@router.get("/image-studio")
@router.get("/tools/image-studio")
@router.get("/images")
def image_studio_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Trang công cụ Tạo Ảnh độc lập (mở rộng từ D:\\AI Video Studio)."""
    flow_cfg = get_flow_config()
    if not user.is_admin:
        flow_cfg = {k: v for k, v in flow_cfg.items() if k in (
            "engine", "model", "aspect", "quality", "concurrency", "delay", "wmRemove", "captchaMode",
        )}
    
    # Lấy 15 bài viết gần nhất để người dùng có thể kéo nhanh prompt kịch bản
    recent_posts = (
        db.query(RawPost)
        .order_by(RawPost.id.desc())
        .limit(15)
        .all()
    )

    # Đọc danh sách ảnh đã tạo trong data/outputs/image_studio
    existing_images = []
    if OUTPUTS_STUDIO_DIR.exists():
        for f in sorted(OUTPUTS_STUDIO_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
            try:
                existing_images.append({
                    "filename": f.name,
                    "url": f"/outputs/image_studio/{f.name}",
                    "download_url": f"/api/media/download?path=outputs/image_studio/{f.name}",
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "created_at": datetime.fromtimestamp(f.stat().st_mtime).strftime("%H:%M %d/%m/%Y")
                })
            except Exception:
                pass

    return templates.TemplateResponse("image_studio.html", {
        "request": request,
        "current_user": user,
        "flow_config": flow_cfg,
        "recent_posts": recent_posts,
        "existing_images": existing_images,
        "aspect_ratios": ["9:16", "16:9", "1:1", "4:5", "3:4", "4:3"]
    })


@router.post("/api/image-studio/generate")
async def image_studio_generate_single(
    payload: Dict[str, Any] = Body(...),
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    """API sinh ảnh đơn hoặc từng bước cho Tạo Ảnh độc lập."""
    prompt = payload.get("prompt") or ""
    if not isinstance(prompt, str):
        raise HTTPException(400, "Prompt tạo ảnh không hợp lệ.")
    prompt = prompt.strip()
    if not prompt:
        return JSONResponse({"ok": False, "error": "Vui lòng nhập prompt tạo ảnh."}, status_code=400)
    
    aspect = payload.get("aspect_ratio") or "9:16"
    custom_name = payload.get("file_name") or ""
    engine = payload.get("engine") or "flow"
    model = payload.get("model") or ""
    if not isinstance(engine, str) or engine not in ai_image.IMAGE_PROVIDERS:
        raise HTTPException(400, "Nguồn tạo ảnh không hợp lệ.")
    if not isinstance(model, str) or aspect not in ASPECTS:
        raise HTTPException(400, "Model hoặc tỷ lệ ảnh không hợp lệ.")
    auto_save = _image_bool(payload.get("auto_save"))

    remove_wm = _image_bool(payload.get("remove_watermark"))
    if remove_wm and "no watermark" not in prompt.lower():
        prompt = f"{prompt}, ultra-realistic, natural lighting, no watermark, no text, no logo"

    filename = _studio_filename(custom_name)

    try:
        data = _studio_png(await ai_image.generate(prompt, aspect=aspect, engine=engine, model=model or None, strict=True))
        if auto_save:
            result = _save_studio_png(data, filename)
        else:
            data_url = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
            result = {"ok": True, "success": True, "auto_saved": False, "filename": filename,
                      "data_url": data_url, "url": data_url, "size_kb": round(len(data) / 1024, 1),
                      "created_at": datetime.now().strftime("%H:%M %d/%m/%Y")}
        return JSONResponse({**result, "prompt": prompt, "engine": engine, "model": model})
    except HTTPException:
        raise
    except Exception as e:
        message = _safe_image_error(e)
        logger.error("Image studio generate error: %s", message)
        return JSONResponse({"ok": False, "error": message}, status_code=502)


@router.post("/api/image-studio/save-image")
def image_studio_save_image(payload: Dict[str, Any] = Body(...), user: User = Depends(require_editor)):
    data_url = payload.get("data_url")
    if not isinstance(data_url, str) or len(data_url) > MAX_STUDIO_IMAGE_BYTES * 4 // 3 + 100:
        raise HTTPException(400, "Ảnh cần lưu không hợp lệ hoặc quá lớn.")
    match = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", data_url)
    if not match:
        raise HTTPException(400, "Chỉ nhận ảnh PNG, JPEG hoặc WebP đã tạo trong trình duyệt.")
    try:
        image = base64.b64decode(match.group(1), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(400, "Ảnh cần lưu không đúng định dạng.") from exc
    return _save_studio_png(_studio_png(image), _studio_filename(payload.get("file_name") or ""))


@router.get("/api/image-studio/recent-images")
def image_studio_recent_images(
    user: User = Depends(get_current_user)
):
    """Lấy danh sách ảnh đã tạo gần đây trong kho Image Studio."""
    images = []
    if OUTPUTS_STUDIO_DIR.exists():
        for f in sorted(OUTPUTS_STUDIO_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
            try:
                images.append({
                    "filename": f.name,
                    "url": f"/outputs/image_studio/{f.name}",
                    "download_url": f"/api/media/download?path=outputs/image_studio/{f.name}",
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "created_at": datetime.fromtimestamp(f.stat().st_mtime).strftime("%H:%M %d/%m/%Y")
                })
            except Exception:
                pass
    return JSONResponse({"ok": True, "images": images})


@router.post("/api/image-studio/delete-image")
def image_studio_delete_image(
    payload: Dict[str, Any] = Body(...),
    user: User = Depends(require_editor)
):
    """Xóa ảnh khỏi kho Image Studio."""
    filename = (payload.get("filename") or "").strip()
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return JSONResponse({"ok": False, "error": "Tên file không hợp lệ."}, status_code=400)
    
    target = OUTPUTS_STUDIO_DIR / filename
    if target.exists() and target.is_file():
        target.unlink()
        return JSONResponse({"ok": True, "message": f"Đã xóa ảnh {filename}"})
    return JSONResponse({"ok": False, "error": "Ảnh không tồn tại."}, status_code=404)


@router.post("/api/image-studio/pull-post-prompts")
def image_studio_pull_post_prompts(
    payload: Dict[str, Any] = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Trích xuất danh sách prompt từ bài viết trong iNew."""
    post_id = payload.get("post_id")
    post = db.query(RawPost).filter_by(id=post_id).first()
    if not post:
        return JSONResponse({"ok": False, "error": "Không tìm thấy bài viết."}, status_code=404)
    
    text = post.edited_text or post.resolved_text or ""
    prompts = []

    # Dò tìm các dòng HÌNH ẢNH GỢI Ý hoặc CẢNH
    for line in text.splitlines():
        line = line.strip()
        m = re.search(r"(?:HÌNH\s*ẢNH(?:\s*GỢI\s*Ý)?|MÔ\s*TẢ(?:\s*HÌNH\s*ẢNH)?|PROMPT)\s*:\s*(.*)", line, re.I)
        if m and m.group(1).strip():
            prompts.append(m.group(1).strip())
    
    if not prompts:
        # Nếu chưa có HÌNH ẢNH GỢI Ý, lấy tiêu đề + tóm tắt
        if post.title:
            prompts.append(f"Minh hoạ thời sự: {post.title}")
    
    return JSONResponse({
        "ok": True,
        "title": post.title or f"Bài #{post.id}",
        "prompts": prompts
    })


@router.post("/api/image-studio/create-video")
async def image_studio_create_video(
    payload: Dict[str, Any] = Body(...),
    user: User = Depends(require_editor),
    db: Session = Depends(get_db)
):
    """
    Tạo video hoàn chỉnh từ ảnh của Image Studio kết hợp với Audio Kịch Bản Đọc & Tít.
    Triển khai Interface Contract 4 trong PROJECT.md.
    """
    images = payload.get("images") or payload.get("image_paths") or []
    if isinstance(images, str):
        images = [images]
    if not images and payload.get("image"):
        images = [payload.get("image")]
    if not images and payload.get("filename"):
        images = [payload.get("filename")]

    normalized_images: List[str] = []
    for img in images:
        p = Path(img)
        if not p.is_file():
            cand = OUTPUTS_STUDIO_DIR / img
            if cand.is_file():
                normalized_images.append(str(cand))
            else:
                cand2 = settings.data_dir / img
                if cand2.is_file():
                    normalized_images.append(str(cand2))
                else:
                    normalized_images.append(str(img))
        else:
            normalized_images.append(str(p))

    title = payload.get("title") or ""
    script_text = payload.get("script_text") or ""
    post_id = payload.get("post_id")
    if post_id not in (None, ""):
        try:
            if isinstance(post_id, bool) or int(post_id) <= 0 or str(int(post_id)) != str(post_id):
                raise ValueError
            post_id = int(post_id)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "success": False, "error": "Mã bài viết không hợp lệ."}, status_code=400)
    else:
        post_id = None
    aspect_ratio = payload.get("aspect_ratio") or "9:16"
    voice = payload.get("voice") or "edge:vi-VN-HoaiMyNeural"
    engine = payload.get("engine")
    model = payload.get("model")
    prompts = payload.get("prompts")
    if not prompts and payload.get("prompt"):
        prompts = [payload.get("prompt")]

    try:
        res = await assemble_flow_video(
            image_paths=normalized_images,
            title=title,
            script_text=script_text,
            voice=voice,
            aspect_ratio=aspect_ratio,
            post_id=post_id,
            engine=engine,
            model=model,
            prompts=prompts,
            user_id=user.id,
        )
        return JSONResponse({
            "ok": bool(res.get("success", False)),
            "success": bool(res.get("success", False)),
            "error": res.get("error"),
            "video_id": res.get("video_id"),
            "post_id": res.get("post_id"),
            "file_path": res.get("file_path", ""),
            "video_url": res.get("video_url", ""),
            "download_url": res.get("download_url", ""),
            "duration": res.get("duration", 0.0),
            "scenes_count": res.get("scenes_count", len(normalized_images))
        })
    except ValueError as e:
        return JSONResponse({"ok": False, "success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        logger.error(f"Image studio create-video error: {e}")
        return JSONResponse({"ok": False, "success": False, "error": str(e)}, status_code=500)
