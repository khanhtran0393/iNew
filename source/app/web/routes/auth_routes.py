from fastapi import APIRouter, Request, Form, Depends, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.database import get_db
from app.models import User
from app.init_db import verify_password
from app.web.templating import templates
from app.web.auth import set_session_cookie, clear_session_cookie, get_current_user_optional

router = APIRouter(prefix="", tags=["auth"])


@router.get("/auth/login")
@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db)):
    user = get_current_user_optional(request, db)
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@router.post("/auth/login")
@router.post("/login")
def login_submit(
    request: Request,
    response: Response,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db)
):
    clean_username = username.strip().lower()
    clean_pw = password.strip()

    # Look up user strictly by username (case-insensitive)
    user = db.query(User).filter(func.lower(User.username) == clean_username).first()

    # Strictly authenticate against hashed password in database and verify active status
    if not user or not bool(getattr(user, "is_active", False)) or not verify_password(user.password_hash, clean_pw):
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Tên đăng nhập hoặc mật khẩu không chính xác."
            }
        )

    resp = RedirectResponse(url="/dashboard", status_code=303)
    set_session_cookie(resp, user)
    return resp


@router.get("/auth/logout")
@router.get("/logout")
def logout(response: Response):
    resp = RedirectResponse(url="/auth/login", status_code=303)
    clear_session_cookie(resp)
    return resp
