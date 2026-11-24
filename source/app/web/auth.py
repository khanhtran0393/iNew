import json
import base64
import hashlib
import hmac
import time
import secrets
from pathlib import Path
from typing import Optional, List, Dict, Any
from fastapi import Request, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db, SessionLocal
from app.models import User, RoleSlug
from app.init_db import hash_password, verify_password

SESSION_TTL_SECONDS = 7 * 86400

RETIRED_KEYS = {
    "6DeMYtbhoxLUa8yzPMvatBhTsbQOCPadPdp33GCybgI",
    "ak-news-super-secret-key-change-in-production-2026",
    "inew-secure-default-secret-token-key-2026",
}


def _get_signing_keys() -> List[str]:
    """
    Returns valid secret keys for session HMAC signing and verification.
    Strictly eliminates any hardcoded backdoors and retired keys.
    Prioritizes settings.SECRET_KEY (if non-retired), then .secret_key file,
    generating and persisting a cryptographically secure 256-bit key if none exists
    or if the persisted key is in RETIRED_KEYS.
    """
    keys: List[str] = []

    # 1. Primary configured secret
    sk = getattr(settings, "SECRET_KEY", None)
    if sk:
        sk_str = str(sk).strip()
        if sk_str and sk_str not in RETIRED_KEYS:
            keys.append(sk_str)

    # 2. Persisted secret key file
    try:
        data_dir = getattr(settings, "data_dir", Path("data"))
        candidate_dirs = [data_dir]
        if Path("data") not in candidate_dirs:
            candidate_dirs.append(Path("data"))

        for c_dir in candidate_dirs:
            key_file = c_dir / ".secret_key"
            if key_file.is_file():
                kf = key_file.read_text(encoding="utf-8").strip()
                if kf in RETIRED_KEYS:
                    fresh_key = secrets.token_urlsafe(32)
                    key_file.write_text(fresh_key, encoding="utf-8")
                    if fresh_key not in keys:
                        keys.append(fresh_key)
                elif kf and kf not in RETIRED_KEYS and kf not in keys:
                    keys.append(kf)
            elif not keys and c_dir.exists():
                c_dir.mkdir(parents=True, exist_ok=True)
                fresh_key = secrets.token_urlsafe(32)
                key_file.write_text(fresh_key, encoding="utf-8")
                keys.append(fresh_key)
    except Exception:
        pass

    # 3. Default secret key from settings if present, non-retired, and distinct
    dsk = getattr(settings, "DEFAULT_SECRET_KEY", None)
    if dsk:
        dsk_str = str(dsk).strip()
        if dsk_str and dsk_str not in RETIRED_KEYS and dsk_str not in keys:
            keys.append(dsk_str)

    # 4. Filter out any retired keys
    keys = [k for k in keys if k and k not in RETIRED_KEYS]

    # 5. If no valid key is present, generate and persist a fresh random key via secrets.token_urlsafe(32)
    if not keys:
        fresh_key = secrets.token_urlsafe(32)
        try:
            data_dir = getattr(settings, "data_dir", Path("data"))
            data_dir.mkdir(parents=True, exist_ok=True)
            key_file = data_dir / ".secret_key"
            key_file.write_text(fresh_key, encoding="utf-8")
        except Exception:
            pass
        keys.append(fresh_key)

    return [k for k in keys if k and k not in RETIRED_KEYS]


def create_session_token(user_id: int, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    now = int(time.time())
    payload = {
        "uid": user_id,
        "iat": now,
        "exp": now + ttl_seconds
    }
    payload_bytes = json.dumps(payload, separators=(',', ':')).encode("utf-8")
    keys = _get_signing_keys()
    sig = hmac.new(keys[0].encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"{base64.urlsafe_b64encode(payload_bytes).decode('utf-8')}.{sig}"


def verify_session_token(token: str) -> Optional[int]:
    if not token or "." not in token:
        return None
    try:
        p_b64, sig = token.split(".", 1)
        p_b64_padded = p_b64 + "=" * (-len(p_b64) % 4)
        payload_bytes = base64.urlsafe_b64decode(p_b64_padded.encode("utf-8"))

        # Explicitly reject any token verified against any known retired or compromised keys
        for rk in RETIRED_KEYS:
            if not rk:
                continue
            rk_bytes = rk.encode("utf-8")
            expected_hmac = hmac.new(rk_bytes, payload_bytes, hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig, expected_hmac):
                return None
            expected_legacy = hashlib.sha256(payload_bytes + rk_bytes).hexdigest()
            if hmac.compare_digest(sig, expected_legacy):
                return None

        keys = _get_signing_keys()
        matched = False
        for k in keys:
            if not k or k in RETIRED_KEYS:
                continue
            # Timing-safe HMAC-SHA256 signature verification
            expected_hmac = hmac.new(k.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig, expected_hmac):
                matched = True
                break
            # Backward compatibility check for legacy SHA-256 tokens during upgrade
            expected_legacy = hashlib.sha256(payload_bytes + k.encode("utf-8")).hexdigest()
            if hmac.compare_digest(sig, expected_legacy):
                matched = True
                break

        if not matched:
            return None

        data = json.loads(payload_bytes.decode("utf-8"))
        # Validate expiration timestamp (exp)
        exp = data.get("exp")
        if exp is not None and time.time() > float(exp):
            return None

        return data.get("uid")
    except Exception:
        return None


def get_current_user_optional(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    token = request.cookies.get("inew_session")
    if not token:
        auth_hdr = request.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
        elif auth_hdr:
            token = auth_hdr.strip()
        elif request.headers.get("x-session-token"):
            token = request.headers.get("x-session-token", "").strip()

    uid = verify_session_token(token)
    if not uid:
        return None
    user = db.query(User).filter(User.id == uid).first()
    if not user or not getattr(user, "is_active", True):
        return None
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user_optional(request, db)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Vui lòng đăng nhập")
    return user


def require_roles(allowed_slugs: List[str]):
    def checker(user: User = Depends(get_current_user)) -> User:
        slug = ""
        if hasattr(user, "role") and user.role:
            slug = getattr(user.role, "slug", "") or str(user.role)
        if slug not in allowed_slugs:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Không có quyền truy cập")
        return user
    return checker


def require_editor(user: User = Depends(get_current_user)) -> User:
    slug = ""
    if hasattr(user, "role") and user.role:
        slug = getattr(user.role, "slug", "") or str(user.role)
    if slug not in ("admin", "lead", "editor"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Không có quyền biên tập")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    slug = ""
    if hasattr(user, "role") and user.role:
        slug = getattr(user.role, "slug", "") or str(user.role)
    if slug != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Yêu cầu quyền Quản trị viên (Admin)")
    return user


def user_is_admin(user: User) -> bool:
    if not user:
        return False
    slug = ""
    if hasattr(user, "role") and user.role:
        slug = getattr(user.role, "slug", "") or str(user.role)
    return slug == "admin"


def set_session_cookie(response, user):
    token = create_session_token(user.id)
    response.set_cookie(
        "inew_session",
        token,
        httponly=True,
        max_age=86400 * 7,
        path="/",
        samesite="lax",
        secure=getattr(settings, "COOKIE_SECURE", False)
    )


def clear_session_cookie(response):
    response.delete_cookie("inew_session", path="/", httponly=True, samesite="lax")
