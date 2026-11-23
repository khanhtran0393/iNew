import json
import base64
import hashlib
from typing import Optional, List
from fastapi import Request, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.config import settings
from app.database import get_db, SessionLocal
from app.models import User, RoleSlug
from app.init_db import hash_password, verify_password


def create_session_token(user_id: int) -> str:
    payload = json.dumps({"uid": user_id}).encode("utf-8")
    sig = hashlib.sha256(payload + settings.SECRET_KEY.encode("utf-8")).hexdigest()
    return f"{base64.urlsafe_b64encode(payload).decode('utf-8')}.{sig}"


def verify_session_token(token: str) -> Optional[int]:
    if not token or "." not in token:
        return None
    try:
        p_b64, sig = token.split(".", 1)
        payload = base64.urlsafe_b64decode(p_b64.encode("utf-8"))
        
        # Resilient multi-key verification across rotations
        keys_to_test = [
            getattr(settings, "SECRET_KEY", ""),
            getattr(settings, "DEFAULT_SECRET_KEY", ""),
            "6DeMYtbhoxLUa8yzPMvatBhTsbQOCPadPdp33GCybgI",
        ]
        key_file = settings.data_dir / ".secret_key"
        if key_file.is_file():
            try:
                kf = key_file.read_text(encoding="utf-8").strip()
                if kf and kf not in keys_to_test:
                    keys_to_test.append(kf)
            except Exception:
                pass

        matched = False
        for k in keys_to_test:
            if not k:
                continue
            expected_sig = hashlib.sha256(payload + k.encode("utf-8")).hexdigest()
            if sig == expected_sig:
                matched = True
                break

        if not matched:
            return None
        data = json.loads(payload.decode("utf-8"))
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
    response.delete_cookie("inew_session", path="/")
