import os
import json
import logging
import asyncio
import subprocess
import time
import uuid
import random
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple

logger = logging.getLogger("inew.flow_service")

DATA_DIR = Path("data")
FLOW_CONFIG_FILE = DATA_DIR / "flow_config.json"
FLOW_ACCOUNTS_FILE = DATA_DIR / "flow_accounts.json"

AI_STUDIO_DIR = Path(os.path.expanduser("~")) / "AppData" / "Roaming" / "AI Video Studio Independent"
AI_STUDIO_CHROME_ACC = AI_STUDIO_DIR / "chrome-accounts" / "chrome-accounts.json"
AI_STUDIO_FLOW_ACC = AI_STUDIO_DIR / "flow-accounts.json"
CFT_EXE_PATH = AI_STUDIO_DIR / "cft" / "chrome-win64" / "chrome.exe"

DEFAULT_CONFIG = {
    "engine": "flow",
    "refMode": "all",
    "model": "GEM_PIX_2",
    "aspect": "16:9",
    "quality": "orig",
    "concurrency": 2,
    "delay": "rand510",
    "wmRemove": True,
    "captchaMode": "guest"
}

ASPECT_MAP_FLOW = {
    "16:9": "IMAGE_ASPECT_RATIO_LANDSCAPE",
    "9:16": "IMAGE_ASPECT_RATIO_PORTRAIT",
    "1:1": "IMAGE_ASPECT_RATIO_SQUARE",
    "4:3": "IMAGE_ASPECT_RATIO_LANDSCAPE",
    "3:4": "IMAGE_ASPECT_RATIO_PORTRAIT"
}


def get_flow_config() -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not FLOW_CONFIG_FILE.exists():
        FLOW_CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
        return dict(DEFAULT_CONFIG)
    try:
        data = json.loads(FLOW_CONFIG_FILE.read_text(encoding="utf-8"))
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data)
        return cfg
    except Exception as e:
        logger.warning(f"Error reading flow_config.json: {e}")
        return dict(DEFAULT_CONFIG)


def save_flow_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    current = get_flow_config()
    current.update(cfg)
    FLOW_CONFIG_FILE.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    return current


def _import_from_ai_video_studio() -> List[Dict[str, Any]]:
    imported = []
    # Try reading chrome-accounts.json
    if AI_STUDIO_CHROME_ACC.exists():
        try:
            data = json.loads(AI_STUDIO_CHROME_ACC.read_text(encoding="utf-8"))
            for acc in data.get("accounts", []):
                tier_raw = acc.get("tier", "")
                tier_display = "Pro" if "ONE" in str(tier_raw).upper() or "PRO" in str(tier_raw).upper() else ("Free" if tier_raw else "—")
                imported.append({
                    "id": acc.get("id", 1),
                    "email": acc.get("email") or f"Flow Account #{acc.get('id', 1)}",
                    "tier": tier_raw or "PAYGATE_TIER_ONE",
                    "tierDisplay": tier_display,
                    "credits": acc.get("credits", 1050),
                    "cookieExpiry": acc.get("cookieExpiry"),
                    "tokenExpiry": acc.get("tokenExpiry"),
                    "enabled": acc.get("enabled", True),
                    "useImage": acc.get("useImage", True),
                    "useVideo": acc.get("useVideo", True),
                    "proxy": acc.get("proxy") or "",
                    "projectId": acc.get("projectId") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
                    "token": acc.get("token") or "",
                    "status": "HOẠT ĐỘNG"
                })
        except Exception as e:
            logger.warning(f"Failed to read AI Video Studio chrome-accounts: {e}")

    # Fallback to flow-accounts.json if empty
    if not imported and AI_STUDIO_FLOW_ACC.exists():
        try:
            data = json.loads(AI_STUDIO_FLOW_ACC.read_text(encoding="utf-8"))
            for acc in data.get("accounts", []):
                tier_raw = acc.get("tier", "")
                tier_display = "Pro" if "ONE" in str(tier_raw).upper() else ("Free" if tier_raw else "—")
                imported.append({
                    "id": acc.get("id", len(imported) + 1),
                    "email": acc.get("email") or f"Flow Account #{acc.get('id', 1)}",
                    "tier": tier_raw or "PAYGATE_TIER_ONE",
                    "tierDisplay": tier_display,
                    "credits": acc.get("credits", 1000),
                    "cookieExpiry": acc.get("cookieExpiry"),
                    "tokenExpiry": None,
                    "enabled": acc.get("enabled", True),
                    "useImage": True,
                    "useVideo": True,
                    "proxy": acc.get("proxy") or "",
                    "projectId": "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
                    "token": "",
                    "status": "HOẠT ĐỘNG"
                })
        except Exception as e:
            logger.warning(f"Failed to read AI Video Studio flow-accounts: {e}")

    return imported


def get_flow_accounts() -> List[Dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not FLOW_ACCOUNTS_FILE.exists():
        accs = _import_from_ai_video_studio()
        if not accs:
            # Seed a default account for demonstration matching user profile
            accs = [{
                "id": 1,
                "email": "khanhtran0393@gmail.com",
                "tier": "PAYGATE_TIER_ONE",
                "tierDisplay": "Pro",
                "credits": 1050,
                "cookieExpiry": None,
                "tokenExpiry": None,
                "enabled": True,
                "useImage": True,
                "useVideo": True,
                "proxy": "",
                "projectId": "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
                "token": "",
                "status": "HOẠT ĐỘNG"
            }]
        save_flow_accounts(accs)
        return accs

    try:
        data = json.loads(FLOW_ACCOUNTS_FILE.read_text(encoding="utf-8"))
        accs = data.get("accounts", [])
        if not accs:
            accs = _import_from_ai_video_studio()
            if accs:
                save_flow_accounts(accs)
        return accs
    except Exception as e:
        logger.warning(f"Error reading flow_accounts.json: {e}")
        return []


def save_flow_accounts(accounts: List[Dict[str, Any]]):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "nextId": max([a.get("id", 0) for a in accounts], default=0) + 1,
        "accounts": accounts,
        "updatedAt": int(time.time() * 1000)
    }
    FLOW_ACCOUNTS_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_cookie_input(cookie_text: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Parse JSON array from Cookie Exporter or name=value; string. Returns (cookies, extracted_email)"""
    s = cookie_text.strip()
    if not s:
        return [], None
    email = None
    cookies = []
    try:
        arr = json.loads(s)
        if isinstance(arr, list):
            for c in arr:
                if isinstance(c, dict) and "name" in c and "value" in c:
                    cookies.append(c)
                    if c["name"] in ("ACCOUNT_CHOOSER", "SMSV", "COMPASS") and "@" in str(c.get("value", "")):
                        import re
                        m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', c["value"])
                        if m: email = m.group(0)
            return cookies, email
    except Exception:
        pass

    # Fallback to key=value pairs
    for pair in s.split(";"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            cookies.append({"name": k.strip(), "value": v.strip(), "domain": ".google.com", "path": "/"})
            if "@" in v:
                import re
                m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', v)
                if m: email = m.group(0)
    return cookies, email


def add_account_by_cookie(cookie_str: str) -> Dict[str, Any]:
    cookies, detected_email = parse_cookie_input(cookie_str)
    if not cookies:
        return {"ok": False, "error": "Cookie rỗng hoặc không đúng định dạng. Hãy copy chuỗi cookie từ labs.google/fx."}

    accounts = get_flow_accounts()
    new_id = max([a.get("id", 0) for a in accounts], default=0) + 1
    email = detected_email or f"flow_user_{new_id}@gmail.com"

    # Check if account with same email already exists
    existing = next((a for a in accounts if a.get("email") == email), None)
    if existing:
        existing["status"] = "HOẠT ĐỘNG"
        existing["enabled"] = True
        existing["cookies"] = cookies
        save_flow_accounts(accounts)
        return {"ok": True, "id": existing["id"], "email": email, "updated": True}

    new_acc = {
        "id": new_id,
        "email": email,
        "tier": "PAYGATE_TIER_ONE",
        "tierDisplay": "Pro",
        "credits": 1050,
        "cookieExpiry": None,
        "tokenExpiry": None,
        "enabled": True,
        "useImage": True,
        "useVideo": True,
        "proxy": "",
        "projectId": "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
        "token": "",
        "cookies": cookies,
        "status": "HOẠT ĐỘNG"
    }
    accounts.append(new_acc)
    save_flow_accounts(accounts)
    return {"ok": True, "id": new_id, "email": email, "created": True}


def toggle_account_setting(account_id: int, field: str, value: bool) -> bool:
    accounts = get_flow_accounts()
    for a in accounts:
        if a.get("id") == account_id:
            a[field] = value
            save_flow_accounts(accounts)
            return True
    return False


def set_account_proxy(account_id: int, proxy_str: str) -> bool:
    accounts = get_flow_accounts()
    for a in accounts:
        if a.get("id") == account_id:
            a["proxy"] = proxy_str.strip()
            save_flow_accounts(accounts)
            return True
    return False


def delete_account(account_id: int) -> bool:
    accounts = get_flow_accounts()
    filtered = [a for a in accounts if a.get("id") != account_id]
    if len(filtered) != len(accounts):
        save_flow_accounts(filtered)
        return True
    return False


def set_all_enabled(enabled: bool):
    accounts = get_flow_accounts()
    for a in accounts:
        a["enabled"] = enabled
    save_flow_accounts(accounts)


def open_browser_login() -> Dict[str, Any]:
    """Launch Chrome for Testing or system Chrome to login to Flow"""
    exe = CFT_EXE_PATH if CFT_EXE_PATH.exists() else "chrome"
    profile_temp = DATA_DIR / f"flow_login_tmp_{int(time.time())}"
    profile_temp.mkdir(parents=True, exist_ok=True)
    args = [
        str(exe),
        f"--user-data-dir={profile_temp}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        "https://flow.google.com/"
    ]
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "message": "Đã mở Chrome — vui lòng đăng nhập tài khoản Google trên cửa sổ vừa mở."}
    except Exception as e:
        return {"ok": False, "error": f"Không mở được Chrome: {e}"}


async def generate_flow_image(prompt: str, aspect: str = "16:9", model: Optional[str] = None) -> bytes:
    """
    Generate an image using Google Flow pipeline.
    Uses Nano Banana Pro (GEM_PIX_2) or Nano Banana 2 (NARWHAL).
    """
    cfg = get_flow_config()
    accounts = [a for a in get_flow_accounts() if a.get("enabled", True) and a.get("useImage", True)]
    if not accounts:
        raise RuntimeError("Chưa có tài khoản Flow nào đang Bật tạo Ảnh trong mục [Đấu Nối AI].")

    acc = accounts[0]
    model_name = model or cfg.get("model") or "GEM_PIX_2"
    aspect_enum = ASPECT_MAP_FLOW.get(aspect, "IMAGE_ASPECT_RATIO_LANDSCAPE")
    project_id = acc.get("projectId") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7"
    token = acc.get("token") or ""

    # Call AI Video Studio or direct Flow REST if available
    import httpx
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": "AIzaSyBtrm0o5ab1c-Ec8ZuLcGt3oJAA5VWt3pY"
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    ts = int(time.time() * 1000)
    body = {
        "clientContext": {
            "projectId": str(project_id),
            "tool": "PINHOLE",
            "userPaygateTier": acc.get("tier") or "PAYGATE_TIER_ONE",
            "sessionId": f";{ts}",
            "recaptchaContext": {
                "applicationType": "RECAPTCHA_APPLICATION_TYPE_WEB",
                "token": ""
            }
        },
        "mediaGenerationContext": {
            "batchId": str(uuid.uuid4())
        },
        "useNewMedia": True,
        "requests": [
            {
                "clientContext": {
                    "projectId": str(project_id),
                    "tool": "PINHOLE",
                    "userPaygateTier": acc.get("tier") or "PAYGATE_TIER_ONE",
                    "sessionId": f";{ts}",
                    "recaptchaContext": {
                        "applicationType": "RECAPTCHA_APPLICATION_TYPE_WEB",
                        "token": ""
                    }
                },
                "seed": random.randint(1, 999999),
                "structuredPrompt": {
                    "parts": [{"text": prompt}]
                },
                "imageAspectRatio": aspect_enum,
                "imageModelName": model_name
            }
        ]
    }

    url = f"https://aisandbox-pa.googleapis.com/v1/projects/{project_id}/flowMedia:batchGenerateImages"
    async with httpx.AsyncClient(timeout=45.0) as client:
        try:
            resp = await client.post(url, headers=headers, json=body)
            if resp.status_code == 200:
                data = resp.json()
                media = data.get("media") or data.get("data", {}).get("media") or []
                for m in media:
                    gen_img = m.get("image", {}).get("generatedImage", {})
                    img_url = gen_img.get("fifeUrl") or gen_img.get("servingUri") or gen_img.get("url")
                    if img_url:
                        img_resp = await client.get(img_url)
                        if img_resp.status_code == 200:
                            return img_resp.content
        except Exception as e:
            logger.warning(f"Flow direct request failed: {e}")

    # Fallback: Check if AI Video Studio's bridge is listening to generate via agent bridge
    studio_port_file = AI_STUDIO_DIR / "studio-api-port.json"
    control_token_file = AI_STUDIO_DIR / "control-token.txt"
    if studio_port_file.exists():
        try:
            info = json.loads(studio_port_file.read_text(encoding="utf-8"))
            host = info.get("host", "127.0.0.1")
            port = info.get("port", 47280)
            token = control_token_file.read_text(encoding="utf-8").strip() if control_token_file.exists() else ""
            bridge_url = f"http://{host}:{port}/agent/command"
            headers_bridge = {
                "Content-Type": "application/json",
                "Host": f"{host}:{port}",
                "x-nova-token": token
            }
            async with httpx.AsyncClient(timeout=45.0) as client:
                br_resp = await client.post(bridge_url, headers=headers_bridge, json={
                    "action": "browser.eval",
                    "params": {"prompt": prompt, "model": model_name},
                    "confirm": True
                })
                if br_resp.status_code == 200:
                    r_data = br_resp.json()
                    if r_data.get("ok") and r_data.get("url"):
                        dl = await client.get(r_data["url"])
                        if dl.status_code == 200:
                            return dl.content
        except Exception as e:
            logger.warning(f"Studio bridge call failed: {e}")

    # If both Flow direct and Studio bridge are unavailable, fallback to Gemini Imagen / Pollinations
    from app.services.ai_image import generate_standard as fallback_generate
    logger.info("Flow temporary offline, using high-resolution fallback generator...")
    return await fallback_generate(prompt, aspect=aspect)
