import os
import re
import json
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone
import httpx
from sqlalchemy.orm import Session

from app.models import AppSetting
from app.services.security_crypto import encrypt_secret, decrypt_secret

logger = logging.getLogger("ak_news.flow_service")

FLOW_SETTING_KEY = "flow_config"
KIRA_BASE = "https://kiraai.vn/api/v1"
XKIRO_BASE = "https://api.xkiro.com/v1"
GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta"

DEFAULT_FLOW_CONFIG: Dict[str, Any] = {
    "auth_mode": "cookie",
    "flow_cookie": "",
    "flow_token": "",
    "flow_api_key": "",
    "kira_api_key": "",
    "kira_model": "hy-image-v3.5-free",
    "xkiro_api_key": "",
    "xkiro_model": "sensenova/sensenova-u1.5-lite",
    "default_engine": "flow",
    "flow_model": "GEM_PIX_2",
    "remove_watermark": True,
    "accounts": []
}


def get_flow_config(db: Session) -> Dict[str, Any]:
    """Lấy cấu hình Flow và các nền tảng tạo ảnh từ app_settings."""
    row = db.query(AppSetting).filter_by(key=FLOW_SETTING_KEY).first()
    cfg = dict(DEFAULT_FLOW_CONFIG)
    if row and row.value:
        try:
            saved = json.loads(row.value)
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception as e:
            logger.warning(f"Failed to parse flow_config: {e}")
    
    # Nếu chưa có tài khoản nào, thử tự động nạp từ D:\\AI Video Studio
    if not cfg.get("accounts") and not cfg.get("flow_cookie") and not cfg.get("kira_api_key"):
        avs_data = sync_from_ai_video_studio(save_to_db=False)
        if avs_data:
            cfg.update({k: v for k, v in avs_data.items() if v})
    return cfg


def save_flow_config(db: Session, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Lưu cấu hình Flow và các nền tảng tạo ảnh."""
    row = db.query(AppSetting).filter_by(key=FLOW_SETTING_KEY).first()
    if not row:
        row = AppSetting(key=FLOW_SETTING_KEY, value=json.dumps(new_cfg, ensure_ascii=False))
        db.add(row)
    else:
        row.value = json.dumps(new_cfg, ensure_ascii=False)
        row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return new_cfg


def sync_from_ai_video_studio(save_to_db: bool = False, db: Optional[Session] = None) -> Dict[str, Any]:
    """
    Tự động dò tìm và đồng bộ cấu hình tài khoản từ D:\\AI Video Studio
    (AppData/Roaming/AI Video Studio/flow-accounts.json & nova-settings.json).
    """
    res: Dict[str, Any] = {
        "accounts": [],
        "flow_cookie": "",
        "flow_api_key": "",
        "kira_api_key": "",
        "xkiro_api_key": "",
    }
    appdata = os.environ.get("APPDATA", "")
    avs_dir = os.path.join(appdata, "AI Video Studio")
    if not os.path.exists(avs_dir):
        return res

    # 1. Đọc flow-accounts.json
    acc_path = os.path.join(avs_dir, "flow-accounts.json")
    if os.path.exists(acc_path):
        try:
            with open(acc_path, "r", encoding="utf-8", errors="ignore") as fp:
                data = json.load(fp)
                raw_accs = data.get("accounts", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                for idx, a in enumerate(raw_accs):
                    cookie_val = a.get("cookie") or a.get("cookies") or ""
                    token_val = a.get("token") or ""
                    email_val = a.get("email") or a.get("label") or f"Flow Account {idx+1}"
                    tier_val = a.get("tier") or "PAYGATE_TIER_PRO"
                    credits_val = a.get("credits") or 0
                    res["accounts"].append({
                        "id": a.get("id") or (idx + 1),
                        "email": email_val,
                        "tier": tier_val,
                        "credits": credits_val,
                        "cookie": cookie_val,
                        "token": token_val,
                        "is_active": a.get("is_active", True)
                    })
                    if not res["flow_cookie"] and cookie_val:
                        res["flow_cookie"] = cookie_val
        except Exception as e:
            logger.warning(f"Error reading flow-accounts.json: {e}")

    # 2. Đọc nova-settings.json
    set_path = os.path.join(avs_dir, "nova-settings.json")
    if os.path.exists(set_path):
        try:
            with open(set_path, "r", encoding="utf-8", errors="ignore") as fp:
                s_data = json.load(fp)
                if s_data.get("api_kira_key"):
                    res["kira_api_key"] = s_data["api_kira_key"].strip()
                if s_data.get("api_xkiro_key"):
                    res["xkiro_api_key"] = s_data["api_xkiro_key"].strip()
                if s_data.get("flowApiKey"):
                    res["flow_api_key"] = s_data["flowApiKey"].strip()
        except Exception as e:
            logger.warning(f"Error reading nova-settings.json: {e}")

    if save_to_db and db:
        cur = get_flow_config(db)
        cur.update({k: v for k, v in res.items() if v})
        save_flow_config(db, cur)

    return res


async def test_kira_key(key: str, model: str = "hy-image-v3.5-free") -> Dict[str, Any]:
    """Test API Key Kira AI (kiraai.vn)."""
    clean_k = re.sub(r"^kira[_-]", "kira_", key.strip(), flags=re.I)
    if not clean_k:
        return {"ok": False, "error": "Vui lòng nhập API Key Kira (bắt đầu bằng Kira_)"}
    
    headers = {"Authorization": f"Bearer {clean_k}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{KIRA_BASE}/models", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("id") for m in data.get("data", []) if m.get("id")]
                return {
                    "ok": True,
                    "message": f"Kết nối Kira AI thành công! Tìm thấy {len(models)} models.",
                    "models": models[:10]
                }
            elif resp.status_code in (401, 403):
                return {"ok": False, "error": f"Key không hợp lệ hoặc đã hết hạn (HTTP {resp.status_code})"}
            else:
                return {"ok": False, "error": f"Lỗi từ Kira AI: HTTP {resp.status_code} - {resp.text[:120]}"}
    except Exception as e:
        return {"ok": False, "error": f"Lỗi kết nối tới Kira AI: {e}"}


async def test_xkiro_key(key: str) -> Dict[str, Any]:
    """Test API Key xKiro (api.xkiro.com)."""
    clean_k = key.strip()
    if not clean_k:
        return {"ok": False, "error": "Vui lòng nhập API Key xKiro (bắt đầu bằng sk-xt-)"}
    
    headers = {"Authorization": f"Bearer {clean_k}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{XKIRO_BASE}/models?modality=image", headers=headers)
            if resp.status_code in (200, 201):
                data = resp.json()
                models = [m.get("id") for m in data.get("data", []) if m.get("id")]
                return {
                    "ok": True,
                    "message": f"Kết nối xKiro thành công! Tìm thấy {len(models)} models tạo ảnh.",
                    "models": models[:10]
                }
            elif resp.status_code in (401, 403):
                return {"ok": False, "error": f"Key xKiro không hợp lệ (HTTP {resp.status_code})"}
            else:
                return {"ok": False, "error": f"Lỗi từ xKiro: HTTP {resp.status_code} - {resp.text[:120]}"}
    except Exception as e:
        return {"ok": False, "error": f"Lỗi kết nối tới xKiro: {e}"}


async def test_flow_key(key: str) -> Dict[str, Any]:
    """Test API Key Google AI Studio Flow."""
    clean_k = key.strip()
    if not clean_k:
        return {"ok": False, "error": "Vui lòng nhập API Key Google AI Studio"}
    
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{GEMINI_ROOT}/models?key={clean_k}")
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("name", "").replace("models/", "") for m in data.get("models", [])]
                img_models = [m for m in models if "image" in m or "banana" in m or "imagen" in m]
                return {
                    "ok": True,
                    "message": f"Kết nối Google AI Studio thành công! Có {len(models)} model ({len(img_models)} model ảnh).",
                    "models": img_models or models[:5]
                }
            else:
                return {"ok": False, "error": f"Key không hợp lệ: HTTP {resp.status_code}"}
    except Exception as e:
        return {"ok": False, "error": f"Lỗi kết nối tới Google API: {e}"}
