"""Browser-based channel authorization for the single-process desktop launcher."""
import json
import secrets
import time
from urllib.parse import urlsplit, urlencode

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response, HTMLResponse
from html import escape

from app.database import get_db
from app.models import PublishTarget
from app.services import social_oauth as oauth
from app.services.platform_uploads import _public_https_url
from app.services.publish_platforms import target_options
from app.services.security_crypto import encrypt_secret
from app.web.auth import require_admin

router = APIRouter(prefix="/settings/oauth", tags=["settings"])
_pending = {}


def local(request, platform):
    if request.url.hostname not in ("localhost", "127.0.0.1") or platform not in oauth.PROVIDERS:
        raise HTTPException(400, "Mở iNew trên localhost hoặc 127.0.0.1 để kết nối.")
    return str(request.base_url).rstrip("/") + "/settings/oauth/" + platform + "/callback"


def check(request):
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(400, "Hãy mở biểu mẫu từ trang iNew.")


def back(message, success=False):
    query = urlencode({"publish_notice" if success else "publish_error": message})
    return RedirectResponse("/settings/ai?" + query + "#publish-channels", 303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def cards(db, request):
    result = {}
    for p, (_, _, scope, console) in oauth.PROVIDERS.items():
        cfg = oauth.config(db, p)
        default = str(request.base_url).rstrip("/") + "/settings/oauth/" + p + "/callback"
        result[p] = dict(ready=bool(cfg), client=cfg.get("id", ""), scope=scope, console=console,
                         redirect=cfg.get("redirect", "" if p == "tiktok" else default))
    return result


@router.post("/{platform}/setup")
def setup(platform: str, request: Request, client_id: str = Form(...), client_secret: str = Form(""),
          redirect: str = Form(...), user=Depends(require_admin), db=Depends(get_db)):
    check(request)
    callback = local(request, platform)
    client_id, redirect = client_id.strip(), redirect.strip()
    if (redirect != callback or platform == "tiktok") and (
            not _public_https_url(redirect) or "?" in redirect or "#" in redirect):
        return back("Cần URL HTTPS của trang chuyển hướng do bạn quản lý hoặc địa chỉ cục bộ được hỗ trợ.")
    cfg = oauth.config(db, platform)
    secret = client_secret.strip() or (cfg.get("secret") if client_id == cfg.get("id") else None)
    if not client_id or not secret:
        return back("Cần ID và khóa bí mật của cùng ứng dụng.")
    oauth.put(db, "social_client:" + platform, dict(id=client_id, secret=secret, redirect=redirect))
    db.commit()
    return back("Đã lưu ứng dụng " + platform + ". Chọn Đăng nhập & Kết nối tài khoản.", True)


@router.get("/{platform}/relay")
def relay(platform: str, request: Request, user=Depends(require_admin)):
    callback = local(request, platform)
    html = """<!doctype html><meta charset=utf-8><meta name="referrer" content="no-referrer">
<title>iNew OAuth</title><script>
const url=new URL(%s), params=new URLSearchParams(location.search);
for (const key of ['code','state','error']) if(params.has(key))url.searchParams.set(key,params.get(key));
history.replaceState(null,'',location.pathname);
if(params.has('state'))location.replace(url.href);
</script>Quay lại iNew để kết nối nếu trình duyệt không chuyển hướng.""" % json.dumps(callback)
    return Response(html, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="inew-{platform}.html"'})


def reserve(request, user, data):
    now = time.monotonic()
    for key in list(_pending):
        if _pending[key]["until"] < now:
            _pending.pop(key)
    state = secrets.token_urlsafe(32)
    _pending[state] = dict(data, until=now + 600, user=user.id,
                           session=request.cookies.get("inew_session"))
    return state


def take(request, user, state, platform, step):
    info = _pending.get(state)
    if (not info or info["until"] < time.monotonic() or info["user"] != user.id
            or info["platform"] != platform or info["step"] != step
            or not info["session"] or info["session"] != request.cookies.get("inew_session")):
        return None
    return _pending.pop(state, None)


@router.post("/{platform}/connect")
async def connect(platform: str, request: Request, channel: int = Form(...), avatar: str = Form(""),
                  privacy: str = Form("private"), user=Depends(require_admin), db=Depends(get_db)):
    check(request)
    local(request, platform)
    cfg = oauth.config(db, platform)
    target = db.get(PublishTarget, channel)
    if not cfg:
        return back("Chưa thiết lập ứng dụng " + platform + ". Mở Thiết lập OAuth một lần.")
    if cfg["redirect"].startswith("http:") and cfg["redirect"] != local(request, platform):
        return back("Địa chỉ iNew khác URL đã lưu. Mở lại bằng đúng địa chỉ đã đăng ký.")
    if not target or target.platform != platform or target_options(target).get("archived"):
        return back("Kênh không còn phù hợp.")
    if platform == "zalo" and not _public_https_url(avatar.strip()):
        return back("Nhập URL ảnh đại diện HTTPS công khai cho Zalo OA.")
    if privacy not in ("private", "unlisted", "public"):
        return back("Kiểm tra quyền riêng tư.")
    verifier = secrets.token_urlsafe(48)
    state = reserve(request, user, dict(step="connect", platform=platform, channel=channel,
                    expected=target.target_id, stamp=str(target.updated_at), verifier=verifier,
                    privacy=privacy, avatar=avatar.strip(), client=cfg["id"], redirect=cfg["redirect"]))
    return RedirectResponse(oauth.authorize(platform, cfg, state, verifier), 303,
                            headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


@router.get("/{platform}/callback")
async def callback(platform: str, request: Request, state: str = "", code: str = "", error: str = "",
                   user=Depends(require_admin), db=Depends(get_db)):
    local(request, platform)
    info = take(request, user, state, platform, "connect")
    if not info:
        return back("Phiên OAuth không hợp lệ hoặc đã hết hạn. Mở lại từ iNew.")
    if error or not code:
        return back("Chưa cấp quyền. Cấu hình kênh được giữ nguyên.")
    cfg = oauth.config(db, platform)
    if cfg.get("id") != info["client"] or cfg.get("redirect") != info["redirect"]:
        return back("Ứng dụng đã thay đổi. Hãy đăng nhập lại.")
    db.commit()
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            grant = await oauth.exchange(client, platform, cfg, code=code, verifier=info["verifier"])
            identity, name = await oauth.identity(client, platform, grant, info["expected"])
        if not isinstance(identity, str) or not identity.strip() or len(identity) > 255:
            return back("Nền tảng chưa trả về ID kênh.")
    except oauth.ConnectError as exc:
        return back(str(exc))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return back("Không xác minh được kênh. Kiểm tra quyền và kết nối rồi thử lại.")
    if platform == "zalo":
        grant["avatar_url"] = info["avatar"]
    if platform == "youtube":
        grant["privacy_status"] = info["privacy"]
    info.update(identity=identity, name=str(name or platform)[:150], token=encrypt_secret(json.dumps(grant)))
    if identity != info["expected"]:
        info["step"] = "confirm"
        key = reserve(request, user, info)
        return HTMLResponse(f"""<!doctype html><meta charset=utf-8><title>iNew · Xác nhận kênh</title>
        <main style="max-width:540px;margin:10vh auto;font:17px/1.6 system-ui"><h2>Xác nhận kênh {escape(platform)}</h2>
        <p>{escape(info['name'])} · {escape(identity)}</p>
        <p>ID khác kênh đã lưu. iNew sẽ tạo kênh mới đang bật và giữ nguyên kênh cũ.
        Nếu đã bật tự động đăng, kênh mới có thể nhận video của bài đã duyệt.</p>
        <form method=post action="/settings/oauth/{platform}/confirm">
        <input type=hidden name=state value="{key}"><button>Thêm kênh đã cấp quyền</button>
        <a href="/settings/ai#publish-channels">Hủy</a></form></main>""",
        # Preserve Origin for the confirmation POST without leaking code or state in Referer.
        headers={"Cache-Control": "no-store", "Referrer-Policy": "strict-origin", "X-Frame-Options": "DENY"})
    return save(db, info)


@router.post("/{platform}/confirm")
async def confirm(platform: str, request: Request, state: str = Form(...),
                  user=Depends(require_admin), db=Depends(get_db)):
    check(request)
    local(request, platform)
    info = take(request, user, state, platform, "confirm")
    return save(db, info) if info else back("Phiên xác nhận đã hết hạn.")


def save(db, info):
    platform = info["platform"]
    target = db.get(PublishTarget, info["channel"])
    if (not target or str(target.updated_at) != info["stamp"] or target.platform != platform
            or target.target_id != info["expected"] or oauth.config(db, platform).get("id") != info["client"]):
        return back("Kênh đã thay đổi. Hãy kết nối lại.")
    if info["identity"] != target.target_id:
        if db.query(PublishTarget).filter_by(platform=platform, target_id=info["identity"]).first():
            return back("Kênh này đã tồn tại. Hãy đăng nhập từ thẻ kênh tương ứng.")
        target = PublishTarget(name=info["name"], platform=platform, target_id=info["identity"], is_active=True)
        db.add(target)
    options = target_options(target)
    options["publish_mode"] = "automatic"
    target.extra_config = json.dumps(options)
    target.access_token = info["token"]
    db.commit()
    return back("Đã kết nối " + info["name"] + ". Quyền đăng sẽ được kiểm tra khi xuất bản.", True)
