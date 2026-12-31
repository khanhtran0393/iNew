import os
import json
import logging
import asyncio
import subprocess
import threading
import time
import uuid
import random
import ctypes
import socket
import urllib.request
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
import httpx
from app.config import settings
from app.services.news_budget import BudgetExceeded, charge_media, require_media

logger = logging.getLogger("inew.flow_service")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = settings.data_dir.resolve()
FLOW_CONFIG_FILE = DATA_DIR / "flow_config.json"
FLOW_ACCOUNTS_FILE = DATA_DIR / "flow_accounts.json"


ROOT_DATA_DIR = DATA_DIR
FLOW_PROFILES_DIR = ROOT_DATA_DIR / "flow_browser_profile"

AI_STUDIO_DIR = Path(os.path.expanduser("~")) / "AppData" / "Roaming" / "AI Video Studio Independent"
AI_STUDIO_CHROME_ACC = AI_STUDIO_DIR / "chrome-accounts" / "chrome-accounts.json"
AI_STUDIO_FLOW_ACC = AI_STUDIO_DIR / "flow-accounts.json"
AI_STUDIO_CHROME_PROFILES = AI_STUDIO_DIR / "chrome-accounts"
CFT_EXE_PATH = AI_STUDIO_DIR / "cft" / "chrome-win64" / "chrome.exe"

DEFAULT_CONFIG = {
    "engine": "flow",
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

# Model key used by the Flow UI itself (captured live from the "Nano Banana 2.1"
# chip).  The old REST-style names are mapped onto the UI's internal codes.
MODEL_MAP_FLOW = {
    "GEM_PIX_2": "BELUGA",
    "GEM_PIX": "BELUGA",
    "NARWHAL": "NARWHAL",
    "IMAGEN_3": "BELUGA",
    "BELUGA": "BELUGA",
}


def _migrate_legacy_flow_file(target: Path) -> None:
    """Copy a legacy Flow JSON file once when the configured data root lacks it."""
    if target.exists():
        return
    project_root = BASE_DIR.parent.parent.parent.resolve()
    candidates = [
        BASE_DIR.parent / "data" / target.name,
        project_root / "source" / "app" / "data" / target.name,
        project_root / "data" / target.name,
    ]
    target_resolved = target.resolve()
    for source in candidates:
        try:
            if source.resolve() == target_resolved or not source.is_file():
                continue
            json.loads(source.read_text(encoding="utf-8"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            return
        except (OSError, ValueError):
            logger.warning("Could not migrate legacy Flow file %s", source.name)


def get_flow_config(db: Any = None) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_flow_file(FLOW_CONFIG_FILE)
    if not FLOW_CONFIG_FILE.exists():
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
    if not isinstance(cfg, dict):
        raise ValueError("Cấu hình Flow phải là một đối tượng JSON.")
    current = get_flow_config()
    current.update(cfg)
    content = json.dumps(current, indent=2, ensure_ascii=False)
    temporary = FLOW_CONFIG_FILE.with_name(f"{FLOW_CONFIG_FILE.name}.{uuid.uuid4().hex}.tmp")
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(FLOW_CONFIG_FILE)
    except OSError as e:
        logger.error("Failed to save Flow configuration: %s", type(e).__name__)
        raise RuntimeError("Không ghi được cấu hình Flow vào thư mục dữ liệu.") from e
    finally:
        temporary.unlink(missing_ok=True)
    return current


def _find_chrome_profile_dir(account_id: Any) -> str:
    """Locate the dedicated Chrome profile folder of an account (iNew or AI Video Studio)."""
    if account_id is None:
        return ""
    try:
        inew_acc = FLOW_PROFILES_DIR / ("acc-%s" % account_id)
        if inew_acc.is_dir():
            return str(inew_acc)
    except Exception:
        pass
    try:
        acc_dir = AI_STUDIO_CHROME_PROFILES / ("acc-%s" % account_id)
        if acc_dir.is_dir():
            return str(acc_dir)
    except Exception:
        pass
    try:
        for child in FLOW_PROFILES_DIR.glob("acc-*"):
            if child.is_dir():
                return str(child)
    except Exception:
        pass
    try:
        for child in AI_STUDIO_CHROME_PROFILES.glob("acc-*"):
            if child.is_dir():
                return str(child)
    except Exception:
        pass
    return ""


def _resolve_account_profile_dir(account: Dict[str, Any]) -> str:
    """Resolve the on-disk Chrome profile folder belonging to an account.

    A stored ``chromeProfile`` may point at a directory that no longer exists
    (data-root relocation, profile cleanup), so fall back to the canonical
    per-account profile folder resolved from the account id.
    """
    stored = str(account.get("chromeProfile") or "").strip()
    if stored:
        try:
            if Path(stored).is_dir():
                return stored
        except OSError:
            pass
    account_id = account.get("id")
    if account_id is not None:
        for base in (FLOW_PROFILES_DIR, AI_STUDIO_CHROME_PROFILES):
            try:
                candidate = base / ("acc-%s" % account_id)
                if candidate.is_dir():
                    return str(candidate)
            except OSError:
                continue
    return stored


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
                    "chromeProfile": _resolve_account_profile_dir(acc),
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
    _migrate_legacy_flow_file(FLOW_ACCOUNTS_FILE)
    if not FLOW_ACCOUNTS_FILE.exists():
        save_flow_accounts([])
        return []

    try:
        data = json.loads(FLOW_ACCOUNTS_FILE.read_text(encoding="utf-8"))
        accs = data.get("accounts", [])
        if not accs:
            return []
        return accs
    except Exception as e:
        logger.warning(f"Error reading flow_accounts.json: {e}")
        return []


def save_flow_accounts(accounts: List[Dict[str, Any]]):
    payload = {
        "nextId": max([a.get("id", 0) for a in accounts], default=0) + 1,
        "accounts": accounts,
        "updatedAt": int(time.time() * 1000)
    }
    content = json.dumps(payload, indent=2, ensure_ascii=False)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        FLOW_ACCOUNTS_FILE.write_text(content, encoding="utf-8")
    except OSError as e:
        logger.warning("Failed to write flow_accounts.json to configured data root: %s", e)


def parse_cookie_input(cookie_text: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Parse JSON array/dict from Cookie Exporter, Netscape format, cURL header, or name=value; string. Returns (cookies, extracted_email)"""
    import re
    import urllib.parse

    if cookie_text is None:
        return [], None

    email = None
    cookies = []
    email_re = re.compile(r'[\w\.-]+@[\w\.-]+\.[a-zA-Z]{2,}')

    # 0. Direct list / dict handling
    if isinstance(cookie_text, (list, dict)):
        arr = None
        if isinstance(cookie_text, list):
            arr = cookie_text
        elif isinstance(cookie_text, dict):
            if "cookies" in cookie_text and isinstance(cookie_text["cookies"], list):
                arr = cookie_text["cookies"]
            elif "name" in cookie_text and "value" in cookie_text:
                arr = [cookie_text]
            else:
                arr = [{"name": str(k), "value": str(v)} for k, v in cookie_text.items() if not isinstance(v, (dict, list))]
        if arr:
            for c in arr:
                if isinstance(c, dict) and "name" in c and "value" in c:
                    name = str(c.get("name", "")).strip()
                    val = str(c.get("value", "")).strip()
                    if not name:
                        continue
                    cookies.append({
                        "name": name,
                        "value": val,
                        "domain": c.get("domain", ".google.com"),
                        "path": c.get("path", "/")
                    })
                    if not email:
                        unq = urllib.parse.unquote(val)
                        m = email_re.search(unq)
                        if m and not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                            email = m.group(0)
            if cookies:
                return cookies, email

    if isinstance(cookie_text, bytes):
        s = cookie_text.decode("utf-8", errors="ignore").strip()
    else:
        s = str(cookie_text).strip()

    if not s:
        return [], None

    # Strip markdown codeblocks
    if s.startswith("```") and s.endswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    # Strip surrounding quotes
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()

    email_re = re.compile(r'[\w\.-]+@[\w\.-]+\.[a-zA-Z]{2,}')

    # 1. Try parsing JSON format
    try:
        data = json.loads(s)
        arr = None
        if isinstance(data, list):
            arr = data
        elif isinstance(data, dict):
            if "cookies" in data and isinstance(data["cookies"], list):
                arr = data["cookies"]
            elif "name" in data and "value" in data:
                arr = [data]
            else:
                arr = [{"name": str(k), "value": str(v)} for k, v in data.items() if not isinstance(v, (dict, list))]
        if arr:
            for c in arr:
                if isinstance(c, dict) and "name" in c and "value" in c:
                    name = str(c.get("name", "")).strip()
                    val = str(c.get("value", "")).strip()
                    if not name:
                        continue
                    cookies.append({
                        "name": name,
                        "value": val,
                        "domain": c.get("domain", ".google.com"),
                        "path": c.get("path", "/")
                    })
                    if not email:
                        unq = urllib.parse.unquote(val)
                        m = email_re.search(unq)
                        if m and not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                            email = m.group(0)
            if cookies:
                return cookies, email
    except Exception:
        pass

    # 2. Try Netscape format (tab-separated)
    for line in s.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            domain, flag, path, secure, expiry, name, val = parts[:7]
            name = name.strip()
            val = val.strip()
            if name:
                cookies.append({
                    "name": name,
                    "value": val,
                    "domain": domain.strip() or ".google.com",
                    "path": path.strip() or "/"
                })
                if not email:
                    unq = urllib.parse.unquote(val)
                    m = email_re.search(unq)
                    if m and not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                        email = m.group(0)
    if cookies:
        return cookies, email

    # 3. Check for cURL or HTTP headers containing Cookie header
    curl_cookies = re.findall(r"-H\s+['\"][Cc]ookie:\s*([^'\"]+)['\"]", s, flags=re.IGNORECASE)
    if not curl_cookies:
        curl_cookies = re.findall(r"^[\s\t]*[Cc]ookie:\s*(.+)$", s, flags=re.MULTILINE | re.IGNORECASE)
    s_cookies = "; ".join(curl_cookies) if curl_cookies else s

    # 4. Fallback to key=value pairs separated by semicolon or newline
    tokens = re.split(r"[;\n]+", s_cookies)
    reserved_cookie_directives = {
        "path", "domain", "expires", "max-age", "samesite", "httponly",
        "secure", "priority", "partitioned", "version", "size"
    }
    for pair in tokens:
        pair = pair.strip()
        pair = re.sub(r'^(?:-H\s+)?[\'"]?[Cc]ookie:\s*', '', pair, flags=re.IGNORECASE).strip()
        pair = pair.strip('\'"')
        if "=" in pair:
            k, v = pair.split("=", 1)
            k = k.strip().strip('\'"')
            if k.lower().startswith("cookie:"):
                k = k[7:].strip()
            v = v.strip().strip('\'"')
            if not k or k.lower() in reserved_cookie_directives:
                continue
            cookies.append({
                "name": k,
                "value": v,
                "domain": ".google.com",
                "path": "/"
            })
            if not email:
                unq = urllib.parse.unquote(v)
                m = email_re.search(unq)
                if m and not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                    email = m.group(0)

    # Search email in the whole input string if not captured yet
    if not email:
        unq_s = urllib.parse.unquote(s)
        m = email_re.search(unq_s)
        if m and not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            email = m.group(0)

    return cookies, email


def add_flow_account(
    email: Optional[str] = None,
    token: Optional[str] = None,
    cookie_str: Optional[str] = None,
    proxy: Optional[str] = None,
    tier: Optional[str] = "PAYGATE_TIER_ONE",
    tier_display: Optional[str] = "Pro",
    project_id: Optional[str] = "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
    use_image: bool = True,
    use_video: bool = True,
    enabled: bool = True,
    chrome_profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Add or update a Google Flow account with full credentials support and intelligent deduplication."""
    import re
    cookies = []
    detected_email = None
    if cookie_str:
        cookies, detected_email = parse_cookie_input(cookie_str)
        if not token and ("ya29." in cookie_str):
            m = re.search(r'ya29\.[a-zA-Z0-9_\-]+', cookie_str)
            if m:
                token = m.group(0)

    accounts = get_flow_accounts()
    final_email = (email or "").strip() or detected_email

    # Match existing account:
    # 1. By email
    existing = None
    if final_email:
        existing = next((a for a in accounts if a.get("email") == final_email), None)

    # 2. By key Google cookies (SID, __Secure-1PSID, etc.) if email didn't match
    if not existing and cookies:
        sig_keys = {"__Secure-1PSID", "__Secure-3PSID", "SID", "HSID", "SSID"}
        incoming_sigs = {c["name"]: c["value"] for c in cookies if c.get("name") in sig_keys and c.get("value")}
        if incoming_sigs:
            for a in accounts:
                a_cookies = {c.get("name"): c.get("value") for c in a.get("cookies", []) if isinstance(c, dict)}
                if any(incoming_sigs.get(k) == a_cookies.get(k) for k in sig_keys if k in incoming_sigs and k in a_cookies):
                    existing = a
                    final_email = a.get("email") or final_email
                    break

    if not final_email:
        new_id = max([a.get("id", 0) for a in accounts], default=0) + 1
        final_email = f"flow_user_{new_id}@gmail.com"

    t_raw = tier or "PAYGATE_TIER_ONE"
    t_disp = tier_display or ("Pro" if "ONE" in str(t_raw).upper() or "PRO" in str(t_raw).upper() else ("Free" if t_raw else "—"))

    if existing:
        if cookies:
            existing["cookies"] = cookies
        if token:
            existing["token"] = token.strip()
        if proxy is not None and str(proxy).strip():
            existing["proxy"] = proxy.strip()
        existing["tier"] = t_raw
        existing["tierDisplay"] = t_disp
        if project_id:
            existing["projectId"] = project_id.strip()
        existing["useImage"] = bool(use_image)
        existing["useVideo"] = bool(use_video)
        existing["enabled"] = bool(enabled)
        existing["status"] = "HOẠT ĐỘNG"
        if chrome_profile:
            existing["chromeProfile"] = str(chrome_profile).strip()
        save_flow_accounts(accounts)
        return {"ok": True, "id": existing["id"], "email": existing.get("email", final_email), "account": existing, "updated": True}

    new_id = max([a.get("id", 0) for a in accounts], default=0) + 1
    new_acc = {
        "id": new_id,
        "email": final_email,
        "tier": t_raw,
        "tierDisplay": t_disp,
        "credits": 1050,
        "cookieExpiry": None,
        "tokenExpiry": None,
        "enabled": bool(enabled),
        "useImage": bool(use_image),
        "useVideo": bool(use_video),
        "proxy": (proxy or "").strip(),
        "projectId": (project_id or "d4c6417d-ccef-496f-9101-ae79dcaf50f7").strip(),
        "token": (token or "").strip(),
        "cookies": cookies,
        "chromeProfile": str(chrome_profile).strip() if chrome_profile else "",
        "status": "HOẠT ĐỘNG"
    }
    accounts.append(new_acc)
    save_flow_accounts(accounts)
    return {"ok": True, "id": new_id, "email": final_email, "account": new_acc, "created": True}


def add_account_by_cookie(cookie_str: str, email: Optional[str] = None) -> Dict[str, Any]:
    cookies, detected_email = parse_cookie_input(cookie_str)
    if not cookies and not email:
        return {"ok": False, "error": "Cookie rỗng hoặc không đúng định dạng. Hãy copy chuỗi cookie từ labs.google/fx."}

    return add_flow_account(
        email=email,
        cookie_str=cookie_str
    )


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


def _find_system_chrome() -> Optional[Path]:
    """Search common Windows install locations for chrome.exe"""
    candidates = [
        Path("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"),
        Path("C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe"),
        Path(os.path.expanduser("~\\AppData\\Local\\Google\\Chrome\\Application\\chrome.exe")),
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _find_chrome_executable() -> Optional[Path]:
    """Find the user's current Chrome binary (System Chrome preferred, fallback Chrome for Testing)."""
    sys_chrome = _find_system_chrome()
    if sys_chrome and sys_chrome.exists():
        return sys_chrome
    try:
        from app.services.flow_browser import find_chrome
        c = find_chrome()
        if c and c.exists():
            return c
    except Exception:
        pass
    if CFT_EXE_PATH.exists():
        return CFT_EXE_PATH
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def clean_profile_locks(profile_dir: Path) -> None:
    p = Path(profile_dir)
    for f in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        try:
            target = p / f
            if target.exists():
                target.unlink()
        except Exception:
            pass


def wipe_sessions(profile_dir: Path) -> None:
    p = Path(profile_dir)
    for rel in ("Default/Current Session", "Default/Current Tabs", "Default/Last Session", "Default/Last Tabs",
                "Current Session", "Current Tabs", "Last Session", "Last Tabs"):
        try:
            target = p / rel
            if target.exists():
                target.unlink()
        except Exception:
            pass
    for sdir in ("Default/Sessions", "Sessions"):
        try:
            sp = p / sdir
            if sp.exists():
                shutil.rmtree(sp, ignore_errors=True)
        except Exception:
            pass


def mark_clean_exit(profile_dir: Path) -> None:
    p = Path(profile_dir)
    for rel in ("Default/Preferences", "Preferences"):
        pref = p / rel
        if pref.is_file():
            try:
                data = json.loads(pref.read_text(encoding="utf-8"))
                if "profile" not in data or not isinstance(data["profile"], dict):
                    data["profile"] = {}
                data["profile"]["exit_type"] = "Normal"
                data["profile"]["exited_cleanly"] = True
                if "session" not in data or not isinstance(data["session"], dict):
                    data["session"] = {}
                data["session"]["restore_on_startup"] = 5
                data["session"]["startup_urls"] = []
                pref.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass


def profile_has_google_account(profile_dir: Path) -> bool:
    """Check if Chrome profile has a signed-in Google account without encryption hurdles."""
    p = Path(profile_dir)
    for rel in ("Default/Preferences", "Preferences"):
        pref = p / rel
        if pref.is_file():
            try:
                data = json.loads(pref.read_text(encoding="utf-8"))
                accs = data.get("account_info", [])
                if isinstance(accs, list) and len(accs) > 0:
                    for a in accs:
                        if isinstance(a, dict) and a.get("email"):
                            return True
            except Exception:
                pass
    # Also check if cookie database has session cookies
    for rel_ck in ("Default/Network/Cookies", "Default/Cookies", "Network/Cookies", "Cookies"):
        ck_path = p / rel_ck
        if ck_path.is_file() and ck_path.stat().st_size > 1024:
            try:
                import sqlite3, tempfile
                tdir = tempfile.mkdtemp()
                try:
                    tcopy = Path(tdir) / "Cookies"
                    shutil.copy2(ck_path, tcopy)
                    for suf in ("-wal", "-shm"):
                        wal_file = ck_path.parent / (ck_path.name + suf)
                        if wal_file.is_file():
                            shutil.copy2(wal_file, Path(tdir) / ("Cookies" + suf))
                    conn = sqlite3.connect(f"file:{tcopy}?mode=ro", uri=True)
                    try:
                        cur = conn.cursor()
                        try:
                            cur.execute("SELECT name FROM cookies WHERE host_key LIKE '%google.com' AND name IN ('__Secure-1PSID', 'SID') LIMIT 1")
                            hit = cur.fetchone()
                            if hit:
                                return True
                        finally:
                            cur.close()
                    finally:
                        conn.close()
                finally:
                    shutil.rmtree(tdir, ignore_errors=True)
            except Exception:
                pass
    return False


def extract_email_from_profile(profile_dir: Path) -> Optional[str]:
    p = Path(profile_dir)
    for rel in ("Default/Preferences", "Preferences"):
        pref = p / rel
        if pref.is_file():
            try:
                data = json.loads(pref.read_text(encoding="utf-8"))
                accs = data.get("account_info", [])
                if isinstance(accs, list) and len(accs) > 0:
                    for a in accs:
                        if isinstance(a, dict) and a.get("email"):
                            return str(a["email"]).strip()
            except Exception:
                pass
    return None


def graceful_quit(proc: Optional[subprocess.Popen], profile_dir: Optional[Path] = None, timeout: float = 6.0) -> None:
    if proc:
        try:
            if proc.poll() is None:
                # On Windows taskkill without /F sends WM_CLOSE, letting Chrome flush cookies to disk cleanly
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                t0 = time.time()
                while proc.poll() is None and time.time() - t0 < timeout:
                    time.sleep(0.3)
                if proc.poll() is None:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    if profile_dir:
        try:
            p_str = str(profile_dir).lower()
            out = subprocess.run(
                ["wmic", "process", "where", "name='chrome.exe'", "get", "ProcessId,CommandLine", "/format:csv"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False
            ).stdout.decode("utf-8", "ignore")
            for line in out.splitlines():
                if p_str in line.lower():
                    for part in reversed(line.split(",")):
                        part = part.strip().strip('"')
                        if part.isdigit():
                            subprocess.run(["taskkill", "/F", "/T", "/PID", part], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                            break
        except Exception:
            pass
        mark_clean_exit(profile_dir)


def harvest_account_data_cdp(profile_dir: Path, chrome_path: Optional[Path] = None, timeout: float = 30.0) -> Dict[str, Any]:
    """Launch headless/background Chrome on profile, retrieve cookies & Flow account info via CDP."""
    from websockets.sync.client import connect

    chrome_exe = chrome_path or _find_chrome_executable()
    if not chrome_exe or not Path(chrome_exe).exists():
        raise RuntimeError("Không tìm thấy Chrome để trích xuất cookie.")

    p = Path(profile_dir)
    clean_profile_locks(p)
    wipe_sessions(p)
    mark_clean_exit(p)

    port = _free_port()
    args = [
        str(chrome_exe),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={p}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-service-autorun",
        "--disable-sync",
        "--hide-crash-restore-bubble",
        "--disable-session-crashed-bubble",
        "--no-restore-session-state",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--mute-audio",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-blink-features=AutomationControlled",
        "--disable-infobars",
        "--window-size=200,200",
        "--window-position=9999,9999",
        "https://flow.google.com/"
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 15
        targets = None
        while time.time() < deadline:
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2).read()
                data = json.loads(raw)
                pages = [t for t in data if t.get("type") == "page"]
                if pages:
                    targets = pages
                    break
            except Exception:
                time.sleep(0.4)

        if not targets:
            raise RuntimeError("Chrome CDP không khởi động được mục tiêu trang.")

        ws_url = targets[0]["webSocketDebuggerUrl"]
        with connect(ws_url, open_timeout=20) as ws:
            time.sleep(2.0)

            def send_cmd(mid: int, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                try:
                    ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                    end = time.time() + 10.0
                    while time.time() < end:
                        raw_msg = ws.recv(timeout=2.0)
                        msg = json.loads(raw_msg)
                        if msg.get("id") == mid:
                            return msg.get("result", {}) or {}
                except Exception as e_cmd:
                    logger.debug(f"send_cmd {method} error: {e_cmd}")
                return {}

            # 1. Harvest all decrypted cookies
            send_cmd(1, "Network.enable")
            c_resp = send_cmd(2, "Network.getAllCookies")
            all_cookies = c_resp.get("cookies", [])

            # 2. Extract email from Preferences or DOM
            email = extract_email_from_profile(p)

            # 3. Read metadata from DOM
            def _eval_js(expr: str):
                try:
                    r = send_cmd(10, "Runtime.evaluate", {"expression": expr, "returnByValue": True})
                    return (r.get("result", {}) or {}).get("value")
                except Exception:
                    return None

            tier_raw = _eval_js('(document.querySelector("flow-user-tier-chip")||{}).textContent||""') or "PRO"
            tier = "PAYGATE_TIER_ONE" if "PRO" in str(tier_raw).upper() or "ULTRA" in str(tier_raw).upper() else ("PAYGATE_TIER_FREE" if "FREE" in str(tier_raw).upper() else "PAYGATE_TIER_ONE")
            tier_display = "Pro" if tier == "PAYGATE_TIER_ONE" else "Free"

            pathname = _eval_js("location.pathname") or ""
            import re
            m = re.search(r'/project/([0-9a-f-]{36})', pathname)
            project_id = m.group(1) if m else "d4c6417d-ccef-496f-9101-ae79dcaf50f7"

            return {
                "ok": True,
                "email": email or (f"Flow User #{int(time.time() % 10000)}"),
                "tier": tier,
                "tierDisplay": tier_display,
                "credits": 1050,
                "projectId": project_id,
                "cookies": all_cookies,
                "chromeProfile": str(p)
            }
    finally:
        graceful_quit(proc, p)
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass


class FlowAutoLoginManager:
    """Manages automatic browser login and cookie capture without manual user input."""

    def __init__(self):
        self._lock = threading.Lock()
        self._session: Optional[Dict[str, Any]] = None

    def start_auto_login(self) -> Dict[str, Any]:
        with self._lock:
            # If already running and active, return current session
            if self._session and self._session.get("status") == "waiting":
                proc = self._session.get("proc")
                if proc and proc.poll() is None:
                    return {
                        "ok": True,
                        "sessionId": self._session["id"],
                        "status": "waiting",
                        "message": "Trình duyệt đăng nhập đã mở. Hãy đăng nhập tài khoản Google của bạn."
                    }
                else:
                    self._session = None

            session_id = f"flow_login_{int(time.time())}_{random.randint(100, 999)}"
            FLOW_PROFILES_DIR.mkdir(parents=True, exist_ok=True)
            login_dir = FLOW_PROFILES_DIR / f"temp_{session_id}"
            login_dir.mkdir(parents=True, exist_ok=True)

            # Seed user configuration (Local State / Preferences / profile data) from existing user Chrome
            user_chrome_data = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"))
            if user_chrome_data.is_dir():
                try:
                    src_ls = user_chrome_data / "Local State"
                    if src_ls.is_file():
                        shutil.copy2(src_ls, login_dir / "Local State")

                    active_prof_name = "Default"
                    if src_ls.is_file():
                        try:
                            ls_data = json.loads(src_ls.read_text(encoding="utf-8"))
                            active_prof_name = ls_data.get("profile", {}).get("last_used", "Default")
                        except Exception:
                            pass

                    src_prof = user_chrome_data / active_prof_name
                    if not src_prof.is_dir():
                        src_prof = user_chrome_data / "Default"

                    if src_prof.is_dir():
                        dest_default = login_dir / "Default"
                        dest_default.mkdir(parents=True, exist_ok=True)
                        for fname in ("Preferences", "Web Data", "Bookmarks", "Favicons"):
                            fpath = src_prof / fname
                            if fpath.is_file():
                                try:
                                    shutil.copy2(fpath, dest_default / fname)
                                except Exception:
                                    pass
                        # In the new login session, strip existing authentication info so that
                        # auto-login cleanly waits for user sign-in rather than falsely completing immediately
                        dest_pref = dest_default / "Preferences"
                        if dest_pref.is_file():
                            try:
                                pref_data = json.loads(dest_pref.read_text(encoding="utf-8"))
                                pref_data.pop("account_info", None)
                                pref_data.pop("google", None)
                                pref_data.pop("signin", None)
                                dest_pref.write_text(json.dumps(pref_data, ensure_ascii=False), encoding="utf-8")
                            except Exception:
                                pass
                except Exception as es:
                    logger.debug(f"Seeding profile config notice: {es}")

            clean_profile_locks(login_dir)
            wipe_sessions(login_dir)
            mark_clean_exit(login_dir)

            chrome_exe = _find_chrome_executable()
            if not chrome_exe or not Path(chrome_exe).exists():
                return {"ok": False, "error": "Không tìm thấy Chrome trên máy để mở đăng nhập."}

            # Launch clean window WITHOUT remote debugging port so Google sign-in is not blocked
            args = [
                str(chrome_exe),
                f"--user-data-dir={login_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--no-service-autorun",
                "--disable-sync",
                "--hide-crash-restore-bubble",
                "--disable-session-crashed-bubble",
                "--no-restore-session-state",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--new-window",
                "https://flow.google.com/"
            ]

            try:
                proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                return {"ok": False, "error": f"Không thể khởi chạy Chrome: {e}"}

            session_record = {
                "id": session_id,
                "proc": proc,
                "profile_dir": login_dir,
                "chrome_exe": chrome_exe,
                "status": "waiting",
                "message": "Đã mở Chrome. Hãy đăng nhập Google trong cửa sổ vừa mở...",
                "account": None,
                "error": None,
                "start_time": time.time(),
                "cancelled": False
            }
            self._session = session_record

            # Launch background watcher thread
            t = threading.Thread(target=self._watcher_loop, args=(session_record,), daemon=True)
            t.start()

            return {
                "ok": True,
                "sessionId": session_id,
                "status": "waiting",
                "message": "Đã mở tab Chrome để đăng nhập. Hệ thống sẽ tự nhận diện đăng nhập và trích xuất Cookie tự động!"
            }

    def _watcher_loop(self, srec: Dict[str, Any]) -> None:
        deadline = srec["start_time"] + 300  # 5 minutes
        login_dir: Path = srec["profile_dir"]
        proc: subprocess.Popen = srec["proc"]
        chrome_exe: Path = srec["chrome_exe"]

        detected = False
        while time.time() < deadline:
            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return

            time.sleep(1.8)

            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return

            if profile_has_google_account(login_dir):
                detected = True
                break

            # If user closed window, check if account data exists
            if proc.poll() is not None:
                time.sleep(1.0)
                with self._lock:
                    if self._session != srec or srec.get("cancelled"):
                        return
                if profile_has_google_account(login_dir):
                    detected = True
                break

        with self._lock:
            if self._session != srec or srec.get("cancelled"):
                return

        if not detected:
            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return
                srec["status"] = "error"
                srec["error"] = "Hết thời gian chờ hoặc cửa sổ đã đóng trước khi đăng nhập thành công."
            graceful_quit(proc, login_dir)
            try:
                shutil.rmtree(login_dir, ignore_errors=True)
            except Exception:
                pass
            return

        # Login detected!
        with self._lock:
            if self._session != srec or srec.get("cancelled"):
                return
            srec["status"] = "harvesting"
            srec["message"] = "Đã phát hiện đăng nhập! Đang đóng cửa sổ và tự động trích xuất Cookie..."

        # Wait briefly for Chrome to write all cookies to disk, then close gracefully
        graceful_quit(proc, login_dir, timeout=5.0)
        time.sleep(1.5)

        with self._lock:
            if self._session != srec or srec.get("cancelled"):
                return

        try:
            harvested = harvest_account_data_cdp(login_dir, chrome_exe)

            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return

            # Save account
            accounts = get_flow_accounts()
            new_id = max([a.get("id", 0) for a in accounts], default=0) + 1
            final_profile_dir = FLOW_PROFILES_DIR / f"acc-{new_id}"

            try:
                if login_dir.exists():
                    login_dir.rename(final_profile_dir)
            except Exception:
                shutil.copytree(login_dir, final_profile_dir, dirs_exist_ok=True)
                shutil.rmtree(login_dir, ignore_errors=True)

            res = add_flow_account(
                email=harvested["email"],
                cookie_str=json.dumps(harvested["cookies"]),
                tier=harvested.get("tier", "PAYGATE_TIER_ONE"),
                tier_display=harvested.get("tierDisplay", "Pro"),
                project_id=harvested.get("projectId") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7",
                enabled=True,
                use_image=True,
                use_video=True,
                chrome_profile=str(final_profile_dir)
            )

            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return
                srec["status"] = "done"
                srec["account"] = res.get("account")
                srec["message"] = f"Đã tự động lấy Cookie và lưu tài khoản {harvested['email']} ({harvested.get('tierDisplay', 'Pro')}) thành công!"
        except Exception as e:
            logger.error(f"Error harvesting account data: {e}", exc_info=True)
            with self._lock:
                if self._session != srec or srec.get("cancelled"):
                    return
                srec["status"] = "error"
                srec["error"] = f"Lỗi trích xuất cookie: {e}"

    def get_status(self, session_id: str) -> Dict[str, Any]:
        with self._lock:
            if not self._session or self._session.get("id") != session_id:
                return {"status": "none", "message": "Không có phiên đăng nhập."}
            return {
                "sessionId": self._session["id"],
                "status": self._session["status"],
                "message": self._session.get("message", ""),
                "account": self._session.get("account"),
                "error": self._session.get("error")
            }

    def cancel_login(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if not self._session:
                return {"ok": True, "message": "Không có phiên nào đang chạy."}
            if session_id and self._session.get("id") != session_id:
                return {"ok": True, "message": "Phiên không khớp."}
            self._session["cancelled"] = True
            self._session["status"] = "cancelled"
            self._session["message"] = "Đã huỷ phiên đăng nhập."
            proc = self._session.get("proc")
            login_dir = self._session.get("profile_dir")

        if proc:
            graceful_quit(proc, login_dir)
        try:
            if login_dir and Path(login_dir).exists():
                shutil.rmtree(login_dir, ignore_errors=True)
        except Exception:
            pass
        return {"ok": True, "message": "Đã huỷ phiên đăng nhập."}

    def sync_from_existing_profiles(self) -> Dict[str, Any]:
        """Scan AI Video Studio and system Chrome profiles to import cookies automatically."""
        synced = []
        existing_accs = {a.get("email"): a for a in get_flow_accounts() if a.get("email")}

        # 1. Sync from AI Video Studio
        if AI_STUDIO_CHROME_ACC.exists():
            try:
                data = json.loads(AI_STUDIO_CHROME_ACC.read_text(encoding="utf-8"))
                for acc in data.get("accounts", []):
                    acc_id = acc.get("id")
                    email = acc.get("email")
                    acc_prof = AI_STUDIO_CHROME_PROFILES / f"acc-{acc_id}"
                    if acc_prof.is_dir():
                        if email and email in existing_accs and existing_accs[email].get("cookies"):
                            synced.append(email)
                            continue
                        try:
                            harvested = harvest_account_data_cdp(acc_prof)
                            add_flow_account(
                                email=harvested.get("email") or email,
                                cookie_str=json.dumps(harvested["cookies"]),
                                tier=acc.get("tier") or harvested.get("tier"),
                                project_id=acc.get("projectId") or harvested.get("projectId"),
                                token=acc.get("token") or "",
                                enabled=True,
                                use_image=True,
                                use_video=True,
                                chrome_profile=str(acc_prof)
                            )
                            synced.append(harvested.get("email") or email)
                        except Exception as eh:
                            logger.warning(f"Failed harvesting acc-{acc_id}: {eh}")
            except Exception as e:
                logger.warning(f"Error reading AI Video Studio chrome-accounts: {e}")

        # 2. Sync from iNew existing flow_browser_profile/acc-*
        inew_profiles_dir = FLOW_PROFILES_DIR
        candidate_dirs = [inew_profiles_dir]
        for pdir in candidate_dirs:
            if pdir.is_dir():
                for prof_dir in pdir.glob("acc-*"):
                    if prof_dir.is_dir():
                        try:
                            em = extract_email_from_profile(prof_dir)
                            if em and em not in synced:
                                if em in existing_accs and existing_accs[em].get("cookies"):
                                    synced.append(em)
                                    continue
                                harvested = harvest_account_data_cdp(prof_dir)
                                if harvested and harvested.get("cookies"):
                                    add_flow_account(
                                        email=harvested.get("email") or em,
                                        cookie_str=json.dumps(harvested["cookies"]),
                                        tier=harvested.get("tier"),
                                        project_id=harvested.get("projectId"),
                                        enabled=True,
                                        use_image=True,
                                        use_video=True,
                                        chrome_profile=str(prof_dir)
                                    )
                                    synced.append(harvested.get("email") or em)
                        except Exception as e_prof:
                            logger.debug(f"Syncing local profile {prof_dir.name} notice: {e_prof}")

        # 3. Sync from user system Chrome profiles (%LOCALAPPDATA%\Google\Chrome\User Data)
        user_chrome_data = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"))
        ls_file = user_chrome_data / "Local State"
        if ls_file.is_file():
            try:
                ls_data = json.loads(ls_file.read_text(encoding="utf-8"))
                info_cache = ls_data.get("profile", {}).get("info_cache", {})
                for p_name, p_info in info_cache.items():
                    user_email = (p_info.get("user_name") or "").strip()
                    if user_email and "@" in user_email and user_email not in synced:
                        if user_email in existing_accs and existing_accs[user_email].get("cookies"):
                            synced.append(user_email)
                            continue
                        p_dir = user_chrome_data / p_name
                        if p_dir.is_dir() and profile_has_google_account(p_dir):
                            harvested = None
                            try:
                                temp_sync_dir = FLOW_PROFILES_DIR / f"temp_sync_{random.randint(1000, 9999)}"
                                dest_def = temp_sync_dir / "Default"
                                (dest_def / "Network").mkdir(parents=True, exist_ok=True)
                                try:
                                    shutil.copy2(ls_file, temp_sync_dir / "Local State")
                                    for fname in ("Preferences", "Web Data"):
                                        fp = p_dir / fname
                                        if fp.is_file():
                                            shutil.copy2(fp, dest_def / fname)
                                    for cname in ("Cookies", "Cookies-wal", "Cookies-shm"):
                                        cp = p_dir / "Network" / cname
                                        if cp.is_file():
                                            shutil.copy2(cp, dest_def / "Network" / cname)
                                        elif (p_dir / cname).is_file():
                                            shutil.copy2(p_dir / cname, dest_def / cname)
                                    clean_profile_locks(temp_sync_dir)
                                    wipe_sessions(temp_sync_dir)
                                    mark_clean_exit(temp_sync_dir)
                                    harvested = harvest_account_data_cdp(temp_sync_dir)
                                finally:
                                    shutil.rmtree(temp_sync_dir, ignore_errors=True)
                            except Exception as eh:
                                logger.debug(f"Live CDP clone harvest from Chrome profile notice: {eh}")

                            add_flow_account(
                                email=user_email,
                                cookie_str=json.dumps(harvested["cookies"]) if harvested and harvested.get("cookies") else "",
                                tier=harvested.get("tier") if harvested else None,
                                project_id=harvested.get("projectId") if harvested else None,
                                enabled=True,
                                use_image=True,
                                use_video=True,
                                chrome_profile=str(p_dir)
                            )
                            synced.append(user_email)
            except Exception as e_ls:
                logger.debug(f"Scanning user Chrome profiles notice: {e_ls}")

        return {
            "ok": True,
            "synced": synced,
            "count": len(synced),
            "accounts": get_flow_accounts(),
            "message": f"Đã đồng bộ {len(synced)} tài khoản từ AI Video Studio & Trình duyệt Chrome!" if synced else "Không tìm thấy tài khoản mới từ AI Video Studio hoặc Chrome."
        }


FLOW_LOGIN_MANAGER = FlowAutoLoginManager()


def open_browser_login() -> Dict[str, Any]:
    """Mở trang đăng nhập Flow trên Chrome và tự động trích xuất cookie."""
    return FLOW_LOGIN_MANAGER.start_auto_login()


class _FlowBrowserPool:
    """Keeps ONE Chrome session per account profile and hands it out safely.

    Chrome only allows one process per `--user-data-dir`: a second launch with
    the same profile silently hands the command line to the running instance
    and exits, so the new remote-debugging port never opens (CDP connect
    fails with WinError 10061).  Reusing a single session per profile avoids
    that entirely and also keeps the Google login warm between requests.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._sessions: Dict[str, Any] = {}
        self._locks: Dict[str, threading.Lock] = {}

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lk = self._locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._locks[key] = lk
            return lk

    def acquire(self, profile_dir: str, timeout: float = 180.0, cookies: Optional[List[Dict[str, Any]]] = None,
                request_budget=None):
        """Return (browser, lock). Caller MUST release the lock afterwards."""
        from app.services.flow_browser import FlowBrowser, FlowRequestBudget, FlowRequestCancelled, FlowRequestTimeout

        budget = request_budget or FlowRequestBudget(timeout)
        budget.check("profile_lock")
        p_path = Path(profile_dir)
        key = str(p_path).lower()
        lk = self._lock_for(key)
        lock_deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remaining = min(budget.check(), lock_deadline-time.monotonic())
            if remaining <= 0:
                raise FlowRequestTimeout("FLOW_DEADLINE phase=profile_lock: profile Flow đang được sử dụng")
            if lk.acquire(timeout=min(.2, remaining)):
                break
        try:
            budget.check("profile_acquired")
            p_path.mkdir(parents=True, exist_ok=True)
            with self._guard:
                fb = self._sessions.get(key)
            if fb is not None:
                fb.set_request_budget(budget)
                alive = getattr(fb, "_proc", None) is not None and fb._proc.poll() is None
                if alive:
                    try:
                        fb._cdp.eval("1", timeout=budget.limit(5, "session_check"))
                        return fb, lk
                    except (FlowRequestCancelled, FlowRequestTimeout):
                        raise
                    except Exception:
                        pass
                budget.check("session_restart")
                try:
                    fb.stop()
                except Exception:
                    pass
                with self._guard:
                    self._sessions.pop(key, None)

            budget.check("browser_start")
            fb = FlowBrowser(p_path, cookies=cookies, timeout=timeout, request_budget=budget)
            fb.start()
            budget.check()
            with self._guard:
                self._sessions[key] = fb
            return fb, lk
        except Exception:
            lk.release()
            raise

    def release(self, profile_dir: str, lock: threading.Lock) -> None:
        try:
            lock.release()
        except Exception:
            pass

    def close_all(self) -> None:
        with self._guard:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for fb in sessions:
            try:
                fb.stop()
            except Exception:
                pass


_FLOW_BROWSER_POOL = _FlowBrowserPool()


def _flow_prompt_english_fallback(prompt: str) -> str:
    """Provide an English equivalent prompt if Google Flow rejects non-ASCII or specific phrases."""
    pl = prompt.lower()
    if any(k in pl for k in ("không lưu", "máy bay", "hàng không", "radar", "sân bay", "chuyến bay")):
        return "Air traffic control center, modern aviation radar screens, flight monitors, 8k cinematic news photography, high resolution"
    elif any(k in pl for k in ("thời tiết", "mưa", "bão", "nhiệt độ", "lũ")):
        return "Extreme weather phenomenon, dramatic clouds and sky, documentary news photography, 8k"
    elif any(k in pl for k in ("router", "mạng", "công nghệ", "máy tính", "server")):
        return "Modern server room with glowing network routers, data cables and technical equipment, 8k cinematic"
    elif any(k in pl for k in ("kinh tế", "tài chính", "chứng khoán", "ngân hàng")):
        return "Financial stock market exchange trading floor, digital analytics screens, 8k photorealistic"
    else:
        import unicodedata
        nfkd = unicodedata.normalize('NFKD', prompt)
        ascii_text = ''.join([c for c in nfkd if not unicodedata.combining(c) and ord(c) < 128]).strip()
        if len(ascii_text) > 10:
            return f"{ascii_text}, 8k cinematic news documentary editorial photography"
        return "Cinematic news documentary photojournalism, high detail, 8k photorealistic"


async def _generate_flow_image_browser(prompt: str, aspect: str = "16:9", model: str = "BELUGA",
                                       project_id: str = "", profile_dir: str = "",
                                       cookies: Optional[List[Dict[str, Any]]] = None, strict: bool = False,
                                       request_budget=None) -> bytes:
    """Generate one image through the real Flow UI session (browser engine).

    Runs the blocking CDP work in a worker thread so the FastAPI event loop is
    never blocked, then returns the raw image bytes.
    """
    from app.services.flow_browser import FlowBrowserError, FlowRequestBudget, FlowRequestCancelled, FlowRequestTimeout
    budget = request_budget or FlowRequestBudget(300)
    budget.check()

    # Map the UI aspect ratio to Flow's internal aspect slot number.
    from app.services.flow_browser import ASPECT_SLOT_BY_RATIO
    ratio_key = aspect if aspect in ASPECT_SLOT_BY_RATIO else "1:1"

    def _run() -> bytes:
        budget.check("profile_lock")
        require_media("image")
        fb, lock = _FLOW_BROWSER_POOL.acquire(profile_dir, timeout=180, cookies=cookies,
                                               request_budget=budget)
        try:
            budget.check("project_ready")
            fb.open_project(project_id)
            # Map config model name to Flow model key
            flow_model = MODEL_MAP_FLOW.get(model, model)
            result = None
            try:
                budget.check("generation")
                result = fb.generate_image(prompt, project_id,
                                           aspect_ratio=ratio_key, model=flow_model, count=1)
            except (FlowRequestCancelled, FlowRequestTimeout, BudgetExceeded):
                raise
            except Exception as e1:
                if strict:
                    raise
                logger.warning("Flow initial prompt attempt failed (%s). Retrying with optimized prompt...",
                               type(e1).__name__)
                alt_prompt = _flow_prompt_english_fallback(prompt)
                budget.check("generation_retry")
                require_media("image")
                result = fb.generate_image(alt_prompt, project_id,
                                           aspect_ratio=ratio_key, model=flow_model, count=1)

            url = result.get("url") if result else None
            if not url:
                raise FlowBrowserError("Flow khong tra ve URL anh")
            budget.check("download")
            data = fb.download(url)
            if not data:
                raise FlowBrowserError("Tai anh tu Flow that bai (0 byte)")
            budget.check("complete")
            return data
        finally:
            _FLOW_BROWSER_POOL.release(profile_dir, lock)

    try:
        return await asyncio.get_running_loop().run_in_executor(None, _run)
    except asyncio.CancelledError:
        budget.cancel_event.set()
        logger.warning("Flow request=%s cancelled phase=%s elapsed=%.2fs; worker notified",
                       budget.request_id, budget.phase, time.monotonic()-budget.started)
        raise


_FLOW_ACC_INDEX = 0
_FLOW_ACC_LOCK = threading.Lock()


def _rotate_flow_accounts(accounts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    global _FLOW_ACC_INDEX
    if not accounts:
        return []
    with _FLOW_ACC_LOCK:
        idx = _FLOW_ACC_INDEX % len(accounts)
        _FLOW_ACC_INDEX = (_FLOW_ACC_INDEX + 1) % len(accounts)
    return accounts[idx:] + accounts[:idx]


async def generate_flow_image(prompt: str, aspect: str = "16:9", model: Optional[str] = None,
                              strict: bool = False, timeout: Optional[float] = None) -> bytes:
    """Bound the whole request, including its worker, before the one-click deadline."""
    from app.services.flow_browser import FlowRequestBudget, FlowRequestTimeout

    # One-click's outer deadline is 150s; retain time to return the failing phase.
    budget = FlowRequestBudget(timeout if timeout is not None else (140 if strict else 300))
    try:
        remaining = budget.check()
        return await asyncio.wait_for(
            _generate_flow_image_request(prompt, aspect, model, strict, budget), timeout=remaining)
    except asyncio.CancelledError:
        budget.cancel_event.set()
        logger.warning("Flow request=%s cancelled phase=%s elapsed=%.2fs; no next account",
                       budget.request_id, budget.phase, time.monotonic()-budget.started)
        raise
    except (TimeoutError, FlowRequestTimeout) as error:
        budget.cancel_event.set()
        logger.warning("Flow request=%s deadline phase=%s elapsed=%.2fs",
                       budget.request_id, budget.phase, time.monotonic()-budget.started)
        raise FlowRequestTimeout("FLOW_DEADLINE phase=%s: hết thời gian xử lý Flow; kiểm tra phiên Flow trong Cài đặt AI" % budget.phase) from error


async def _generate_flow_image_request(prompt, aspect, model, strict, budget) -> bytes:
    """
    Generate an image using the Google Flow browser engine (tool 42 / "BX").

    Flow's public REST endpoint rejects API-key calls, so the image must be
    generated from inside an authenticated flow.google.com tab.  The
    `flow_browser` module launches Chrome for Testing with the account's own
    profile, mints a reCAPTCHA Enterprise token in-page and calls the
    `ogiZ0b` batchexecute RPC - the exact request the Flow UI makes.

    Falls back to the legacy direct-REST / bridge / standard providers when the
    browser path is unavailable.
    """
    from app.services.flow_browser import FlowRequestCancelled, FlowRequestTimeout
    budget.check("settings")
    cfg = get_flow_config()
    accounts = [a for a in get_flow_accounts() if a.get("enabled", True) and a.get("useImage", True)]
    if not accounts:
        raise RuntimeError("Chưa có tài khoản Flow nào đang Bật tạo Ảnh trong mục [Đấu Nối AI].")

    ordered_accounts = _rotate_flow_accounts(accounts)
    last_error = "FLOW_NO_IMAGE"
    for acc in ordered_accounts:
        budget.check("account")
        model_name = model or cfg.get("model") or "BELUGA"
        aspect_enum = ASPECT_MAP_FLOW.get(aspect, "IMAGE_ASPECT_RATIO_LANDSCAPE")
        project_id = acc.get("projectId") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7"
        token = acc.get("token") or ""
        profile_dir = _resolve_account_profile_dir(acc)
        if not profile_dir or not Path(profile_dir).is_dir():
            budget.check("profile_resolve")
            fb_dir = FLOW_PROFILES_DIR
            fb_dir.mkdir(parents=True, exist_ok=True)
            profile_dir = str(fb_dir)
        cookies = acc.get("cookies")
        account_id = acc.get("id") if isinstance(acc.get("id"), int) else "configured"
        profile_kind = "chrome_subprofile" if Path(profile_dir).name.startswith("Profile ") else "account_profile"
        logger.info("Flow request=%s account_id=%s model=%s profile_kind=%s",
                    budget.request_id, account_id, model_name, profile_kind)

        # --- 1. Preferred: real browser inside flow.google.com -------------------
        if profile_dir:
            try:
                data = await _generate_flow_image_browser(
                    prompt, aspect=aspect, model=model_name,
                    project_id=project_id, profile_dir=profile_dir,
                    cookies=cookies,
                    request_budget=budget,
                    **({"strict": True} if strict else {}),
                )
                if data:
                    return data
            except (FlowRequestCancelled, FlowRequestTimeout, BudgetExceeded):
                raise
            except Exception as e:
                last_error = str(e).split(":", 1)[0] if str(e).startswith("FLOW_") else type(e).__name__
                logger.warning("Flow request=%s account_id=%s browser_failed phase=%s code=%s",
                               budget.request_id, account_id, budget.phase, last_error)

        # --- 2. Fallback: direct REST -------------------------------------------
        # Call AI Video Studio or direct Flow REST if available
        budget.check("direct_request")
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
        async with httpx.AsyncClient(timeout=budget.limit(45)) as client:
            try:
                await charge_media("image")
                resp = await client.post(url, headers=headers, json=body)
                budget.check()
                logger.info("Flow request=%s account_id=%s direct_http_status=%s",
                            budget.request_id, account_id, resp.status_code)
                if resp.status_code == 200:
                    data = resp.json()
                    media = data.get("media") or data.get("data", {}).get("media") or []
                    for m in media:
                        gen_img = m.get("image", {}).get("generatedImage", {})
                        img_url = gen_img.get("fifeUrl") or gen_img.get("servingUri") or gen_img.get("url")
                        if img_url:
                            budget.check("download")
                            img_resp = await client.get(img_url, timeout=budget.limit(45))
                            budget.check()
                            if img_resp.status_code == 200:
                                return img_resp.content
            except (FlowRequestCancelled, FlowRequestTimeout, BudgetExceeded):
                raise
            except Exception as e:
                last_error = type(e).__name__
                logger.warning("Flow request=%s account_id=%s direct_request_failed code=%s",
                               budget.request_id, account_id, last_error)

    if strict:
        raise RuntimeError(f"Flow không tạo được ảnh bằng model {model_name} ({last_error}); giữ nguyên nguồn/model đã chọn")

    # Fallback: Check if AI Video Studio's bridge is listening to generate via agent bridge
    studio_port_file = AI_STUDIO_DIR / "studio-api-port.json"
    budget.check("legacy_bridge")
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
            async with httpx.AsyncClient(timeout=budget.limit(45)) as client:
                await charge_media("image")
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
        except BudgetExceeded:
            raise
        except Exception as e:
            logger.warning(f"Studio bridge call failed: {e}")

    # If both Flow direct and Studio bridge are unavailable, fallback to Gemini Imagen / Pollinations
    budget.check("legacy_provider_fallback")
    from app.services.ai_image import generate_standard as fallback_generate
    logger.info("Flow temporary offline, using high-resolution fallback generator...")
    return await fallback_generate(prompt, aspect=aspect)
async def generate_flow_video(prompt: str, aspect: str = "9:16", model: Optional[str] = None) -> bytes:
    """
    Generate a video using Google Flow pipeline.
    Uses Nano Banana Pro (GEM_PIX_2) or Nano Banana 2 (NARWHAL).
    """
    cfg = get_flow_config()
    accounts = [a for a in get_flow_accounts() if a.get("enabled", True) and a.get("useVideo", True)]
    if not accounts:
        raise RuntimeError("Chưa có tài khoản Flow nào đang Bật tạo Video trong mục [Đấu Nối AI].")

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
                "videoAspectRatio": aspect_enum,
                "videoModelName": model_name
            }
        ]
    }

    url = f"https://aisandbox-pa.googleapis.com/v1/projects/{project_id}/flowMedia:batchGenerateVideos"
    async with httpx.AsyncClient(timeout=45.0) as client:
        try:
            await charge_media("video")
            resp = await client.post(url, headers=headers, json=body)
            if resp.status_code == 200:
                data = resp.json()
                media = data.get("media") or data.get("data", {}).get("media") or []
                for m in media:
                    gen_video = m.get("video", {}).get("generatedVideo", {})
                    video_url = gen_video.get("fifeUrl") or gen_video.get("servingUri") or gen_video.get("url")
                    if video_url:
                        video_resp = await client.get(video_url)
                        if video_resp.status_code == 200:
                            return video_resp.content
        except BudgetExceeded:
            raise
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
                await charge_media("video")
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
        except BudgetExceeded:
            raise
        except Exception as e:
            logger.warning(f"Studio bridge call failed: {e}")

    # If both Flow direct and Studio bridge are unavailable, fallback to video remix
    logger.info("Flow temporary offline, using video remix generator...")
    from app.services.video_remixer import execute_smart_video_remix
    result = await execute_smart_video_remix(post_id=1, script_data={"script": [{"text": prompt}]})
    if isinstance(result, dict) and result.get("video_rel"):
        from app.config import settings as _settings
        data_root = _settings.DATA_ROOT_PATH or _settings.data_dir
        vpath = Path(data_root) / result["video_rel"]
        if vpath.exists():
            return vpath.read_bytes()
    raise RuntimeError("Flow video generation failed and no fallback video produced.")
