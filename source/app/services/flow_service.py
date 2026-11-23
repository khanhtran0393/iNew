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
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
import httpx

logger = logging.getLogger("inew.flow_service")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR.parent / "data"
FLOW_CONFIG_FILE = DATA_DIR / "flow_config.json"
FLOW_ACCOUNTS_FILE = DATA_DIR / "flow_accounts.json"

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


def _get_sync_data_dirs() -> List[Path]:
    dirs = [DATA_DIR]
    p = Path(__file__).resolve()
    root = None
    for parent in p.parents:
        if (parent / "app").is_dir() and (parent / "data").is_dir():
            root = parent
            break
    if not root:
        root = p.parent.parent.parent

    for candidate in [
        root / "app" / "data",
        root / "source" / "app" / "data",
        root / "data"
    ]:
        try:
            cand_res = candidate.resolve()
            if not any(d.resolve() == cand_res for d in dirs):
                dirs.append(candidate)
        except Exception:
            dirs.append(candidate)
    return dirs


def get_flow_config(db: Any = None) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not FLOW_CONFIG_FILE.exists():
        # Check sync directories fallback
        for d in _get_sync_data_dirs():
            root_cfg = d / "flow_config.json"
            if root_cfg.is_file():
                try:
                    data = json.loads(root_cfg.read_text(encoding="utf-8"))
                    save_flow_config(data)
                    return data
                except Exception:
                    pass
        cfg = dict(DEFAULT_CONFIG)
        save_flow_config(cfg)
        return cfg
    try:
        data = json.loads(FLOW_CONFIG_FILE.read_text(encoding="utf-8"))
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data)
        return cfg
    except Exception as e:
        logger.warning(f"Error reading flow_config.json: {e}")
        return dict(DEFAULT_CONFIG)


def save_flow_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    current = get_flow_config()
    current.update(cfg)
    content = json.dumps(current, indent=2, ensure_ascii=False)
    for d in _get_sync_data_dirs():
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "flow_config.json").write_text(content, encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to sync flow_config.json to {d}: {e}")
    return current


def _find_chrome_profile_dir(account_id: Any) -> str:
    """Locate the dedicated Chrome profile folder of an AI Video Studio account.

    AI Video Studio stores one Chrome profile per account under
    `%APPDATA%/AI Video Studio Independent/chrome-accounts/acc-<id>`.
    The profile keeps the Google login session, which is what the browser
    engine (flow_browser) needs to talk to Flow.
    """
    if account_id is None:
        return ""
    try:
        acc_dir = AI_STUDIO_CHROME_PROFILES / ("acc-%s" % account_id)
        if acc_dir.is_dir():
            return str(acc_dir)
    except Exception:
        pass
    try:
        for child in AI_STUDIO_CHROME_PROFILES.glob("acc-*"):
            if child.is_dir():
                return str(child)
    except Exception:
        pass
    return ""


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
                    "chromeProfile": acc.get("chromeProfile") or _find_chrome_profile_dir(acc.get("id")),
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
        # Fallback check any sync directory
        for d in _get_sync_data_dirs():
            cand = d / "flow_accounts.json"
            if cand.is_file():
                try:
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    accs = data.get("accounts", [])
                    if accs:
                        save_flow_accounts(accs)
                        return accs
                except Exception:
                    pass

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
                "cookies": [],
                "status": "HOẠT ĐỘNG"
            }]
        save_flow_accounts(accs)
        return accs

    try:
        data = json.loads(FLOW_ACCOUNTS_FILE.read_text(encoding="utf-8"))
        accs = data.get("accounts", [])
        if not accs:
            for d in _get_sync_data_dirs():
                cand = d / "flow_accounts.json"
                if cand.is_file():
                    try:
                        rdata = json.loads(cand.read_text(encoding="utf-8"))
                        raccs = rdata.get("accounts", [])
                        if raccs:
                            save_flow_accounts(raccs)
                            return raccs
                    except Exception:
                        pass

            accs = _import_from_ai_video_studio()
            if accs:
                save_flow_accounts(accs)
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
    for d in _get_sync_data_dirs():
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "flow_accounts.json").write_text(content, encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to sync flow_accounts.json to {d}: {e}")


def parse_cookie_input(cookie_text: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Parse JSON array/dict from Cookie Exporter, Netscape format, cURL header, or name=value; string. Returns (cookies, extracted_email)"""
    import re
    import urllib.parse
    s = (cookie_text or "").strip()
    if not s:
        return [], None
    email = None
    cookies = []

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


def _focus_chrome_window() -> None:
    """Đưa cửa sổ Chrome mới nhất lên trước (để người dùng thấy tab vừa mở)."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW("Chrome_WidgetWin_1", None)
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def open_browser_login() -> Dict[str, Any]:
    """Mở trang đăng nhập Flow trên Chrome.

    Nếu Chrome hệ thống đã chạy → mở TAB MỚI trong cửa sổ Chrome đang mở
    (dùng lại phiên Google đã đăng nhập, không phải đăng nhập lại từ đầu).
    Nếu chưa có Chrome nào chạy → mở cửa sổ mới bằng profile mặc định.
    """
    url = "https://flow.google.com/"

    system_chrome = _find_system_chrome()
    if system_chrome:
        args = [
            str(system_chrome),
            "--no-first-run",
            "--no-default-browser-check",
            url,
        ]
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _focus_chrome_window()
            return {"ok": True, "message": "Đã mở Flow trên Chrome — vui lòng kiểm tra tab/cửa sổ Chrome vừa mở."}
        except Exception as e:
            return {"ok": False, "error": f"Không mở được Chrome: {e}"}

    # Fallback: Chrome for Testing với profile cố định (không tạo tạm mỗi lần)
    if CFT_EXE_PATH.exists():
        profile_dir = DATA_DIR / "flow_browser_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            str(CFT_EXE_PATH),
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            url,
        ]
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _focus_chrome_window()
            return {"ok": True, "message": "Đã mở Chrome for Testing — vui lòng đăng nhập Google ở cửa sổ vừa mở."}
        except Exception as e:
            return {"ok": False, "error": f"Không mở được Chrome: {e}"}

    return {"ok": False, "error": "Không tìm thấy Chrome trên hệ thống. Vui lòng cài đặt Google Chrome hoặc cấu hình CFT_EXE_PATH."}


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

    def acquire(self, profile_dir: str, timeout: float = 180.0, cookies: Optional[List[Dict[str, Any]]] = None):
        """Return (browser, lock). Caller MUST release the lock afterwards."""
        from app.services.flow_browser import FlowBrowser

        p_path = Path(profile_dir)
        p_path.mkdir(parents=True, exist_ok=True)
        key = str(p_path).lower()
        lk = self._lock_for(key)
        lk.acquire()
        try:
            with self._guard:
                fb = self._sessions.get(key)
            if fb is not None:
                alive = getattr(fb, "_proc", None) is not None and fb._proc.poll() is None
                if alive:
                    try:
                        fb._cdp.eval("1")
                        return fb, lk
                    except Exception:
                        pass
                try:
                    fb.stop()
                except Exception:
                    pass
                with self._guard:
                    self._sessions.pop(key, None)

            fb = FlowBrowser(p_path, cookies=cookies, timeout=timeout)
            fb.start()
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
                                       cookies: Optional[List[Dict[str, Any]]] = None) -> bytes:
    """Generate one image through the real Flow UI session (browser engine).

    Runs the blocking CDP work in a worker thread so the FastAPI event loop is
    never blocked, then returns the raw image bytes.
    """
    from app.services.flow_browser import FlowBrowserError

    # Map the UI aspect ratio to Flow's internal aspect slot number.
    from app.services.flow_browser import ASPECT_SLOT_BY_RATIO
    ratio_key = aspect if aspect in ASPECT_SLOT_BY_RATIO else "1:1"

    def _run() -> bytes:
        fb, lock = _FLOW_BROWSER_POOL.acquire(profile_dir, timeout=180, cookies=cookies)
        try:
            fb.open_project(project_id)
            # Map config model name to Flow model key
            flow_model = MODEL_MAP_FLOW.get(model, model)
            result = None
            try:
                result = fb.generate_image(prompt, project_id,
                                           aspect_ratio=ratio_key, model=flow_model, count=1)
            except Exception as e1:
                logger.warning(f"Flow initial prompt attempt failed ({e1}). Retrying with optimized prompt...")
                alt_prompt = _flow_prompt_english_fallback(prompt)
                result = fb.generate_image(alt_prompt, project_id,
                                           aspect_ratio=ratio_key, model=flow_model, count=1)

            url = result.get("url") if result else None
            if not url:
                raise FlowBrowserError("Flow khong tra ve URL anh")
            data = fb.download(url)
            if not data:
                raise FlowBrowserError("Tai anh tu Flow that bai (0 byte)")
            return data
        finally:
            _FLOW_BROWSER_POOL.release(profile_dir, lock)

    return await asyncio.get_running_loop().run_in_executor(None, _run)


async def generate_flow_image(prompt: str, aspect: str = "16:9", model: Optional[str] = None) -> bytes:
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
    cfg = get_flow_config()
    accounts = [a for a in get_flow_accounts() if a.get("enabled", True) and a.get("useImage", True)]
    if not accounts:
        raise RuntimeError("Chưa có tài khoản Flow nào đang Bật tạo Ảnh trong mục [Đấu Nối AI].")

    acc = accounts[0]
    model_name = model or cfg.get("model") or "BELUGA"
    aspect_enum = ASPECT_MAP_FLOW.get(aspect, "IMAGE_ASPECT_RATIO_LANDSCAPE")
    project_id = acc.get("projectId") or "d4c6417d-ccef-496f-9101-ae79dcaf50f7"
    token = acc.get("token") or ""
    profile_dir = acc.get("chromeProfile") or _find_chrome_profile_dir(acc.get("id"))
    if not profile_dir or not Path(profile_dir).is_dir():
        fb_dir = DATA_DIR / "flow_browser_profile"
        fb_dir.mkdir(parents=True, exist_ok=True)
        profile_dir = str(fb_dir)
    cookies = acc.get("cookies")

    # --- 1. Preferred: real browser inside flow.google.com -------------------
    if profile_dir:
        try:
            data = await _generate_flow_image_browser(
                prompt, aspect=aspect, model=model_name,
                project_id=project_id, profile_dir=profile_dir,
                cookies=cookies,
            )
            if data:
                return data
        except Exception as e:
            logger.warning(f"Flow browser generation failed: {e}")

    # --- 2. Fallback: direct REST -------------------------------------------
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
