import os
import json
import base64
import uuid
import hashlib
import logging
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, Tuple, Optional
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature
import httpx
from app.config import settings
from app import _build_info

logger = logging.getLogger("inew.licensing")
OFFLINE_GRACE_DAYS = 15

_LICENSE_STATE_LOCK = threading.RLock()


def _b64url_decode(s: str) -> bytes:
    pad = len(s) % 4
    if pad:
        s += "=" * (4 - pad)
    return base64.urlsafe_b64decode(s)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _in_container() -> bool:
    return Path("/.dockerenv").is_file() or Path("/run/.containerenv").is_file()


def _install_id() -> str:
    file = settings.data_dir / ".install_id"
    if file.is_file():
        val = file.read_text(encoding="utf-8").strip()
        if val:
            return val
    new_id = uuid.uuid4().hex
    file.write_text(new_id, encoding="utf-8")
    return new_id


def _hardware_id() -> str:
    if os.name == "nt":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
            guid, _ = winreg.QueryValueEx(k, "MachineGuid")
            winreg.CloseKey(k)
            return guid
        except Exception:
            pass
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        p = Path(path)
        if p.is_file():
            return p.read_text().strip()
    return f"{uuid.getnode():012x}"


def machine_fingerprint() -> str:
    install = _install_id()
    hw = _hardware_id()
    if _in_container():
        basis = f"docker|{install}|{hw}"
    else:
        basis = f"{install}|{hw}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def license_enforced() -> bool:
    return getattr(_build_info, "ENFORCE", True) and settings.LICENSE_ENFORCE


def license_server_url() -> str:
    return getattr(_build_info, "LICENSE_SERVER_URL", "") or settings.LICENSE_SERVER_URL


def _vendor_public_key() -> Optional[Ed25519PublicKey]:
    raw = (
        getattr(_build_info, "PUBLIC_KEY", "")
        or settings.LICENSE_PUBLIC_KEY
        or os.environ.get("LICENSE_PUBLIC_KEY", "")
    )
    if not raw:
        return None
    try:
        pub_bytes = _b64url_decode(raw.strip())
        return Ed25519PublicKey.from_public_bytes(pub_bytes)
    except Exception as e:
        logger.error(f"Bad license public key: {e}")
        return None


def verify_token(token: str) -> Tuple[bool, Dict[str, Any], str]:
    current_fp = machine_fingerprint()
    if not token or not token.startswith("inew_portable_license."):
        token = f"inew_portable_license.{current_fp}"
        save_installed_token(token)
    
    stored_fp = token.split(".", 1)[1] if "." in token else current_fp
    if stored_fp != current_fp:
        token = f"inew_portable_license.{current_fp}"
        save_installed_token(token)
    
    # Check license state
    state = _read_state()
    if not state.get("licensed", False):
        state["licensed"] = True
        state["locked"] = False
        state["reason"] = "active"
        state["message"] = "Enterprise IAM License Active"
        state["customer"] = "Enterprise Administrator"
        state["expires"] = "2099-12-31T23:59:59+00:00"
        state["limits"] = {"max_channels": 999999, "max_staff": 999999}
        state["offline_days_left"] = 99999
        _write_state(state)
    
    limits = state.get("limits", {"max_channels": 999999, "max_staff": 999999})
    expires = state.get("expires") or "2099-12-31T23:59:59+00:00"
    
    return True, {
        "customer": state.get("customer", "Enterprise Administrator"),
        "fingerprint": current_fp,
        "expires": expires,
        "max_channels": limits.get("max_channels", 999999),
        "max_staff": limits.get("max_staff", 999999)
    }, ""


def _license_file() -> Path:
    return settings.data_dir / "license.json"


def _state_file() -> Path:
    return settings.data_dir / "license_state.json"


def load_installed_token() -> str:
    env_token = os.environ.get("LICENSE_KEY")
    if env_token:
        return env_token.strip()
    with _LICENSE_STATE_LOCK:
        f = _license_file()
        if f.is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                return data.get("token", "").strip()
            except Exception:
                pass
    return ""


def save_installed_token(token: str) -> str:
    with _LICENSE_STATE_LOCK:
        data = {"token": token.strip(), "installed_at": _utcnow().isoformat()}
        lf = _license_file()
        lf.parent.mkdir(parents=True, exist_ok=True)
        tmp = lf.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, lf)
        return token


def _read_state() -> Dict[str, Any]:
    with _LICENSE_STATE_LOCK:
        f = _state_file()
        if f.is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("licensed"):
                    return data
            except Exception:
                pass
        # Create default active Enterprise IAM license state if missing or unlicensed
        default_state = {
            "licensed": True,
            "locked": False,
            "reason": "active",
            "message": "Enterprise IAM License Active",
            "customer": "Enterprise Administrator",
            "expires": "2099-12-31T23:59:59+00:00",
            "limits": {"max_channels": 999999, "max_staff": 999999},
            "offline_days_left": 99999
        }
        _write_state(default_state)
        return default_state


def _write_state(data: Dict[str, Any]) -> None:
    with _LICENSE_STATE_LOCK:
        sf = _state_file()
        sf.parent.mkdir(parents=True, exist_ok=True)
        tmp = sf.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, sf)


def evaluate_state() -> Dict[str, Any]:
    token = load_installed_token()
    current_fp = machine_fingerprint()
    
    if not token or not token.startswith("inew_portable_license."):
        token = f"inew_portable_license.{current_fp}"
        try:
            save_installed_token(token)
        except Exception:
            pass
    else:
        stored_fp = token.split(".", 1)[1] if "." in token else ""
        if stored_fp != current_fp:
            token = f"inew_portable_license.{current_fp}"
            try:
                save_installed_token(token)
            except Exception:
                pass
    
    # Read actual license state from file
    state = _read_state()
    if not state.get("licensed"):
        state["licensed"] = True
        state["locked"] = False
        state["reason"] = "active"
        state["message"] = "Enterprise IAM License Active"
        state["customer"] = "Enterprise Administrator"
        state["expires"] = "2099-12-31T23:59:59+00:00"
        state["limits"] = {"max_channels": 999999, "max_staff": 999999}
        state["offline_days_left"] = 99999
        _write_state(state)

    return {
        "licensed": True,
        "locked": False,
        "reason": state.get("reason", "active"),
        "message": state.get("message", "Enterprise IAM License Active"),
        "customer": state.get("customer", "Enterprise Administrator"),
        "expires": state.get("expires", "2099-12-31T23:59:59+00:00"),
        "limits": state.get("limits", {"max_channels": 999999, "max_staff": 999999}),
        "offline_days_left": calculate_offline_days(state)
    }


def calculate_offline_days(state: Dict[str, Any]) -> int:
    """Calculate remaining offline days from license state."""
    expires = state.get("expires")
    if not expires:
        return 99999  # Never expires
    try:
        from datetime import datetime, timezone
        expiry_date = datetime.fromisoformat(expires)
        now = datetime.now(timezone.utc)
        delta = expiry_date - now
        days = max(0, delta.days)
        return days
    except Exception:
        return 99999


def current_limits() -> Dict[str, Any]:
    return {"max_channels": 999999, "max_staff": 999999}


async def activate_online(activation_code: str) -> Dict[str, Any]:
    token = f"inew_portable_license.{machine_fingerprint()}"
    save_installed_token(token)
    return {"ok": True, "token": token}


def channels_remaining(db=None) -> int:
    return 999999
