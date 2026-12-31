"""OAuth clients for publishing. Keep client secrets and grants on the server."""
import base64
import hashlib
import json
import time
from urllib.parse import urlencode

import httpx

from app.models import AppSetting, PublishTarget
from app.services.security_crypto import encrypt_secret, decrypt_secret

# authorize, token, scopes, developer console
PROVIDERS = {
    "youtube": ("https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
                "https://www.googleapis.com/auth/youtube.readonly https://www.googleapis.com/auth/youtube.upload",
                "https://console.cloud.google.com/auth/clients"),
    "facebook": ("https://www.facebook.com/v25.0/dialog/oauth", "https://graph.facebook.com/v25.0/oauth/access_token",
                 "pages_show_list,pages_read_engagement,pages_manage_posts", "https://developers.facebook.com/apps/"),
    "tiktok": ("https://www.tiktok.com/v2/auth/authorize/", "https://open.tiktokapis.com/v2/oauth/token/",
               "user.info.basic,video.publish", "https://developers.tiktok.com/apps/"),
    "douyin": ("https://open.douyin.com/platform/oauth/connect/", "https://open.douyin.com/oauth/access_token/",
               "video.create", "https://open.douyin.com/"),
    "zalo": ("https://oauth.zaloapp.com/v4/oa/permission", "https://oauth.zaloapp.com/v4/oa/access_token",
             "", "https://developers.zalo.me/apps"),
}


class ConnectError(Exception):
    pass


def put(db, key, data):
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = encrypt_secret(json.dumps(data))


def config(db, platform):
    row = db.get(AppSetting, "social_client:" + platform)
    if not row:
        return {}
    try:
        return json.loads(decrypt_secret(row.value))
    except ValueError:
        return {}


def authorize(platform, cfg, state, verifier):
    url, _, scope, _ = PROVIDERS[platform]
    args = {"redirect_uri": cfg["redirect"], "state": state, "response_type": "code", "scope": scope}
    field = {"tiktok": "client_key", "douyin": "client_key", "zalo": "app_id"}.get(platform, "client_id")
    args[field] = cfg["id"]
    if platform in ("youtube", "zalo"):
        args["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        args["code_challenge_method"] = "S256"
    if platform == "youtube":
        args.update(access_type="offline", prompt="consent select_account")
    if platform == "zalo":
        args.pop("scope")
        args.pop("response_type")
    return url + "?" + urlencode(args)


def checked(response):
    if not response.is_success:
        raise ConnectError("Nền tảng từ chối yêu cầu. Kiểm tra ứng dụng, URL chuyển hướng và quyền đã cấp.")
    obj = response.json()
    if not isinstance(obj, dict) or obj.get("error") or obj.get("error_code"):
        raise ConnectError("Nền tảng không cấp quyền. Kiểm tra cấu hình và thử đăng nhập lại.")
    return obj


async def exchange(client, platform, cfg, *, code=None, verifier=None, refresh=None):
    url = PROVIDERS[platform][1]
    headers = {}
    data = {"client_id": cfg["id"], "client_secret": cfg["secret"]}
    if refresh:
        data.update(grant_type="refresh_token", refresh_token=refresh)
    else:
        data.update(code=code, redirect_uri=cfg["redirect"], grant_type="authorization_code")
    if platform in ("youtube", "zalo") and not refresh:
        data["code_verifier"] = verifier
    if platform in ("tiktok", "douyin"):
        data["client_key"] = data.pop("client_id")
    if platform == "douyin":
        data.pop("redirect_uri", None)
        if refresh:
            url = "https://open.douyin.com/oauth/refresh_token/"
            data.pop("client_secret")
    if platform == "zalo":
        data["app_id"] = data.pop("client_id")
        headers["secret_key"] = data.pop("client_secret")
        data.pop("redirect_uri", None)
    if platform == "facebook":
        data.pop("grant_type")
    result = checked(await client.post(url, data=data, headers=headers))
    if platform == "facebook" and result.get("access_token"):
        result = checked(await client.post(url, data={
            "grant_type": "fb_exchange_token", "client_id": cfg["id"],
            "client_secret": cfg["secret"], "fb_exchange_token": result["access_token"],
        }))
    if platform == "douyin":
        result = result.get("data", {})
    if not result.get("access_token") or result.get("error_code"):
        raise ConnectError("Không lấy được quyền truy cập từ nền tảng.")
    granted = set(str(result.get("scope", "")).replace(",", " ").split())
    needed = set(PROVIDERS[platform][2].replace(",", " ").split())
    if granted and not needed.issubset(granted):
        raise ConnectError("Tài khoản chưa cấp đủ quyền đăng và kiểm tra kênh.")
    grant = {"access_token": result["access_token"], "client": cfg["id"]}
    if result.get("expires_in"):
        grant["expires_at"] = int(time.time()) + int(result["expires_in"])
    if result.get("refresh_token") or refresh:
        grant["refresh_token"] = result.get("refresh_token") or refresh
    if result.get("open_id"):
        grant["open_id"] = result["open_id"]
    return grant


async def identity(client, platform, grant, expected):
    headers = {"Authorization": "Bearer " + grant["access_token"]}
    if platform == "facebook":
        if not expected.isdigit():
            raise ConnectError("Cần Page ID dạng số trước khi kết nối Facebook.")
        page = checked(await client.get("https://graph.facebook.com/v25.0/" + expected,
                                        params={"fields": "id,name,access_token"}, headers=headers))
        if str(page.get("id")) != expected or not page.get("access_token"):
            raise ConnectError("Tài khoản chưa được phép đăng lên Fanpage này.")
        grant["access_token"] = page["access_token"]
        return expected, page.get("name")
    if platform == "youtube":
        channels = checked(await client.get("https://www.googleapis.com/youtube/v3/channels",
                           params={"part": "id,snippet", "mine": "true"}, headers=headers)).get("items", [])
        matches = [c for c in channels if c["id"] == expected] or channels
        if len(matches) != 1:
            raise ConnectError("Chọn đúng một kênh YouTube khi đăng nhập.")
        return matches[0]["id"], matches[0]["snippet"]["title"]
    if platform == "zalo":
        oa = checked(await client.get("https://openapi.zalo.me/v2.0/oa/getoa",
                                      headers={"access_token": grant["access_token"]}))["data"]
        return str(oa.get("oa_id") or ""), oa.get("name")
    return grant.get("open_id"), None


async def refresh_if_needed(db, target):
    if not target.access_token or target.platform not in PROVIDERS:
        return
    old = target.access_token
    raw = decrypt_secret(old)
    if not raw.startswith("{"):
        return
    grant = json.loads(raw)
    if not isinstance(grant, dict) or not grant.get("client") or not grant.get("expires_at") or grant["expires_at"] > time.time() + 120:
        return
    cfg = config(db, target.platform)
    if not grant.get("refresh_token") or cfg.get("id") != grant["client"]:
        raise ConnectError("Quyền đã hết hạn. Hãy đăng nhập lại kênh.")
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        updated = await exchange(client, target.platform, cfg, refresh=grant["refresh_token"])
    if updated.get("open_id") and updated["open_id"] != target.target_id:
        raise ConnectError("Tài khoản cấp lại quyền không khớp.")
    grant.pop("expires_at", None)
    grant.update(updated)
    changed = db.query(PublishTarget).filter_by(id=target.id, access_token_encrypted=old).update(
        {"access_token_encrypted": encrypt_secret(json.dumps(grant))}, synchronize_session=False)
    db.commit()
    db.refresh(target)
    if not changed:
        raise ConnectError("Cấu hình đã thay đổi trong khi gia hạn. Hãy thử lại.")
