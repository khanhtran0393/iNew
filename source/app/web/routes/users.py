import logging
from typing import Optional
from urllib.parse import urlencode, urlsplit
from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import User, Role
from app.web.templating import templates
from app.web.auth import get_current_user, require_roles, hash_password, verify_password, set_session_cookie
from app.services.user_accounts import delete_user_account
from app.services.passwords import replace_password

router = APIRouter(prefix="", tags=["users"])
logger = logging.getLogger(__name__)


def _require_password_origin(request: Request):
    origin = request.headers.get("origin")
    if not origin:
        return
    try:
        parsed = urlsplit(origin)
        if (parsed.scheme, parsed.netloc) == (request.url.scheme, request.url.netloc):
            return
    except ValueError:
        pass
    raise HTTPException(status_code=403, detail="Yêu cầu đổi mật khẩu phải được gửi từ iNew.")


@router.get("/users")
def users_view(
    request: Request,
    notice: str = "",
    error: str = "",
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    users = db.query(User).order_by(User.id.asc()).all()
    return templates.TemplateResponse(
        "users.html",
        {
            "request": request,
            "current_user": user,
            "users": users,
            "roles": [r.value for r in Role] if hasattr(Role, "__iter__") else ["admin", "lead", "editor", "viewer"],
            "notice": notice,
            "error": error,
        }
    )


@router.get("/users/me/password")
@router.get("/users/change-password")
@router.get("/change-password")
def change_password_page(
    request: Request,
    tg_token: Optional[str] = None,
    err: Optional[str] = None,
    ok: Optional[str] = None,
    user: User = Depends(get_current_user)
):
    tg_link = None
    tg_ttl = 30
    if tg_token:
        from app.config import settings
        bot_user = getattr(settings, "TELEGRAM_BOT_USERNAME", "") or "iNew_bot"
        tg_link = f"https://t.me/{bot_user}?start={tg_token}"
    return templates.TemplateResponse(
        "change_password.html",
        {
            "request": request,
            "current_user": user,
            "error": err,
            "success": ok,
            "tg_link": tg_link,
            "tg_ttl": tg_ttl,
        }
    )


@router.post("/users/create")
def create_user(
    username: str = Form(...),
    password: str = Form(...),
    full_name: str = Form(""),
    role_slug: Optional[str] = Form(None),
    role: Optional[str] = Form(None),
    telegram_user_id: Optional[str] = Form(None),
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    u_clean = username.strip().lower()
    existing = db.query(User).filter(User.username == u_clean).first()
    if not existing and u_clean and password:
        slug = (role_slug or role or "editor").strip().lower()
        role_obj = db.query(Role).filter_by(slug=slug).first()
        if not role_obj:
            role_obj = db.query(Role).filter_by(slug="editor").first()
        role_id = role_obj.id if role_obj else 2
        tg_uid = (telegram_user_id or "").strip() or None
        tg_id = int(tg_uid) if tg_uid and tg_uid.lstrip("-").isdigit() else None
        new_u = User(
            username=u_clean,
            password_hash=hash_password(password),
            full_name=full_name.strip() or u_clean,
            role_id=role_id,
            telegram_id=tg_id,
            telegram_user_id=tg_uid,
            is_active=True
        )
        db.add(new_u)
        db.commit()
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/toggle/{user_id}")
@router.post("/users/{user_id}/toggle")
def toggle_user(
    user_id: int,
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    target = db.query(User).filter(User.id == user_id).first()
    if target and target.id != user.id:
        target.is_active = not target.is_active
        db.commit()
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/reset_password/{user_id}")
@router.post("/users/{user_id}/reset-password")
def reset_user_password(
    request: Request,
    user_id: int,
    new_password: str = Form(""),
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    _require_password_origin(request)
    try:
        target = db.query(User).filter(User.id == user_id).first()
        if target is None:
            raise ValueError("Tài khoản không tồn tại hoặc đã được xóa.")
        username = target.username
        replace_password(db, target, new_password)
        response = RedirectResponse(url="/users?" + urlencode({
            "notice": f'Đã đặt lại mật khẩu cho tài khoản "{username}". Các phiên đăng nhập cũ đã kết thúc.'
        }), status_code=303)
        if target.id == user.id:
            # Bind the cookie to this transaction's password, before another
            # administrator can replace it after our commit.
            set_session_cookie(response, target)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return RedirectResponse(url="/users?" + urlencode({"error": str(exc)}), status_code=303)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to reset password for user %s (%s)", user_id, type(exc).__name__)
        return RedirectResponse(url="/users?" + urlencode({
            "error": "Chưa đặt lại được mật khẩu. Mật khẩu cũ được giữ nguyên; vui lòng thử lại."
        }), status_code=303)
    return response


@router.post("/users/{user_id}/delete")
def delete_user(
    request: Request,
    user_id: int,
    confirm_username: Optional[str] = Form(None),
    user: User = Depends(require_roles(["admin"])),
    db: Session = Depends(get_db)
):
    origin = request.headers.get("origin")
    if origin and (urlsplit(origin).scheme, urlsplit(origin).netloc) != (request.url.scheme, request.url.netloc):
        raise HTTPException(status_code=403, detail="Yêu cầu xóa phải được gửi từ iNew.")
    try:
        username = delete_user_account(db, user_id, user.id, confirm_username)
        db.commit()
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        return RedirectResponse(url="/users?" + urlencode({"error": str(exc)}), status_code=303)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Failed to delete user %s", user_id)
        return RedirectResponse(url="/users?" + urlencode({
            "error": "Chưa xóa được tài khoản. Dữ liệu đã được giữ nguyên; vui lòng thử lại."
        }), status_code=303)
    return RedirectResponse(url="/users?" + urlencode({"notice": f'Đã xóa tài khoản "{username}".'}), status_code=303)


@router.post("/users/me/password")
def change_own_password(
    request: Request,
    old_password: Optional[str] = Form(None),
    current_password: Optional[str] = Form(None),
    new_password: str = Form(""),
    new_password_confirm: Optional[str] = Form(None),
    confirm_password: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _require_password_origin(request)
    curr_pass = old_password if old_password is not None else (current_password or "")
    conf_pass = new_password_confirm if new_password_confirm is not None else (confirm_password or "")
    if new_password != conf_pass:
        return RedirectResponse(url="/change-password?err=M%E1%BA%ADt+kh%E1%BA%A9u+nh%E1%BA%ADp+l%E1%BA%A1i+kh%C3%B4ng+kh%E1%BB%9Bp", status_code=303)
    if not verify_password(user.password_hash, curr_pass):
        return RedirectResponse(url="/change-password?err=M%E1%BA%ADt+kh%E1%BA%A9u+c%C5%A9+kh%C3%B4ng+%C4%91%C3%BAng", status_code=303)

    user_id = user.id
    try:
        replace_password(db, user, new_password)
        response = RedirectResponse(url="/change-password?" + urlencode({
            "ok": "Đã đổi mật khẩu thành công. Các phiên đăng nhập cũ khác đã kết thúc."
        }), status_code=303)
        set_session_cookie(response, user)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return RedirectResponse(url="/change-password?" + urlencode({"err": str(exc)}), status_code=303)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed to change password for user %s (%s)", user_id, type(exc).__name__)
        return RedirectResponse(url="/change-password?" + urlencode({
            "err": "Chưa đổi được mật khẩu. Mật khẩu cũ được giữ nguyên; vui lòng thử lại."
        }), status_code=303)
    return response


@router.post("/users/me/telegram-link")
def link_own_telegram(
    telegram_user_id: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if telegram_user_id and telegram_user_id.strip():
        tid_str = telegram_user_id.strip()
        user.telegram_user_id = tid_str
        if tid_str.lstrip("-").isdigit():
            user.telegram_id = int(tid_str)
        db.commit()
        return RedirectResponse(url="/change-password?ok=%C4%90%C3%A3+li%C3%AAn+k%E1%BA%BFt+Telegram", status_code=303)
    else:
        from app.services.staff_notify import create_link_token
        tok = create_link_token(user.id)
        return RedirectResponse(url=f"/change-password?tg_token={tok}", status_code=303)


@router.post("/users/me/telegram-unlink")
def unlink_own_telegram(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user.telegram_user_id = None
    user.telegram_id = None
    db.commit()
    return RedirectResponse(url="/change-password?ok=%C4%90%C3%A3+h%E1%BB%A7y+li%C3%AAn+k%E1%BA%BFt+Telegram", status_code=303)
