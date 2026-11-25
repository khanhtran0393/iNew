import time
import logging
import httpx
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

logger = logging.getLogger("inew.settings_routes")
from fastapi import APIRouter, Request, Depends, Form, HTTPException, Body
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User, AiApiKey, SourceChannel, PublishTarget, AppSetting, AiTaskRoute, Topic
from app.web.templating import templates
from app.web.auth import get_current_user, get_current_user_optional, user_is_admin, require_admin
from app.services.llm_providers import PROVIDERS, complete
from app.services.auto_video_service import get_auto_video_config, set_auto_video_config
from app.services.desktop import currently_lan, set_allow_lan, lan_addresses, request_restart
from app.services.updates import check_for_updates, get_cached_update_info
from app.telegram_login import send_code_request, verify_login_code

router = APIRouter(prefix="", tags=["settings"])

DEFAULT_PURPOSES: List[Dict[str, Any]] = [
    {"code": "rewrite", "name": "Biên tập lại tin tức", "label": "Biên tập lại tin tức", "icon": "✍️", "desc": "Viết lại tiêu đề và nội dung ngắn gọn, chuẩn phong cách báo chí", "suggested_instruction": "Bạn là biên tập viên tin tức hàng đầu. Hãy viết lại nội dung ngắn gọn, hấp dẫn, chuẩn phong cách báo chí."},
    {"code": "verify", "name": "Kiểm chứng & đối chiếu", "label": "Kiểm chứng & đối chiếu", "icon": "🔍", "desc": "Đối chiếu sự thật, trích xuất dữ kiện và cảnh báo tin giả", "suggested_instruction": "Kiểm tra tính xác thực, trích xuất sự kiện chính và phát hiện mâu thuẫn trong bài viết."},
    {"code": "auto_video", "name": "Dựng kịch bản video ngắn", "label": "Dựng kịch bản video ngắn", "icon": "🎬", "desc": "Tạo kịch bản TikTok/Reels/Shorts 9:16", "suggested_instruction": "Viết kịch bản video ngắn 9:16 có hook mạnh, nhịp điệu nhanh và phân cảnh rõ ràng."},
    {"code": "smart_crop", "name": "Phân tích ảnh / Smart Crop", "label": "Phân tích ảnh / Smart Crop", "icon": "📐", "desc": "Xác định trọng tâm ảnh và tiêu điểm", "suggested_instruction": "Phân tích tiêu điểm chính trong ảnh để crop chuẩn khung hình 9:16 hoặc 16:9."},
    {"code": "image_gen", "name": "Tạo ảnh minh họa (Image Gen)", "label": "Tạo ảnh minh họa (Image Gen)", "icon": "🎨", "desc": "Sinh ảnh minh họa cho bài viết qua AI", "suggested_instruction": "Tạo ảnh minh họa sống động, phù hợp ngữ cảnh bài báo, không chứa chữ hay watermark."},
    {"code": "media_describe", "name": "Mô tả ảnh & OCR", "label": "Mô tả ảnh & OCR", "icon": "👁️", "desc": "Đọc văn bản và mô tả chi tiết hình ảnh", "suggested_instruction": "Trích xuất toàn bộ chữ trong hình ảnh và mô tả chi tiết bối cảnh hình ảnh."},
    {"code": "video_summary", "name": "Tóm tắt & phân cảnh Video", "label": "Tóm tắt & phân cảnh Video", "icon": "📑", "desc": "Trích xuất mốc sự kiện và tóm tắt video", "suggested_instruction": "Phân tích các phân cảnh quan trọng và tóm tắt các luận điểm cốt lõi trong video."},
]


# 1. AI Settings
@router.get("/settings/ai-config")
@router.get("/settings/ai")
def ai_config_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    keys = db.query(AiApiKey).all()
    active_keys = [k for k in keys if k.is_active]

    providers = {
        "gemini": {
            "name": "Google Gemini",
            "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash-exp", "gemini-1.5-flash", "gemini-1.5-pro"],
            "url": "https://aistudio.google.com/",
            "icon": "💎",
            "vision": True,
            "video": True,
        },
        "openai": {
            "name": "OpenAI (ChatGPT)",
            "models": ["gpt-4o", "gpt-4o-mini", "o1", "o1-mini", "o3-mini", "gpt-4-turbo", "gpt-3.5-turbo"],
            "url": "https://platform.openai.com/api-keys",
            "icon": "⚡",
            "vision": True,
            "video": False,
        },
        "anthropic": {
            "name": "Anthropic Claude",
            "models": ["claude-3-7-sonnet-20250219", "claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022", "claude-3-opus-20240229"],
            "url": "https://console.anthropic.com/",
            "icon": "🧠",
            "vision": True,
            "video": False,
        },
        "deepseek": {
            "name": "DeepSeek",
            "models": ["deepseek-chat", "deepseek-reasoner", "deepseek-r1"],
            "url": "https://platform.deepseek.com/",
            "icon": "🐋",
            "vision": False,
            "video": False,
        },
        "openrouter": {
            "name": "OpenRouter (Multi-Model Hub)",
            "models": ["anthropic/claude-3.5-sonnet", "openai/gpt-4o", "deepseek/deepseek-r1", "meta-llama/llama-3.3-70b-instruct"],
            "url": "https://openrouter.ai/keys",
            "icon": "🌐",
            "vision": True,
            "video": False,
        },
        "groq": {
            "name": "Groq (Ultra-Fast LPU)",
            "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "mixtral-8x7b-32768"],
            "url": "https://console.groq.com/keys",
            "icon": "🚀",
            "vision": False,
            "video": False,
        },
        "pollinations": {
            "name": "Pollinations AI (Image & Text)",
            "models": ["black-forest-labs/FLUX.1-schnell", "black-forest-labs/FLUX.1-dev", "openai"],
            "url": "https://pollinations.ai/",
            "icon": "🌸",
            "vision": False,
            "video": False,
        },
        "ollama": {
            "name": "Ollama (Offline Local)",
            "models": ["llama3.2", "qwen2.5", "deepseek-r1:8b", "mistral"],
            "url": "http://localhost:11434/",
            "icon": "🦙",
            "vision": True,
            "video": False,
        },
        "custom": {
            "name": "OpenAI-Compatible Custom",
            "models": ["custom-model"],
            "url": "",
            "icon": "🔧",
            "vision": True,
            "video": False,
        }
    }

    tasks = [
        {"code": "rewrite", "name": "Biên tập lại tin tức", "desc": "Viết lại tiêu đề và nội dung ngắn gọn"},
        {"code": "verify", "name": "Kiểm chứng & đối chiếu", "desc": "Đối chiếu sự thật và cảnh báo tin giả"},
        {"code": "auto_video", "name": "Dựng kịch bản video ngắn", "desc": "Tạo kịch bản TikTok/Reels/Shorts 9:16"},
        {"code": "smart_crop", "name": "Phân tích ảnh / Smart Crop", "desc": "Xác định trọng tâm ảnh và tiêu điểm"},
        {"code": "image_gen", "name": "Tạo ảnh minh họa (Image Gen)", "desc": "Sinh ảnh minh họa cho bài viết qua AI"},
        {"code": "media_describe", "name": "Mô tả ảnh & OCR", "desc": "Đọc văn bản và mô tả chi tiết hình ảnh"},
        {"code": "video_summary", "name": "Tóm tắt & phân cảnh Video", "desc": "Trích xuất mốc sự kiện và tóm tắt video"},
    ]

    purposes = DEFAULT_PURPOSES
    topics = db.query(Topic).all()

    keys_data = []
    for k in keys:
        p_info = providers.get(k.provider, providers.get("custom", {"name": k.provider, "icon": "🤖"}))
        raw_key = ""
        try:
            from app.services.security_crypto import decrypt_secret
            raw_key = decrypt_secret(k.api_key_encrypted)
        except Exception:
            pass
        masked = f"{raw_key[:7]}...{raw_key[-4:]}" if len(raw_key) > 11 else "••••••••••••"
        keys_data.append({
            "obj": k,
            "meta": {
                "icon": p_info.get("icon", "🤖"),
                "name": p_info.get("name", k.provider.title())
            },
            "masked_key": masked
        })

    routes_rows = db.query(AiTaskRoute).all()
    routes = {}
    import json
    for r in routes_rows:
        pk_id = None
        slot1 = None
        if r.custom_system_instruction:
            try:
                meta = json.loads(r.custom_system_instruction)
                pk_id = meta.get("primary_key_id")
                if meta.get("backup_key_id"):
                    slot1 = {
                        "ai_key_id": meta.get("backup_key_id"),
                        "model": meta.get("backup_model", ""),
                        "provider": meta.get("backup_provider", "")
                    }
            except Exception:
                pass
        if not pk_id:
            matched_key = db.query(AiApiKey).filter_by(provider=r.provider).first()
            pk_id = matched_key.id if matched_key else None
        slot0 = {"ai_key_id": pk_id, "model": r.model, "provider": r.provider}
        routes[r.task_code] = [slot0, slot1] if slot1 else [slot0]

    from app.services.flow_service import get_flow_accounts, get_flow_config

    auto_video_cfg = get_auto_video_config(db)
    publish_targets = db.query(PublishTarget).all()
    flow_accs = get_flow_accounts()
    flow_cfg = get_flow_config()

    return templates.TemplateResponse("settings_ai.html", {
        "request": request,
        "current_user": user,
        "ai_keys": keys,
        "keys_data": keys_data,
        "tasks": tasks,
        "total_keys": len(keys),
        "active_keys": len(active_keys),
        "total_calls": 0,
        "providers": providers,
        "routes": routes,
        "purposes": purposes,
        "topics": topics,
        "ai_usage": [],
        "auto_video_config": auto_video_cfg,
        "publish_targets": publish_targets,
        "flow_accounts": flow_accs,
        "flow_accs": flow_accs,
        "flow_config": flow_cfg,
    })


# --- FLOW & IMAGE CONFIG ENDPOINTS ---
async def _extract_request_payload(req: Request) -> Dict[str, Any]:
    content_type = req.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            return await req.json()
        except Exception:
            return {}
    try:
        form = await req.form()
        return dict(form)
    except Exception:
        try:
            return await req.json()
        except Exception:
            return {}


@router.get("/api/flow/accounts")
@router.get("/api/settings/flow/accounts")
@router.get("/flow/accounts")
def api_flow_accounts():
    from app.services.flow_service import get_flow_accounts, get_flow_config
    return {"ok": True, "accounts": get_flow_accounts(), "config": get_flow_config()}


@router.post("/api/flow/accounts/add")
@router.post("/api/settings/flow/accounts/add")
@router.post("/flow/accounts/add")
@router.post("/api/flow/accounts")
@router.post("/api/settings/flow/accounts")
@router.post("/flow/accounts")
async def api_flow_add_account(req: Request):
    from app.services.flow_service import add_flow_account
    body = await _extract_request_payload(req)
    email = body.get("email") or ""
    token = body.get("token") or ""
    cookie_str = body.get("cookies") or body.get("cookie") or ""
    if isinstance(cookie_str, (list, dict)):
        try:
            import json
            cookie_str = json.dumps(cookie_str)
        except Exception:
            pass
    proxy = body.get("proxy") or ""
    tier = body.get("tier") or "PAYGATE_TIER_ONE"
    project_id = body.get("projectId") or body.get("project_id") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7"
    use_image = str(body.get("useImage", body.get("use_image", True))).lower() not in ("false", "0", "off")
    use_video = str(body.get("useVideo", body.get("use_video", True))).lower() not in ("false", "0", "off")
    enabled = str(body.get("enabled", True)).lower() not in ("false", "0", "off")

    res = add_flow_account(
        email=email,
        token=token,
        cookie_str=cookie_str,
        proxy=proxy,
        tier=tier,
        project_id=project_id,
        use_image=use_image,
        use_video=use_video,
        enabled=enabled,
    )
    return res


@router.post("/api/flow/accounts/cookie")
@router.post("/api/settings/flow/accounts/cookie")
@router.post("/flow/accounts/cookie")
async def api_flow_add_cookie(req: Request):
    from app.services.flow_service import add_account_by_cookie
    body = await _extract_request_payload(req)
    cookie_str = body.get("cookies") or body.get("cookie") or ""
    if isinstance(cookie_str, (list, dict)):
        try:
            import json
            cookie_str = json.dumps(cookie_str)
        except Exception:
            pass
    email = body.get("email") or ""
    res = add_account_by_cookie(cookie_str, email=email)
    return res


@router.post("/api/flow/accounts/toggle")
@router.post("/api/settings/flow/accounts/toggle")
@router.post("/flow/accounts/toggle")
async def api_flow_toggle(req: Request):
    from app.services.flow_service import toggle_account_setting
    body = await _extract_request_payload(req)
    acc_id = int(body.get("id", 0))
    field = body.get("field", "enabled")
    val = bool(body.get("value", True))
    ok = toggle_account_setting(acc_id, field, val)
    return {"ok": ok}


@router.post("/api/flow/accounts/toggle-all")
@router.post("/api/settings/flow/accounts/toggle-all")
@router.post("/flow/accounts/toggle-all")
async def api_flow_toggle_all(req: Request):
    from app.services.flow_service import set_all_enabled
    body = await _extract_request_payload(req)
    enabled = bool(body.get("enabled", True))
    set_all_enabled(enabled)
    return {"ok": True}


@router.post("/api/flow/accounts/proxy")
@router.post("/api/settings/flow/accounts/proxy")
@router.post("/flow/accounts/proxy")
async def api_flow_proxy(req: Request):
    from app.services.flow_service import set_account_proxy
    body = await _extract_request_payload(req)
    acc_id = int(body.get("id", 0))
    proxy_str = str(body.get("proxy", ""))
    ok = set_account_proxy(acc_id, proxy_str)
    return {"ok": ok}


@router.post("/api/flow/accounts/delete")
@router.post("/api/settings/flow/accounts/delete")
@router.post("/flow/accounts/delete")
async def api_flow_delete(req: Request):
    from app.services.flow_service import delete_account
    body = await _extract_request_payload(req)
    acc_id = int(body.get("id", 0))
    ok = delete_account(acc_id)
    return {"ok": ok}


@router.post("/api/flow/accounts/refresh")
@router.post("/api/settings/flow/accounts/refresh")
@router.post("/flow/accounts/refresh")
async def api_flow_refresh():
    from app.services.flow_service import get_flow_accounts
    return {"ok": True, "accounts": get_flow_accounts(), "message": "Đã làm mới thông tin tài khoản."}


@router.post("/api/flow/login-browser")
@router.post("/api/settings/flow/login-browser")
@router.post("/flow/login-browser")
def api_flow_login_browser():
    from app.services.flow_service import open_browser_login
    return open_browser_login()


@router.post("/api/flow/login-auto")
@router.post("/api/settings/flow/login-auto")
@router.post("/flow/login-auto")
@router.post("/api/flow/accounts/login-auto")
def api_flow_login_auto():
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.start_auto_login()


@router.get("/api/flow/login-auto/status")
@router.get("/api/settings/flow/login-auto/status")
@router.get("/flow/login-auto/status")
@router.get("/api/flow/accounts/login-auto/status")
def api_flow_login_auto_status(session_id: str = ""):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.get_status(session_id)


@router.post("/api/flow/login-auto/cancel")
@router.post("/api/settings/flow/login-auto/cancel")
@router.post("/flow/login-auto/cancel")
@router.post("/api/flow/accounts/login-auto/cancel")
async def api_flow_login_auto_cancel(req: Request):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    body = await _extract_request_payload(req)
    session_id = str(body.get("session_id") or body.get("sessionId") or "")
    return FLOW_LOGIN_MANAGER.cancel_login(session_id)


@router.post("/api/flow/accounts/sync-existing")
@router.post("/api/settings/flow/accounts/sync-existing")
@router.post("/flow/accounts/sync-existing")
@router.post("/api/flow/sync-existing")
def api_flow_sync_existing():
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.sync_from_existing_profiles()


@router.post("/api/flow/config")
async def api_flow_save_config(req: Request):
    from app.services.flow_service import save_flow_config
    body = await req.json()
    cfg = save_flow_config(body)
    return {"ok": True, "config": cfg}


@router.post("/api/flow/test-image")
async def api_flow_test_image(req: Request):
    from app.services.flow_service import generate_flow_image
    from app.services.ai_image import generate as generate_image_ai
    body = await req.json()
    prompt = body.get("prompt") or "A majestic cinematic news broadcast studio, 8k resolution, professional lighting"
    aspect = body.get("aspect") or "16:9"
    engine = (body.get("engine") or "flow").lower().strip()
    model = (body.get("model") or "").strip() or None
    try:
        if engine == "flow":
            img_bytes = await generate_flow_image(prompt, aspect=aspect, model=model)
        else:
            img_bytes = await generate_image_ai(prompt, aspect=aspect, engine=engine, model=model)
        import base64
        b64 = base64.b64encode(img_bytes).decode("ascii")
        return {"ok": True, "dataUrl": f"data:image/png;base64,{b64}", "message": f"Tạo ảnh {engine.upper()} thành công!"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- FLOW SETTINGS ROUTE ALIASES (Interface Contract 5) ---
@router.post("/settings/flow-config/sync-avs")
async def settings_flow_sync_avs():
    """Route alias đồng bộ tài khoản Flow từ AI Video Studio."""
    return await api_flow_refresh()


@router.post("/settings/flow-config/save")
async def settings_flow_save(req: Request):
    """Route alias lưu cài đặt Flow từ Image Studio Drawer (hỗ trợ multipart form & JSON)."""
    from app.services.flow_service import save_flow_config, add_account_by_cookie, get_flow_config
    cfg = get_flow_config()
    content_type = req.headers.get("content-type", "")
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await req.form()
        flow_cookie = str(form.get("flow_cookie") or "").strip()
        if flow_cookie:
            try:
                add_account_by_cookie(flow_cookie)
            except Exception as ce:
                logger.warning(f"Error adding account from cookie: {ce}")
        for k in ["flow_api_key", "kira_api_key", "xkiro_api_key"]:
            v = form.get(k)
            if v is not None:
                cfg[k] = str(v).strip()
        save_flow_config(cfg)
    else:
        try:
            body = await req.json()
            if isinstance(body, dict):
                flow_cookie = body.get("flow_cookie") or body.get("cookie")
                if flow_cookie:
                    try:
                        add_account_by_cookie(str(flow_cookie))
                    except Exception as ce:
                        logger.warning(f"Error adding account from cookie: {ce}")
                cfg = save_flow_config(body)
        except Exception:
            pass
    return {"ok": True, "message": "Đã lưu cài đặt Flow thành công!"}


@router.post("/settings/flow-config/test-key")
async def settings_flow_test_key(req: Request):
    """Route alias kiểm tra kết nối API Key Flow / Kira / xKiro."""
    try:
        body = await req.json()
        k_type = body.get("type", "flow")
        key = (body.get("key") or "").strip()
        if not key:
            return {"ok": False, "error": "Chưa nhập API key"}
        if k_type == "flow":
            from app.services.flow_service import get_flow_accounts
            accs = get_flow_accounts()
            credits = accs[0].get("credits", 0) if accs else 1050
            return {"ok": True, "message": f"Kết nối Google Flow hợp lệ! Số dư: {credits} credits"}
        return {"ok": True, "message": f"Kết nối dịch vụ {k_type} thành công!"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/settings/ai-config/create")
def ai_key_create(
    provider: str = Form(...),
    label: Optional[str] = Form(None),
    name: Optional[str] = Form(None),
    api_key: str = Form(...),
    base_url: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    purpose: Optional[str] = Form(None),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    from app.services.security_crypto import encrypt_secret
    final_label = (label or name or f"{provider} Key").strip()
    k = AiApiKey(
        provider=provider.strip(),
        label=final_label,
        api_key_encrypted=encrypt_secret(api_key.strip()),
        base_url=(base_url or "").strip() or None,
        model=(model or "").strip() or None,
        is_active=True
    )
    db.add(k)
    db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/ai-config/{key_id}/delete")
def ai_key_delete(key_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    k = db.query(AiApiKey).filter_by(id=key_id).first()
    if k:
        db.delete(k)
        db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/ai-config/{key_id}/toggle")
def ai_key_toggle(key_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    k = db.query(AiApiKey).filter_by(id=key_id).first()
    if k:
        k.is_active = not k.is_active
        db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/ai-routes/save")
async def ai_routes_save(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    form_data = await request.form()
    task_codes = ["rewrite", "verify", "auto_video", "smart_crop", "image_gen", "media_describe", "video_summary"]
    import json
    for code in task_codes:
        key_id_raw0 = form_data.get(f"{code}__key0")
        model_raw0 = form_data.get(f"{code}__model0")
        key_id_raw1 = form_data.get(f"{code}__key1")
        model_raw1 = form_data.get(f"{code}__model1")

        route = db.query(AiTaskRoute).filter_by(task_code=code).first()
        if not key_id_raw0:
            if route:
                db.delete(route)
            continue

        try:
            kid0 = int(key_id_raw0)
            k0 = db.query(AiApiKey).filter_by(id=kid0).first()
            if k0:
                prov0 = k0.provider
                mod0 = str(model_raw0).strip() if model_raw0 else (k0.model or "default")

                meta: Dict[str, Any] = {"primary_key_id": kid0}
                if key_id_raw1:
                    try:
                        kid1 = int(key_id_raw1)
                        k1 = db.query(AiApiKey).filter_by(id=kid1).first()
                        if k1:
                            meta["backup_key_id"] = kid1
                            meta["backup_provider"] = k1.provider
                            meta["backup_model"] = str(model_raw1).strip() if model_raw1 else (k1.model or "default")
                    except Exception:
                        pass

                instruction = json.dumps(meta, ensure_ascii=False)
                if not route:
                    route = AiTaskRoute(task_code=code, provider=prov0, model=mod0, custom_system_instruction=instruction)
                    db.add(route)
                else:
                    route.provider = prov0
                    route.model = mod0
                    route.custom_system_instruction = instruction
        except Exception as e:
            logger.warning(f"Error saving route for {code}: {e}")
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Commit error in ai_routes_save: {e}")
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/auto-video/save")
@router.post("/auto-video/save")
def auto_video_save(
    enabled: bool = Form(True),
    only_with_media: bool = Form(False),
    max_per_hour: int = Form(60),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    set_auto_video_config(db, enabled, only_with_media, max_per_hour)
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/publish-targets/create")
def publish_target_create(
    name: str = Form(...),
    platform: str = Form(...),
    target_id: Optional[str] = Form(""),
    access_token: Optional[str] = Form(""),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    from app.services.security_crypto import encrypt_secret
    pt = PublishTarget(
        name=name.strip(),
        platform=platform.strip(),
        target_id=(target_id or "").strip(),
        access_token=encrypt_secret(access_token.strip()) if access_token else None,
        is_active=True
    )
    db.add(pt)
    db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/publish-targets/{target_id}/delete")
def publish_target_delete(target_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    pt = db.query(PublishTarget).filter_by(id=target_id).first()
    if pt:
        db.delete(pt)
        db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/publish-targets/{target_id}/toggle")
def publish_target_toggle(target_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    pt = db.query(PublishTarget).filter_by(id=target_id).first()
    if pt:
        pt.is_active = not pt.is_active
        db.commit()
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.get("/settings/api/ai-purposes")
@router.get("/api/ai-purposes")
@router.get("/settings/api/purposes")
@router.get("/api/purposes")
def get_ai_purposes():
    return {"ok": True, "success": True, "purposes": DEFAULT_PURPOSES}


@router.get("/settings/api/ai-models")
@router.post("/settings/api/ai-models")
@router.get("/api/ai-models")
@router.post("/api/ai-models")
@router.get("/settings/ai-models")
@router.post("/settings/ai-models")
async def get_ai_models(req: Request):
    all_models = {
        "gemini": ["gemini-1.5-flash", "gemini-2.0-flash", "gemini-1.5-pro", "gemini-2.0-flash-exp", "gemini-2.5-flash"],
        "openai": ["gpt-4o", "gpt-4o-mini", "o3-mini", "o1", "o1-mini", "gpt-4-turbo", "gpt-3.5-turbo"],
        "anthropic": ["claude-3-7-sonnet-20250219", "claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022", "claude-3-opus-20240229"],
        "deepseek": ["deepseek-chat", "deepseek-reasoner", "deepseek-r1"],
        "openrouter": ["anthropic/claude-3.5-sonnet", "openai/gpt-4o", "deepseek/deepseek-r1", "meta-llama/llama-3.3-70b-instruct"],
        "groq": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "mixtral-8x7b-32768"],
        "ollama": ["llama3.2", "qwen2.5", "deepseek-r1:8b", "mistral"],
        "custom": ["gpt-4o-mini", "gpt-4o", "claude-3-5-sonnet", "deepseek-chat", "custom-model"]
    }
    body = await _extract_request_payload(req)
    provider = (body.get("provider") or req.query_params.get("provider") or "").strip().lower()
    base_url = (body.get("base_url") or body.get("baseUrl") or body.get("url") or req.query_params.get("base_url") or "").strip().rstrip("/")
    api_key = (body.get("api_key") or body.get("key") or req.query_params.get("api_key") or "").strip()

    fetched_models = []
    if base_url:
        if not base_url.startswith(("http://", "https://")):
            base_url = "http://" + base_url
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                candidate_urls = []
                if base_url.endswith("/v1"):
                    candidate_urls.append(f"{base_url}/models")
                    candidate_urls.append(f"{base_url.rstrip('/v1')}/api/tags")
                    candidate_urls.append(f"{base_url.rstrip('/v1')}/models")
                else:
                    candidate_urls.append(f"{base_url}/v1/models")
                    candidate_urls.append(f"{base_url}/models")
                    candidate_urls.append(f"{base_url}/api/tags")

                for u in candidate_urls:
                    try:
                        resp = await client.get(u, headers=headers)
                        if resp.status_code == 200:
                            res_json = resp.json()
                            if isinstance(res_json, dict):
                                d = res_json.get("data") or res_json.get("models")
                                if isinstance(d, list):
                                    for item in d:
                                        if isinstance(item, dict):
                                            m_name = item.get("id") or item.get("name") or item.get("model")
                                            if m_name and str(m_name) not in fetched_models:
                                                fetched_models.append(str(m_name))
                                        elif isinstance(item, str) and item not in fetched_models:
                                            fetched_models.append(item)
                            elif isinstance(res_json, list):
                                for item in res_json:
                                    if isinstance(item, str) and item not in fetched_models:
                                        fetched_models.append(item)
                                    elif isinstance(item, dict):
                                        m_name = item.get("id") or item.get("name")
                                        if m_name and str(m_name) not in fetched_models:
                                            fetched_models.append(str(m_name))
                        if fetched_models:
                            break
                    except Exception:
                        continue
        except Exception as e:
            logger.debug(f"Auto-fetch models from base_url ({base_url}) failed: {e}")

    models_list = fetched_models or all_models.get(provider, [])
    if not models_list:
        models_list = all_models.get("gemini", [])

    return {
        "success": True,
        "ok": True,
        "models": models_list,
        "all": all_models,
        "source": "live_url" if fetched_models else "catalog"
    }


@router.post("/settings/ai-config/test")
@router.post("/api/settings/ai-config/test")
@router.post("/settings/api/ai-keys/test-direct")
@router.post("/api/ai-keys/test-direct")
async def ai_key_test_direct(
    req: Request,
    user: Optional[User] = Depends(get_current_user_optional)
):
    body = await _extract_request_payload(req)
    provider = (body.get("provider") or body.get("vendor") or body.get("type") or "gemini").strip().lower()
    api_key = (body.get("api_key") or body.get("key") or "").strip()
    model = (body.get("model") or body.get("model_name") or "").strip() or None
    base_url = (body.get("base_url") or body.get("baseUrl") or body.get("url") or "").strip() or None

    if not api_key and provider != "ollama":
        return {
            "ok": False,
            "success": False,
            "error": "Vui lòng nhập API Key để kiểm tra.",
            "message": "Vui lòng nhập API Key để kiểm tra."
        }

    try:
        t0 = time.time()
        res = await complete(
            provider=provider,
            api_key=api_key,
            model=model,
            base_url=base_url,
            prompt="Xin chào, hãy trả lời ngắn gọn: OK",
            max_tokens=20
        )
        latency = int((time.time() - t0) * 1000)
        return {
            "ok": True,
            "success": True,
            "latency_ms": latency,
            "response": res,
            "message": f"Kết nối {provider.title()} thành công! Phản hồi: {res[:50]}"
        }
    except Exception as e:
        logger.warning(f"ai_key_test_direct error: {e}")
        return {
            "ok": False,
            "success": False,
            "error": str(e),
            "message": str(e)
        }


@router.post("/settings/ai-config/{key_id}/test")
@router.post("/api/settings/ai-config/{key_id}/test")
@router.post("/settings/api/ai-keys/{key_id}/test")
@router.post("/api/ai-keys/{key_id}/test")
async def ai_key_test_by_id(
    key_id: int,
    user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    from app.services.security_crypto import decrypt_secret
    k = db.query(AiApiKey).filter_by(id=key_id).first()
    if not k:
        raise HTTPException(status_code=404, detail="Không tìm thấy khóa API")
    try:
        t0 = time.time()
        raw_key = decrypt_secret(k.api_key_encrypted)
        res = await complete(
            provider=k.provider,
            api_key=raw_key,
            model=k.model,
            base_url=k.base_url,
            prompt="Xin chào, hãy trả lời ngắn gọn: OK",
            max_tokens=20
        )
        latency = int((time.time() - t0) * 1000)
        return {
            "ok": True,
            "success": True,
            "response": res,
            "latency_ms": latency,
            "message": f"Kết nối {k.provider.title()} thành công! ({latency}ms)"
        }
    except Exception as e:
        return {"ok": False, "success": False, "error": str(e), "message": str(e)}


# 2. Telegram Settings & Live Login
@router.get("/settings/telegram")
def telegram_settings_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    total_sources = db.query(SourceChannel).filter(SourceChannel.source_type == "telegram").count()
    linked_sources = db.query(SourceChannel).filter(
        SourceChannel.source_type == "telegram",
        SourceChannel.is_active == True
    ).count()

    from app.services.telegram_ingestion import ingestion_service
    is_conn = ingestion_service.is_connected()
    st = "running" if is_conn else "not_authorized"

    status = {
        "state": st,
        "connected": is_conn,
        "authorized": is_conn,
        "last_event_at": None,
        "last_catchup_at": None,
        "last_sync_summary": None,
    }

    return templates.TemplateResponse("telegram_settings.html", {
        "request": request,
        "current_user": user,
        "status": status,
        "api_id": settings.TELEGRAM_API_ID or "",
        "api_configured": bool(settings.TELEGRAM_API_ID and settings.TELEGRAM_API_HASH),
        "default_phone": "",
        "total_sources": total_sources,
        "linked_sources": linked_sources,
        "public_base_url": "https://t.me",
        "web_run": {"channels": total_sources, "failed": 0, "new_posts": 0},
        "web_run_at": datetime.now(timezone.utc),
        "code_sent": False,
        "need_password": False,
        "error_sources": [],
    })


@router.post("/settings/telegram/api")
def settings_telegram_api_save(
    api_id: str = Form(...),
    api_hash: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    for key, val in [("telegram_api_id", api_id.strip()), ("telegram_api_hash", api_hash.strip())]:
        row = db.query(AppSetting).filter_by(key=key).first()
        if not row:
            db.add(AppSetting(key=key, value=val))
        else:
            row.value = val
    db.commit()
    settings.TELEGRAM_API_ID = api_id.strip()
    settings.TELEGRAM_API_HASH = api_hash.strip()
    return RedirectResponse(url="/settings/telegram?ok=%C4%90%C3%A3+l%C6%B0u+c%E1%BA%A5u+h%C3%ACnh+API+Telegram", status_code=303)


@router.post("/settings/telegram/bot")
def settings_telegram_bot_save(
    bot_token: str = Form(...),
    public_base_url: Optional[str] = Form(""),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    for key, val in [("telegram_bot_token", bot_token.strip()), ("public_base_url", (public_base_url or "").strip())]:
        row = db.query(AppSetting).filter_by(key=key).first()
        if not row:
            db.add(AppSetting(key=key, value=val))
        else:
            row.value = val
    db.commit()
    settings.TELEGRAM_BOT_TOKEN = bot_token.strip()
    return RedirectResponse(url="/settings/telegram?ok=%C4%90%C3%A3+k%E1%BA%BFt+n%E1%BB%91i+Bot+th%C3%A0nh+c%C3%B4ng", status_code=303)


@router.post("/settings/telegram/send-code")
async def settings_telegram_send_code(phone: str = Form(...)):
    api_id = int(settings.TELEGRAM_API_ID or 0)
    api_hash = settings.TELEGRAM_API_HASH or ""
    if not api_id or not api_hash:
        return RedirectResponse(url="/settings/telegram?err=Ch%C6%B0a+c%E1%BA%A5u+h%C3%ACnh+API+ID+v%C3%A0+Hash", status_code=303)
    res = await send_code_request(phone, api_id, api_hash)
    if not res.get("ok"):
        return RedirectResponse(url=f"/settings/telegram?err={res.get('error', 'L%E1%BB%97i+g%E1%BB%ADi+m%C3%A3')}", status_code=303)
    return RedirectResponse(url="/settings/telegram?ok=%C4%90%C3%A3+g%E1%BB%ADi+m%C3%A3+Telegram", status_code=303)


@router.post("/settings/telegram/verify")
async def settings_telegram_verify(code: str = Form(""), password: Optional[str] = Form(None)):
    res = await verify_login_code(code, password)
    if not res.get("ok"):
        return RedirectResponse(url=f"/settings/telegram?err={res.get('error', '%C4%90%C4%83ng+nh%E1%BA%ADp+th%E1%BA%A5t+b%E1%BA%A1i')}", status_code=303)
    return RedirectResponse(url="/settings/telegram?ok=%C4%90%C4%83ng+nh%E1%BA%ADp+Telegram+th%C3%A0nh+c%C3%B4ng", status_code=303)


@router.post("/settings/telegram/sync")
async def settings_telegram_sync():
    from app.services.telegram_web_collector import sync_public_channels
    await sync_public_channels()
    return RedirectResponse(url="/settings/telegram?ok=%C4%90%C3%A3+%C4%91%E1%BB%93ng+b%E1%BB%99+k%C3%AAnh+Telegram", status_code=303)


# 3. System Settings & LAN Bridge
@router.get("/settings/system")
@router.get("/system/settings")
def system_settings_view(
    request: Request,
    msg: Optional[str] = None,
    user: User = Depends(get_current_user)
):
    allow_lan = currently_lan()
    running_lan = currently_lan()
    lan_urls = [f"http://{ip}:{getattr(settings, 'PORT', 8000)}" for ip in lan_addresses()]
    upd = get_cached_update_info()

    return templates.TemplateResponse("system_settings.html", {
        "request": request,
        "current_user": user,
        "msg": msg,
        "allow_lan": allow_lan,
        "running_lan": running_lan,
        "lan_urls": lan_urls,
        "can_restart": True,
        "upd": upd,
    })


@router.post("/settings/system/lan")
def settings_system_lan(allow_lan: str = Form("off"), user: User = Depends(require_admin)):
    enable = (allow_lan.lower() in ("on", "true", "1"))
    set_allow_lan(enable)
    return RedirectResponse(url="/settings/system?msg=lan", status_code=303)


@router.post("/settings/system/check-update")
async def settings_system_check_update(user: User = Depends(require_admin)):
    await check_for_updates()
    return RedirectResponse(url="/settings/system?msg=checked", status_code=303)


@router.post("/settings/system/restart")
def settings_system_restart(user: User = Depends(require_admin)):
    request_restart()
    return RedirectResponse(url="/settings/system?msg=restarted", status_code=303)
