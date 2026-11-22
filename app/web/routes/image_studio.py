import os
import re
import json
import logging
from typing import Optional, List, Dict, Any
from pathlib import Path
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Depends, HTTPException, Body
from fastapi.responses import JSONResponse, FileResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, RawPost
from app.web.templating import templates
from app.web.auth import get_current_user, require_editor
from app.services.flow_service import get_flow_config
from app.services.ai_image import generate, ASPECTS

logger = logging.getLogger("ak_news.image_studio")

router = APIRouter(prefix="", tags=["image_studio"])

OUTPUTS_STUDIO_DIR = Path("data/outputs/image_studio")
OUTPUTS_STUDIO_DIR.mkdir(parents=True, exist_ok=True)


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
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        return JSONResponse({"ok": False, "error": "Vui lòng nhập prompt tạo ảnh."}, status_code=400)
    
    aspect = payload.get("aspect_ratio") or "9:16"
    custom_name = payload.get("file_name") or ""
    engine = payload.get("engine") or "flow"
    model = payload.get("model") or ""

    remove_wm = bool(payload.get("remove_watermark", True))
    if remove_wm and "no watermark" not in prompt.lower():
        prompt = f"{prompt}, ultra-realistic, natural lighting, no watermark, no text, no logo"

    clean_name = re.sub(r"[^\w\-]", "_", custom_name).strip("_")
    ts = int(datetime.now().timestamp())
    filename = f"{clean_name}_{ts}.png" if clean_name else f"flow_img_{ts}_{os.urandom(3).hex()}.png"
    out_file = OUTPUTS_STUDIO_DIR / filename

    try:
        if engine == "pollinations":
            from app.services.ai_image import _pollinations
            from app.services.llm_providers import http_client
            async with http_client() as client:
                data = await _pollinations(client, "", model or "black-forest-labs/FLUX.1-schnell", prompt, aspect)
        else:
            data = await generate(prompt, aspect=aspect)
        out_file.write_bytes(data)

        return JSONResponse({
            "ok": True,
            "filename": filename,
            "url": f"/outputs/image_studio/{filename}",
            "download_url": f"/api/media/download?path=outputs/image_studio/{filename}",
            "prompt": prompt,
            "size_kb": round(len(data) / 1024, 1),
            "created_at": datetime.now().strftime("%H:%M %d/%m/%Y")
        })
    except Exception as e:
        logger.error(f"Image studio generate error: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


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
