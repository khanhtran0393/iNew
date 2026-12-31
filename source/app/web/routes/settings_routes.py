import time
import logging
import httpx
import json
from urllib.parse import urlencode, urlsplit
from sqlalchemy.exc import SQLAlchemyError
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
from app.web.routes import social_oauth
from app.web.auth import get_current_user, get_current_user_optional, user_is_admin, require_admin
from app.services.llm_providers import PROVIDERS, complete
from app.services.auto_video_service import get_auto_video_config, set_auto_video_config
from app.services.desktop import currently_lan, set_allow_lan, lan_addresses, request_restart
from app.services.updates import check_for_updates, get_cached_update_info
from app.services.publish_platforms import automatic_post_issues, PUBLISH_PLATFORMS, get_publish_target_metadata, validate_target_fields
from app.telegram_login import send_code_request, verify_login_code

router = APIRouter(prefix="", tags=["settings"])

router.include_router(social_oauth.router)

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
    user: User = Depends(require_admin),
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
    from app.services.ai_key_router import TASK_CAPABILITY_MAP
    task_capabilities = {
        code: sorted(TASK_CAPABILITY_MAP.get(code, set())) for code in (task["code"] for task in tasks)
    }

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

    routes_rows = db.query(AiTaskRoute).order_by(
        AiTaskRoute.priority.is_(None), AiTaskRoute.priority.asc(), AiTaskRoute.id.asc()
    ).all()
    routes = {}
    import json
    for r in routes_rows:
        if r.task_code in routes:
            continue
        pk_id = r.ai_key_id
        slot1 = None
        if r.custom_system_instruction:
            try:
                meta = json.loads(r.custom_system_instruction)
                if isinstance(meta, dict):
                    if pk_id is None:
                        pk_id = meta.get("primary_key_id")
                    if meta.get("backup_key_id"):
                        slot1 = {
                            "ai_key_id": meta.get("backup_key_id"),
                            "model": meta.get("backup_model", ""),
                            "provider": meta.get("backup_provider", "")
                        }
            except (ValueError, TypeError):
                pass
        if pk_id is None:
            matched_key = db.query(AiApiKey).filter_by(provider=r.provider).order_by(
                AiApiKey.priority.asc(), AiApiKey.failure_count.asc(), AiApiKey.id.asc()
            ).first()
            pk_id = matched_key.id if matched_key else None
        slot0 = {"ai_key_id": pk_id, "model": r.model, "provider": r.provider}
        routes[r.task_code] = [slot0, slot1] if slot1 else [slot0]

    from app.services.flow_service import get_flow_accounts, get_flow_config

    auto_video_cfg = get_auto_video_config(db)
    from app.services.publish_platforms import target_options
    publish_targets = [t for t in db.query(PublishTarget).all() if not target_options(t).get("archived")]
    flow_accs = get_flow_accounts()
    flow_cfg = get_flow_config()

    return templates.TemplateResponse("settings_ai.html", {
        "request": request,
        "current_user": user,
        "ai_keys": keys,
        "keys_data": keys_data,
        "tasks": tasks,
        "task_capabilities": task_capabilities,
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
        "oauth_cards": social_oauth.cards(db, request),
        "publish_platforms": PUBLISH_PLATFORMS,
        "publish_issues": {t.id: automatic_post_issues(t) for t in publish_targets},
        "publish_metadata": {t.id: get_publish_target_metadata(t) for t in publish_targets},
        "publish_notice": request.query_params.get("publish_notice", ""),
        "publish_error": request.query_params.get("publish_error", ""),
        "flow_accounts": flow_accs,
        "flow_accs": flow_accs,
        "flow_config": flow_cfg,
    })


# --- FLOW & IMAGE CONFIG ENDPOINTS ---
async def _extract_request_payload(req: Request) -> Dict[str, Any]:
    content_type = req.headers.get("content-type", "").lower()
    try:
        if "application/json" in content_type:
            body = await req.json()
        elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
            body = dict(await req.form())
        elif not await req.body():
            return {}
        else:
            body = await req.json()
    except (ValueError, UnicodeError, TypeError):
        raise HTTPException(400, "Nội dung yêu cầu không hợp lệ.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Nội dung yêu cầu phải là một đối tượng JSON.")
    return body


def _flow_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if str(value).strip().lower() in ("true", "1", "on"):
        return True
    if str(value).strip().lower() in ("false", "0", "off"):
        return False
    raise HTTPException(400, "Giá trị bật/tắt không hợp lệ.")


def _flow_account_id(body: Dict[str, Any]) -> int:
    value = body.get("id")
    try:
        if isinstance(value, bool) or int(value) <= 0 or str(int(value)) != str(value):
            raise ValueError
        return int(value)
    except (ValueError, TypeError):
        raise HTTPException(400, "Mã tài khoản không hợp lệ.")


def _persist_flow_config(body: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.flow_service import save_flow_config
    try:
        return save_flow_config(body)
    except (ValueError, TypeError):
        raise HTTPException(400, "Cấu hình Flow không hợp lệ.")
    except (OSError, RuntimeError):
        raise HTTPException(503, "Không lưu được cấu hình Flow. Hãy kiểm tra quyền ghi thư mục dữ liệu rồi thử lại.")


def _verify_saved_flow_account(result: Dict[str, Any]) -> Dict[str, Any]:
    if not result.get("ok"):
        raise HTTPException(400, result.get("error") or "Không lưu được tài khoản Flow.")
    from app.services.flow_service import get_flow_accounts
    saved = next((a for a in get_flow_accounts() if a.get("id") == result.get("id")), None)
    if saved != result.get("account"):
        raise HTTPException(503, "Không lưu được tài khoản Flow vào thư mục dữ liệu.")
    return result


@router.get("/api/flow/accounts")
@router.get("/api/settings/flow/accounts")
@router.get("/flow/accounts")
def api_flow_accounts(user: User = Depends(require_admin)):
    from app.services.flow_service import get_flow_accounts, get_flow_config
    return {"ok": True, "accounts": get_flow_accounts(), "config": get_flow_config()}


@router.post("/api/flow/accounts/add")
@router.post("/api/settings/flow/accounts/add")
@router.post("/flow/accounts/add")
@router.post("/api/flow/accounts")
@router.post("/api/settings/flow/accounts")
@router.post("/flow/accounts")
async def api_flow_add_account(req: Request, user: User = Depends(require_admin)):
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
    return _verify_saved_flow_account(res)


@router.post("/api/flow/accounts/cookie")
@router.post("/api/settings/flow/accounts/cookie")
@router.post("/flow/accounts/cookie")
async def api_flow_add_cookie(req: Request, user: User = Depends(require_admin)):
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
    return _verify_saved_flow_account(res)


@router.post("/api/flow/accounts/toggle")
@router.post("/api/settings/flow/accounts/toggle")
@router.post("/flow/accounts/toggle")
async def api_flow_toggle(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import toggle_account_setting
    body = await _extract_request_payload(req)
    acc_id = _flow_account_id(body)
    field = body.get("field", "enabled")
    if field not in ("enabled", "useImage", "useVideo"):
        raise HTTPException(400, "Thuộc tính tài khoản không hợp lệ.")
    val = _flow_bool(body.get("value"))
    ok = toggle_account_setting(acc_id, field, val)
    if ok:
        from app.services.flow_service import get_flow_accounts
        if not any(a.get("id") == acc_id and a.get(field) == val for a in get_flow_accounts()):
            raise HTTPException(503, "Không lưu được thay đổi tài khoản Flow.")
    return {"ok": ok}


@router.post("/api/flow/accounts/toggle-all")
@router.post("/api/settings/flow/accounts/toggle-all")
@router.post("/flow/accounts/toggle-all")
async def api_flow_toggle_all(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import set_all_enabled
    body = await _extract_request_payload(req)
    enabled = _flow_bool(body.get("enabled"))
    set_all_enabled(enabled)
    from app.services.flow_service import get_flow_accounts
    if any(a.get("enabled", True) != enabled for a in get_flow_accounts()):
        raise HTTPException(503, "Không lưu được thay đổi tài khoản Flow.")
    return {"ok": True}


@router.post("/api/flow/accounts/proxy")
@router.post("/api/settings/flow/accounts/proxy")
@router.post("/flow/accounts/proxy")
async def api_flow_proxy(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import set_account_proxy
    body = await _extract_request_payload(req)
    acc_id = _flow_account_id(body)
    proxy_str = str(body.get("proxy", ""))
    ok = set_account_proxy(acc_id, proxy_str)
    if ok:
        from app.services.flow_service import get_flow_accounts
        if not any(a.get("id") == acc_id and a.get("proxy") == proxy_str for a in get_flow_accounts()):
            raise HTTPException(503, "Không lưu được proxy của tài khoản Flow.")
    return {"ok": ok}


@router.post("/api/flow/accounts/delete")
@router.post("/api/settings/flow/accounts/delete")
@router.post("/flow/accounts/delete")
async def api_flow_delete(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import delete_account
    body = await _extract_request_payload(req)
    acc_id = _flow_account_id(body)
    ok = delete_account(acc_id)
    if ok:
        from app.services.flow_service import get_flow_accounts
        if any(a.get("id") == acc_id for a in get_flow_accounts()):
            raise HTTPException(503, "Không xóa được tài khoản Flow khỏi cấu hình.")
    return {"ok": ok}


@router.post("/api/flow/accounts/refresh")
@router.post("/api/settings/flow/accounts/refresh")
@router.post("/flow/accounts/refresh")
async def api_flow_refresh(user: User = Depends(require_admin)):
    from app.services.flow_service import get_flow_accounts
    return {"ok": True, "accounts": get_flow_accounts(), "message": "Đã làm mới thông tin tài khoản."}


@router.post("/api/flow/login-browser")
@router.post("/api/settings/flow/login-browser")
@router.post("/flow/login-browser")
def api_flow_login_browser(user: User = Depends(require_admin)):
    from app.services.flow_service import open_browser_login
    return open_browser_login()


@router.post("/api/flow/login-auto")
@router.post("/api/settings/flow/login-auto")
@router.post("/flow/login-auto")
@router.post("/api/flow/accounts/login-auto")
def api_flow_login_auto(user: User = Depends(require_admin)):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.start_auto_login()


@router.get("/api/flow/login-auto/status")
@router.get("/api/settings/flow/login-auto/status")
@router.get("/flow/login-auto/status")
@router.get("/api/flow/accounts/login-auto/status")
def api_flow_login_auto_status(session_id: str = "", user: User = Depends(require_admin)):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.get_status(session_id)


@router.post("/api/flow/login-auto/cancel")
@router.post("/api/settings/flow/login-auto/cancel")
@router.post("/flow/login-auto/cancel")
@router.post("/api/flow/accounts/login-auto/cancel")
async def api_flow_login_auto_cancel(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    body = await _extract_request_payload(req)
    session_id = str(body.get("session_id") or body.get("sessionId") or "")
    return FLOW_LOGIN_MANAGER.cancel_login(session_id)


@router.post("/api/flow/accounts/sync-existing")
@router.post("/api/settings/flow/accounts/sync-existing")
@router.post("/flow/accounts/sync-existing")
@router.post("/api/flow/sync-existing")
def api_flow_sync_existing(user: User = Depends(require_admin)):
    from app.services.flow_service import FLOW_LOGIN_MANAGER
    return FLOW_LOGIN_MANAGER.sync_from_existing_profiles()


@router.post("/api/flow/config")
async def api_flow_save_config(req: Request, user: User = Depends(require_admin)):
    body = await _extract_request_payload(req)
    cfg = _persist_flow_config(body)
    return {"ok": True, "config": cfg}


@router.post("/api/flow/test-image")
async def api_flow_test_image(req: Request, user: User = Depends(require_admin)):
    from app.services.flow_service import generate_flow_image
    from app.services.ai_image import generate as generate_image_ai
    body = await _extract_request_payload(req)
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
async def settings_flow_sync_avs(user: User = Depends(require_admin)):
    """Route alias đồng bộ tài khoản Flow từ AI Video Studio."""
    return await api_flow_refresh(user)


@router.post("/settings/flow-config/save")
async def settings_flow_save(req: Request, user: User = Depends(require_admin)):
    """Route alias lưu cài đặt Flow từ Image Studio Drawer (hỗ trợ multipart form & JSON)."""
    from app.services.flow_service import add_account_by_cookie
    body = await _extract_request_payload(req)
    cfg = {}
    content_type = req.headers.get("content-type", "").lower()
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        for k in ["flow_api_key", "kira_api_key", "xkiro_api_key"]:
            v = body.get(k)
            if v is not None:
                cfg[k] = str(v).strip()
    else:
        cfg = {k: v for k, v in body.items() if k not in ("flow_cookie", "cookie")}
    flow_cookie = body.get("flow_cookie") or body.get("cookie")
    if flow_cookie:
        if not isinstance(flow_cookie, str):
            raise HTTPException(400, "Cookie Flow không đúng định dạng.")
        _verify_saved_flow_account(add_account_by_cookie(flow_cookie.strip()))
    _persist_flow_config(cfg)
    return {"ok": True, "message": "Đã lưu cài đặt Flow thành công!"}


@router.post("/settings/flow-config/test-key")
async def settings_flow_test_key(req: Request, user: User = Depends(require_admin)):
    """Read the selected provider's model API without creating a billable image."""
    body = await _extract_request_payload(req)
    key = body.get("key")
    if not isinstance(key, str) or not key.strip():
        raise HTTPException(400, "Chưa nhập API key hợp lệ.")
    key = key.strip()
    kind = body.get("type", "flow")
    if kind not in ("flow", "gemini", "kira", "xkiro"):
        raise HTTPException(400, "Nguồn kiểm tra API không được hỗ trợ.")
    from app.services.ai_model_catalog import DEFAULT_MODEL_BASES, ModelDiscoveryError, fetch_model_ids
    from app.services.ai_key_router import resolve_candidates
    from app.services.flow_service import get_flow_config
    provider = "gemini" if kind == "flow" else kind
    labels = {"gemini": "Google AI Studio", "kira": "Kira AI", "xkiro": "xKiro"}
    bases = {"gemini": DEFAULT_MODEL_BASES["gemini"], "kira": "https://api.kiraai.vn/v1", "xkiro": "https://api.xkiro.com/v1"}
    cfg = get_flow_config()
    base = cfg.get(f"{kind}_base_url") or bases[provider]
    # A saved connection's endpoint is authoritative, just as in image generation.
    for candidate in resolve_candidates("image_gen"):
        if candidate.get("provider") == provider and candidate.get("api_key") == key:
            base = candidate.get("base_url") or base
            break
    try:
        models = await fetch_model_ids(provider, base, key)
    except (ModelDiscoveryError, ValueError) as exc:
        provider_status = getattr(exc, "status_code", None)
        status = provider_status if provider_status in (400, 401, 403, 404, 405, 429) else 502
        message = f"Chưa xác minh được kết nối {labels[provider]} qua danh sách model: {exc}"
        return JSONResponse({"ok": False, "verified": False, "verification_scope": "model_listing", "error": message, "message": message, "provider_status": provider_status}, status_code=status)
    message = f"Đã đọc {len(models)} model từ {labels[provider]} bằng thông tin cấp quyền đã nhập. Kiểm tra này không tạo ảnh, không xác nhận số dư hoặc quyền tạo ảnh."
    if kind == "flow":
        message += " Key Google AI Studio không xác minh phiên đăng nhập Google Flow."
    return {"ok": True, "verified": True, "verification_scope": "model_listing", "model_count": len(models), "message": message}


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
    from app.services.llm_providers import DEFAULT_PROVIDER_MODELS
    final_label = (label or name or f"{provider} Key").strip()
    final_model = (model or "").strip()
    if (base_url or provider.strip().lower() in {"custom", "local"}) and final_model.lower() in {"", "default", "custom-model"}:
        raise HTTPException(status_code=422, detail="Cần chọn hoặc nhập model ID của hãng AI trước khi lưu.")
    final_model = final_model or DEFAULT_PROVIDER_MODELS.get(provider.strip().lower())
    if not final_model:
        raise HTTPException(status_code=422, detail="Cần chọn model cho nhà cung cấp này")
    final_purpose = (purpose or "general").strip() or "general"
    k = AiApiKey(
        provider=provider.strip(),
        label=final_label,
        api_key_encrypted=encrypt_secret(api_key.strip()),
        base_url=(base_url or "").strip() or None,
        model=final_model,
        purpose=final_purpose,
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
    from app.services.ai_key_router import TASK_CAPABILITY_MAP
    import json
    # Validate submitted selections before changing any route in this request.
    selected_keys = {}
    for code in task_codes:
        for slot in (0, 1):
            raw = form_data.get(f"{code}__key{slot}")
            if not raw:
                continue
            try:
                key = db.get(AiApiKey, int(raw))
            except (ValueError, TypeError):
                key = None
            if key is None:
                raise HTTPException(status_code=422, detail="Tài khoản AI đã chọn không tồn tại. Vui lòng tải lại trang và chọn lại.")
            if not key.is_active:
                raise HTTPException(status_code=422, detail="Tài khoản AI đã tắt; hãy bật tài khoản trước khi phân việc.")
            allowed_providers = TASK_CAPABILITY_MAP.get(code, set())
            if (key.provider or "").strip().lower() not in allowed_providers:
                raise HTTPException(status_code=422, detail="Hãng AI đã chọn không hỗ trợ công việc này.")
            if key.topic_id is not None:
                raise HTTPException(status_code=422, detail="Tài khoản giới hạn theo chủ đề; không thể gán vào tuyến chung của công việc.")
            selected_keys[(code, slot)] = key
    for code in task_codes:
        if f"{code}__key0" not in form_data:
            continue
        key_id_raw0 = form_data.get(f"{code}__key0")
        model_raw0 = form_data.get(f"{code}__model0")
        key_id_raw1 = form_data.get(f"{code}__key1")
        model_raw1 = form_data.get(f"{code}__model1")

        task_routes = db.query(AiTaskRoute).filter_by(task_code=code).order_by(
            AiTaskRoute.priority.is_(None), AiTaskRoute.priority.asc(), AiTaskRoute.id.asc()
        ).all()
        route = task_routes[0] if task_routes else None
        if not key_id_raw0:
            # "Tự động" removes explicit routing for this task, including rows
            # the two-slot form cannot display, rather than exposing a backup row.
            for task_route in task_routes:
                db.delete(task_route)
            continue

        k0 = selected_keys[(code, 0)]
        mod0 = str(model_raw0).strip() if model_raw0 else (k0.model or "default")
        meta: Dict[str, Any] = {}
        if route and route.custom_system_instruction:
            try:
                existing = json.loads(route.custom_system_instruction)
            except (ValueError, TypeError):
                existing = None
            if isinstance(existing, dict):
                meta.update(existing)
            else:
                meta["system_instruction"] = route.custom_system_instruction
        meta["primary_key_id"] = k0.id
        if f"{code}__key1" in form_data:
            for field in ("backup_key_id", "backup_provider", "backup_model"):
                meta.pop(field, None)
            if key_id_raw1:
                k1 = selected_keys[(code, 1)]
                meta["backup_key_id"] = k1.id
                meta["backup_provider"] = k1.provider
                meta["backup_model"] = str(model_raw1).strip() if model_raw1 else (k1.model or "default")

        instruction = json.dumps(meta, ensure_ascii=False)
        if not route:
            route = AiTaskRoute(task_code=code, ai_key_id=k0.id, provider=k0.provider, model=mod0, custom_system_instruction=instruction)
            db.add(route)
        else:
            route.ai_key_id = k0.id
            route.provider = k0.provider
            route.model = mod0
            route.custom_system_instruction = instruction
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Commit error in ai_routes_save: {e}")
        raise HTTPException(status_code=500, detail="Chưa lưu được phân việc AI. Vui lòng thử lại.") from e
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/auto-video/save")
@router.post("/auto-video/save")
def auto_video_save(
    enabled: bool = Form(False),
    only_with_media: bool = Form(False),
    max_per_hour: int = Form(60),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    set_auto_video_config(db, enabled, only_with_media, max_per_hour, user_id=user.id)
    return RedirectResponse(url="/settings/ai", status_code=303)


@router.post("/settings/publish-targets/create")
def publish_target_create(
    request: Request,
    name: str = Form(...),
    platform: str = Form(...),
    target_id: Optional[str] = Form(""),
    access_token: Optional[str] = Form(""),
    publish_mode: str = Form("automatic"),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    from app.services.security_crypto import encrypt_secret
    _require_publish_origin(request)
    try:
        name, platform, target_id = validate_target_fields(name, platform, target_id, publish_mode)
        token = _validated_publish_token(access_token)
        pt = PublishTarget(name=name, platform=platform, target_id=target_id,
                           access_token=encrypt_secret(token) if token else None,
                           extra_config=json.dumps({"publish_mode": publish_mode}), is_active=True)
        db.add(pt)
        db.commit()
        return _publish_redirect("publish_notice", "Đã lưu cấu hình kênh. Kết nối chưa được xác minh bằng lần đăng thực tế.")
    except ValueError as exc:
        db.rollback()
        return _publish_redirect("publish_error", str(exc))
    except SQLAlchemyError:
        db.rollback()
        return _publish_redirect("publish_error", "Không lưu được kênh. Cấu hình cũ được giữ nguyên; vui lòng thử lại.")


def _publish_redirect(key, value):
    return RedirectResponse(url="/settings/ai?" + urlencode({key: value}) + "#publish-channels", status_code=303)


def _require_publish_origin(request):
    origin = request.headers.get("origin")
    if origin:
        try:
            parsed = urlsplit(origin)
            valid = parsed.scheme == request.url.scheme and parsed.netloc.lower() == request.url.netloc.lower()
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(status_code=403, detail="Yêu cầu phải được gửi từ trang iNew hiện tại.")


def _validated_publish_token(value):
    from app.services.platform_uploads import parse_access_token
    token = (value or "").strip()
    if len(token) > 32768:
        raise ValueError("Thông tin cấp quyền quá dài.")
    parse_access_token(token)
    return token


def _publish_identity_locked(db, target_id):
    from app.models import PublishLog
    if db.query(PublishLog.id).filter_by(publish_target_id=target_id).first():
        return True
    key = AppSetting.key
    markers = db.query(AppSetting.key, AppSetting.value).filter(
        key.endswith(f":{target_id}", autoescape=True),
        key.startswith("publish_upload_lock:", autoescape=True)
        | key.startswith("auto_publish_dispatch:", autoescape=True)
        | key.startswith("auto_publish_claim:", autoescape=True),
    ).all()
    for marker_key, value in markers:
        if not marker_key.startswith("auto_publish_claim:"):
            return True
        # Match the automatic worker's lease lifetime; an expired claim alone
        # does not prevent editing a channel that has never been dispatched.
        from app.services.auto_publish_service import _CLAIM_STALE_AFTER
        try:
            parsed = json.loads(value or "")
            stamp = datetime.fromisoformat(parsed["claimed_at"])
        except (TypeError, ValueError, KeyError):
            try:
                stamp = datetime.fromisoformat(value)
            except (TypeError, ValueError):
                continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - stamp < _CLAIM_STALE_AFTER:
            return True
    return False


@router.post("/settings/publish-targets/{target_id}/update")
def publish_target_update(request: Request, target_id: int, name: str = Form(...),
                          platform: str = Form(...), target_id_value: Optional[str] = Form(None, alias="target_id"),
                          access_token: Optional[str] = Form(""), publish_mode: str = Form("automatic"),
                          clear_token: bool = Form(False), user: User = Depends(require_admin),
                          db: Session = Depends(get_db)):
    from app.services.security_crypto import encrypt_secret
    from app.services.publish_platforms import target_options
    _require_publish_origin(request)
    pt = db.query(PublishTarget).filter_by(id=target_id).first()
    if pt is None or target_options(pt).get("archived"):
        return _publish_redirect("publish_error", "Kênh không còn trong danh sách.")
    try:
        name, platform, channel_id = validate_target_fields(name, platform, target_id_value, publish_mode)
        token = "" if clear_token else _validated_publish_token(access_token)
        from app.models import PublishLog
        options = target_options(pt)
        identity_locked = _publish_identity_locked(db, pt.id)
        platform_changed = platform != (pt.platform or "").strip().lower()
        if platform_changed or channel_id != (pt.target_id or "").strip():
            if identity_locked:
                raise ValueError("Kênh đã có lịch sử hoặc lượt xuất bản đang được giữ chỗ. Hãy tạo kênh mới để đổi nền tảng hoặc ID kênh.")
        if platform_changed:
            if pt.access_token and not token and not clear_token:
                raise ValueError("Khi đổi nền tảng, cần nhập token mới hoặc chọn xóa token cũ để tránh dùng nhầm quyền truy cập.")
            options.pop("identity_open_id", None)
        elif platform == "douyin" and not channel_id:
            from app.services.platform_uploads import parse_access_token
            from app.services.security_crypto import decrypt_secret
            try:
                _, old_options = parse_access_token(decrypt_secret(pt.access_token) if pt.access_token else "")
            except ValueError:
                old_options = {}
            _, new_options = parse_access_token(token)
            anchor = options.get("identity_open_id")
            old_open_id = anchor or old_options.get("open_id")
            new_open_id = new_options.get("open_id")
            if isinstance(old_open_id, str) and old_open_id:
                if (identity_locked or anchor) and new_open_id and old_open_id != new_open_id:
                    raise ValueError("Kênh Douyin đã có lịch sử hoặc lượt xuất bản đang được giữ chỗ. Hãy tạo kênh mới để đổi Open ID.")
                if identity_locked:
                    # Preserve the known identity when credentials are cleared;
                    # this is separate from both the token and target_id.
                    options["identity_open_id"] = old_open_id
        pt.name, pt.platform, pt.target_id = name, platform, channel_id
        if clear_token:
            pt.access_token = None
        elif token:
            pt.access_token = encrypt_secret(token)
        options["publish_mode"] = publish_mode
        pt.extra_config = json.dumps(options)
        # A new configuration can retry old manual preparation. Preserve all
        # uncertain dispatch markers, since a remote upload may have happened.
        manual_posts = [row[0] for row in db.query(PublishLog.raw_post_id).filter_by(publish_target_id=pt.id, status="manual_ready").all()]
        for post_id in set(manual_posts):
            db.query(AppSetting).filter_by(key=f"auto_publish_attempts:{post_id}:{pt.id}").delete(synchronize_session=False)
        db.commit()
        return _publish_redirect("publish_notice", "Đã cập nhật kênh. Quyền đăng sẽ được kiểm tra khi gửi tới nền tảng.")
    except ValueError as exc:
        db.rollback()
        return _publish_redirect("publish_error", str(exc))
    except SQLAlchemyError:
        db.rollback()
        return _publish_redirect("publish_error", "Không lưu được kênh. Cấu hình cũ được giữ nguyên; vui lòng thử lại.")


@router.post("/settings/publish-targets/{target_id}/delete")
def publish_target_delete(request: Request, target_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from app.services.integrity_migration import archive_publish_target
    _require_publish_origin(request)
    pt = db.query(PublishTarget).filter_by(id=target_id).first()
    if pt is None:
        return _publish_redirect("publish_error", "Kênh không còn tồn tại.")
    try:
        archive_publish_target(db, pt)
        db.commit()
        return _publish_redirect("publish_notice", "Đã lưu trữ kênh và gỡ khỏi danh sách đăng. Lịch sử xuất bản được giữ nguyên.")
    except SQLAlchemyError:
        db.rollback()
        return _publish_redirect("publish_error", "Chưa gỡ được kênh. Vui lòng thử lại.")


@router.post("/settings/publish-targets/{target_id}/toggle")
def publish_target_toggle(request: Request, target_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from app.services.publish_platforms import target_options
    _require_publish_origin(request)
    pt = db.query(PublishTarget).filter_by(id=target_id).first()
    if pt is None or target_options(pt).get("archived"):
        return _publish_redirect("publish_error", "Kênh không còn trong danh sách.")
    try:
        pt.is_active = not pt.is_active
        db.commit()
        return _publish_redirect("publish_notice", "Đã cập nhật trạng thái bật/tắt kênh.")
    except SQLAlchemyError:
        db.rollback()
        return _publish_redirect("publish_error", "Không đổi được trạng thái kênh. Vui lòng thử lại.")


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
        "custom": []
    }
    body = await _extract_request_payload(req)
    provider = (body.get("provider") or req.query_params.get("provider") or "").strip().lower()
    base_url = (body.get("base_url") or body.get("baseUrl") or body.get("url") or req.query_params.get("base_url") or "").strip().rstrip("/")
    api_key = (body.get("api_key") or body.get("key") or req.query_params.get("api_key") or "").strip()

    from app.services.ai_model_catalog import DEFAULT_MODEL_BASES, ModelDiscoveryError, fetch_model_ids

    # Without credentials this is explicitly a reference catalog, not key access.
    if not base_url and not api_key and provider != "ollama":
        models = all_models.get(provider, [])
        message = "Danh sách tham khảo; nhập API Key để lấy model thực tế của tài khoản." if models else "Nhập Base URL và API Key để tải model của hãng AI; cũng có thể nhập model ID trực tiếp."
        return {"ok": bool(models), "success": bool(models), "models": models,
                "all": all_models, "source": "catalog", "message": message}

    endpoint = base_url or DEFAULT_MODEL_BASES.get(provider, "")
    if not endpoint:
        message = "Vui lòng nhập Base URL của hãng AI."
        return {"ok": False, "success": False, "models": [], "all": all_models,
                "source": "live_error", "message": message, "error": message}
    try:
        models = await fetch_model_ids(provider, endpoint, api_key)
        return {"ok": True, "success": True, "models": models, "all": all_models,
                "source": "live_url", "message": f"Đã lấy {len(models)} model từ hãng AI."}
    except (ModelDiscoveryError, ValueError) as exc:
        message = str(exc)
        return {"ok": False, "success": False, "models": [], "all": all_models,
                "source": "live_error", "message": message, "error": message,
                "status_code": getattr(exc, "status_code", None)}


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

    if (base_url or provider in {"custom", "local"}) and (not model or model.lower() in {"default", "custom-model"}):
        message = "Cần chọn hoặc nhập model ID của hãng AI trước khi kiểm tra."
        return {"ok": False, "success": False, "error": message, "message": message}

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
            max_tokens=1024,
            temperature=1.0,
            retry_on_rate_limit=False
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
            max_tokens=1024,
            temperature=1.0,
            retry_on_rate_limit=False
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
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    total_sources = db.query(SourceChannel).filter(SourceChannel.source_type == "telegram").count()
    linked_sources = db.query(SourceChannel).filter(
        SourceChannel.source_type == "telegram",
        SourceChannel.is_active == True
    ).count()
    error_sources = [
        {
            "title": source.title,
            "url": source.url or "",
            "error_count": int(source.error_count or 0),
            "last_fetched_at": source.last_fetched_at,
        }
        for source in db.query(SourceChannel).filter(
            SourceChannel.source_type == "telegram",
            SourceChannel.is_active.is_(True),
            SourceChannel.is_deleted.is_(False),
            SourceChannel.error_count > 0,
        ).order_by(SourceChannel.error_count.desc(), SourceChannel.title.asc()).all()
    ]

    from app.services.telegram_ingestion import ingestion_service
    from app.telegram_login import get_login_status
    login_status = get_login_status()
    is_conn = ingestion_service.is_connected()
    st = "running" if is_conn else (
        "not_configured" if not settings.TELEGRAM_API_ID or not settings.TELEGRAM_API_HASH
        else "error" if ingestion_service.last_error else "not_authorized"
    )

    status = {
        "state": st,
        "connected": is_conn,
        "authorized": is_conn,
        "last_event_at": ingestion_service.last_event_at,
        "last_catchup_at": ingestion_service.last_catchup_at,
        "last_sync_summary": ingestion_service.last_sync_summary,
    }

    return templates.TemplateResponse("telegram_settings.html", {
        "request": request,
        "current_user": user,
        "status": status,
        "api_id": settings.TELEGRAM_API_ID or "",
        "api_configured": bool(settings.TELEGRAM_API_ID and settings.TELEGRAM_API_HASH),
        "default_phone": login_status["phone"] or settings.TELEGRAM_PHONE or "",
        "total_sources": total_sources,
        "linked_sources": linked_sources,
        "public_base_url": settings.PUBLIC_BASE_URL or "",
        "web_run": None,
        "web_run_at": None,
        "code_sent": login_status["code_sent"],
        "need_password": login_status["need_password"],
        "error_sources": error_sources,
    })


@router.post("/settings/telegram/api")
async def settings_telegram_api_save(
    api_id: str = Form(...),
    api_hash: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    api_id, api_hash = api_id.strip(), api_hash.strip()
    if not api_id.isdigit() or int(api_id) <= 0 or not api_hash:
        raise HTTPException(400, "API ID phải là số nguyên dương và API Hash không được trống")
    for key, val in [("telegram_api_id", api_id.strip()), ("telegram_api_hash", api_hash.strip())]:
        row = db.query(AppSetting).filter_by(key=key).first()
        if not row:
            db.add(AppSetting(key=key, value=val))
        else:
            row.value = val
    db.commit()
    settings.TELEGRAM_API_ID = api_id.strip()
    settings.TELEGRAM_API_HASH = api_hash.strip()
    from app.telegram_login import cancel_login
    from app.services.telegram_ingestion import ingestion_service
    await cancel_login()
    connected = await ingestion_service.restart()
    message = "Đã lưu cấu hình API Telegram. " + (
        "Bộ thu thập đã kết nối lại." if connected else "Hãy đăng nhập hoặc kiểm tra kết nối bộ thu thập."
    )
    return RedirectResponse(url="/settings/telegram?" + urlencode({"ok": message}), status_code=303)


@router.post("/settings/telegram/bot")
async def settings_telegram_bot_save(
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
    if public_base_url:
        settings.PUBLIC_BASE_URL = public_base_url.strip()
    from app.main import restart_bot
    from urllib.parse import urlencode
    result = await restart_bot()
    feedback = {"ok": "Đã lưu cấu hình và khởi động Bot."} if result.get("ok") else {"err": "Đã lưu cấu hình. " + result.get("error", "Bot chưa hoạt động.")}
    return RedirectResponse(url="/settings/telegram?" + urlencode(feedback), status_code=303)


@router.post("/settings/telegram/send-code")
async def settings_telegram_send_code(phone: str = Form(...), user: User = Depends(require_admin)):
    api_id = settings.TELEGRAM_API_ID or ""
    api_hash = settings.TELEGRAM_API_HASH or ""
    if not api_id or not api_hash:
        return RedirectResponse(url="/settings/telegram?err=Ch%C6%B0a+c%E1%BA%A5u+h%C3%ACnh+API+ID+v%C3%A0+Hash", status_code=303)
    res = await send_code_request(phone, api_id, api_hash)
    if not res.get("ok"):
        return RedirectResponse(url="/settings/telegram?" + urlencode({"err": res.get("error", "Lỗi gửi mã")}), status_code=303)
    message = "Phiên Telegram đã đăng nhập; đã yêu cầu kết nối bộ thu thập." if res.get("already_authorized") else "Đã gửi mã Telegram. Hãy nhập mã xác nhận bên dưới."
    return RedirectResponse(url="/settings/telegram?" + urlencode({"ok": message}), status_code=303)


@router.post("/settings/telegram/verify")
async def settings_telegram_verify(code: str = Form(""), password: Optional[str] = Form(None), user: User = Depends(require_admin)):
    res = await verify_login_code(code, password)
    if not res.get("ok"):
        return RedirectResponse(url="/settings/telegram?" + urlencode({"err": res.get("error", "Đăng nhập thất bại")}), status_code=303)
    message = "Đã đăng nhập Telegram. " + (
        "Bộ thu thập đã kết nối." if res.get("ingestion_started") else "Chưa kết nối bộ thu thập; hãy kiểm tra cấu hình và kết nối."
    )
    return RedirectResponse(url="/settings/telegram?" + urlencode({"ok": message}), status_code=303)


@router.post("/settings/telegram/sync")
async def settings_telegram_sync(user: User = Depends(require_admin)):
    from app.services.telegram_ingestion import ingestion_service
    if await ingestion_service.start(catch_up=False):
        result = await ingestion_service.catch_up_missed_messages(settings.TELEGRAM_CATCHUP_MAX_PER_CHANNEL)
        message = f"Đã quét bù {result['channels']} kênh; thêm {result['new_posts']} tin, {result['failed']} kênh lỗi."
        return RedirectResponse(url="/settings/telegram?" + urlencode({"ok" if result['ok'] else "err": message}), status_code=303)
    from app.services.telegram_web_collector import sync_public_channels
    result = await sync_public_channels()
    failed = int(result.get("failed_channels", 0))
    message = f"Đã quét {result.get('total_channels', 0)} kênh công khai; thêm {result.get('new_posts', 0)} tin, {failed} kênh lỗi."
    return RedirectResponse(url="/settings/telegram?" + urlencode({"err" if failed else "ok": message}), status_code=303)


# 3. System Settings & LAN Bridge
@router.get("/settings/system")
@router.get("/system/settings")
def system_settings_view(
    request: Request,
    msg: Optional[str] = None,
    user: User = Depends(require_admin)
):
    from app.services.desktop import saved_allow_lan, can_restart
    allow_lan = saved_allow_lan()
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
        "can_restart": can_restart(),
        "system_error": request.query_params.get("err", ""),
        "upd": upd,
    })


@router.post("/settings/system/lan")
def settings_system_lan(allow_lan: str = Form("off"), user: User = Depends(require_admin)):
    enable = (allow_lan.lower() in ("on", "true", "1"))
    try:
        set_allow_lan(enable)
    except OSError:
        return RedirectResponse(url="/settings/system?" + urlencode({"err": "Chưa lưu được cài đặt mạng; hãy kiểm tra quyền ghi thư mục dữ liệu."}), status_code=303)
    return RedirectResponse(url="/settings/system?msg=lan", status_code=303)


@router.post("/settings/system/check-update")
async def settings_system_check_update(user: User = Depends(require_admin)):
    await check_for_updates(force=True)
    return RedirectResponse(url="/settings/system?msg=checked", status_code=303)


@router.post("/settings/system/restart")
def settings_system_restart(user: User = Depends(require_admin)):
    try:
        request_restart()
    except (OSError, RuntimeError) as error:
        return RedirectResponse(url="/settings/system?" + urlencode({"err": str(error)}), status_code=303)
    return RedirectResponse(url="/settings/system?msg=restart_requested", status_code=303)
