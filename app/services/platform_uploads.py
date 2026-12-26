"""Official video upload protocols, with explicit non-published states.

The caller owns authorization, persistence and per-post consent. No provider
response body, upload URL or credential is copied into an error message.
"""
import asyncio
import ipaddress
import json
import math
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

UPLOAD_URLS = {
    "youtube": "https://studio.youtube.com",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
    "douyin": "https://creator.douyin.com/creator-micro/content/upload",
    "zalo": "https://oa.zalo.me/manage/content/article/",
}
_TIKTOK_ROOT = "https://open.tiktokapis.com/v2/post/publish"
_DOUYIN_ROOT = "https://open.douyin.com/api/douyin/v1/video"
_ZALO_ROOT = "https://openapi.zalo.me/v2.0/article"
_PRIVACY = {"PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"}


def tiktok_upload_chunks(size: int) -> list[tuple[int, int]]:
    """Partition using the documented floor(size/chunk_size) chunk contract."""
    if size <= 0 or size > 4 * 1024 * 1024 * 1024:
        raise ValueError("Kích thước video TikTok không hợp lệ.")
    count = max(1, math.ceil(size / (64 * 1024 * 1024)))
    chunk_size = size // count
    return [(index * chunk_size, size - index * chunk_size if index == count - 1 else chunk_size) for index in range(count)]


def _mime_type(path: Path) -> str:
    return {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".avi": "video/x-msvideo"}.get(path.suffix.lower(), "application/octet-stream")


def _utf16_caption(value: str, limit: int = 2200) -> str:
    # TikTok's caption limit counts UTF-16 code units rather than Python chars.
    return value.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore")


def _tiktok_caption(title: str, description: str, options: dict[str, Any]) -> str:
    """Honor the complete caption edited for this post, without appending text."""
    if "title" in options:
        caption = options["title"]
        if not isinstance(caption, str) or not caption.strip():
            raise ValueError("Nội dung TikTok đã chỉnh sửa không được để trống.")
        if len(caption.encode("utf-16-le")) > 4400:
            raise ValueError("Nội dung TikTok tối đa 2200 ký tự UTF-16.")
        return caption
    return _utf16_caption(title + "\n" + description)


def parse_access_token(raw: str) -> tuple[str, dict[str, Any]]:
    """Accept a bearer token or OAuth JSON; never return secrets in errors."""
    if raw is not None and not isinstance(raw, str):
        raise ValueError("Access Token phải là chuỗi hoặc OAuth JSON.")
    value = (raw or "").strip()
    options = {}
    if value.startswith(("{", "[")):
        try:
            data = json.loads(value)
        except (TypeError, ValueError):
            raise ValueError("Thông tin OAuth JSON không hợp lệ.") from None
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"].strip():
            raise ValueError("Thông tin OAuth cần access_token dạng chuỗi.")
        value = data["access_token"].strip()
        options = {k: v for k, v in data.items() if k != "access_token"}
    if any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError("Access Token chứa khoảng trắng hoặc ký tự không hợp lệ.")
    return value, options


def _result(status: str, message: str, **kwargs: Any) -> dict[str, Any]:
    return {"ok": status == "success", "status": status, "message": message, **kwargs}


def _manual(platform: str, message: str) -> dict[str, Any]:
    return _result("manual_ready", message, upload_url=UPLOAD_URLS.get(platform, ""), published_url="")


def _pending(platform: str, message: str, state: dict[str, Any], *, platform_post_id: str = "") -> dict[str, Any]:
    from app.services.security_crypto import encrypt_secret
    # Provider upload/verification tickets can authorize an unfinished action.
    # Persist only encrypted state; API callers must not expose this field.
    resume_state = encrypt_secret(json.dumps({"platform": platform, **state}, ensure_ascii=False))
    return _result("processing", message, platform_post_id=platform_post_id, published_url="", indeterminate=True, resume_state=resume_state)


class _UploadFailure(Exception):
    def __init__(self, message: str, *, indeterminate: bool = False):
        super().__init__(message)
        self.indeterminate = indeterminate


def _failure_result(exc: _UploadFailure, *, checking_status: bool) -> dict[str, Any]:
    # A failed status lookup proves nothing about an already accepted upload.
    # In particular, expired authorization must never reopen the upload lock.
    return _result("processing" if checking_status else "failed", str(exc),
                   indeterminate=checking_status or exc.indeterminate)


def _youtube_upload_result(resource: dict[str, Any]) -> dict[str, Any]:
    video_id = resource.get("id")
    if not isinstance(video_id, str) or not video_id:
        raise _UploadFailure("YouTube chưa trả Video ID; chưa xác nhận đã đăng.", indeterminate=True)
    metadata = resource.get("status")
    status = metadata.get("uploadStatus") if isinstance(metadata, dict) else None
    if status == "processed":
        return _result("success", "YouTube đã xác nhận xử lý video; quyền hiển thị theo cấu hình tài khoản.",
                       platform_post_id=video_id, published_url=f"https://www.youtube.com/watch?v={video_id}", indeterminate=False)
    if status in ("failed", "rejected", "deleted"):
        return _result("failed", "YouTube báo video thất bại, bị từ chối hoặc đã xóa.",
                       platform_post_id=video_id, published_url="", indeterminate=False)
    return _result("processing", "YouTube đã tiếp nhận video và trả Video ID, còn đang xử lý; chưa xác nhận hoàn tất.",
                   platform_post_id=video_id, published_url="", indeterminate=True)


def _provider_json(response: httpx.Response, provider: str) -> dict[str, Any]:
    if not 200 <= response.status_code < 300:
        raise _UploadFailure(f"{provider} trả HTTP {response.status_code}; kiểm tra quyền và nhật ký nền tảng.", indeterminate=response.status_code >= 500)
    try:
        data = response.json()
    except ValueError:
        raise _UploadFailure(f"{provider} trả phản hồi không hợp lệ; chưa xác nhận đã đăng.", indeterminate=True) from None
    if not isinstance(data, dict):
        raise _UploadFailure(f"{provider} trả phản hồi không hợp lệ; chưa xác nhận đã đăng.", indeterminate=True)
    return data


def _success_data(response: httpx.Response, provider: str) -> dict[str, Any]:
    payload = _provider_json(response, provider)
    if provider == "TikTok":
        error = payload.get("error")
        if not isinstance(error, dict) or error.get("code") != "ok":
            raise _UploadFailure("TikTok chưa chấp nhận yêu cầu; kiểm tra quyền đăng, hạn mức và quyền riêng tư.")
    elif provider == "Douyin":
        data, extra = payload.get("data"), payload.get("extra", {})
        if not isinstance(data, dict) or data.get("error_code") != 0 or (isinstance(extra, dict) and extra.get("error_code", 0) != 0):
            raise _UploadFailure("Douyin chưa chấp nhận yêu cầu; kiểm tra quyền video.create.bind và tài khoản được ủy quyền.")
    elif provider == "Zalo":
        if payload.get("error") != 0:
            raise _UploadFailure("Zalo OA chưa chấp nhận yêu cầu; kiểm tra quyền tạo nội dung và Access Token.")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise _UploadFailure(f"{provider} thiếu dữ liệu xác nhận; chưa xác nhận đã đăng.", indeterminate=True)
    return data


def _trusted_upload_url(url: Any, domain: str) -> str:
    if not isinstance(url, str):
        raise _UploadFailure("Nền tảng không trả đường dẫn tải video hợp lệ.")
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        trusted = parsed.scheme == "https" and not parsed.username and not parsed.password and parsed.port in (None, 443) and (host == domain or host.endswith("." + domain))
    except ValueError:
        trusted = False
    if not trusted:
        raise _UploadFailure("Nền tảng trả đường dẫn tải video ngoài miền được cho phép.")
    return url


def _public_https_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.port not in (None, 443):
            return False
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host
    except ValueError:
        return False


async def _file_content(path: Path, start: int = 0, count: Optional[int] = None):
    with path.open("rb") as file:
        file.seek(start)
        remaining = count
        while remaining is None or remaining > 0:
            chunk = file.read(min(1024 * 1024, remaining) if remaining is not None else 1024 * 1024)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


async def get_tiktok_creator_info(token: str) -> dict[str, Any]:
    """Read current creator restrictions. This endpoint never publishes media."""
    access_token, _ = parse_access_token(token)
    if not access_token:
        raise ValueError("Chưa có TikTok Access Token.")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False, trust_env=False) as client:
            response = await client.post(f"{_TIKTOK_ROOT}/creator_info/query/", headers={"Authorization": f"Bearer {access_token}"})
        data = _success_data(response, "TikTok")
        return {key: data.get(key) for key in (
            "creator_avatar_url", "creator_username", "creator_nickname", "privacy_level_options",
            "comment_disabled", "duet_disabled", "stitch_disabled", "max_video_post_duration_sec",
        )}
    except (httpx.HTTPError, _UploadFailure) as exc:
        message = str(exc) if isinstance(exc, _UploadFailure) else "Không đọc được thông tin người đăng TikTok; kiểm tra kết nối."
        raise ValueError(message) from None


async def _youtube(client, token, target_id, path, title, description, options):
    headers = {"Authorization": f"Bearer {token}"}
    # Check the OAuth channel before uploading into an unintended account.
    response = await client.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "id", "mine": "true"}, headers=headers)
    if response.status_code == 403:
        raise _UploadFailure("YouTube cần OAuth có cả youtube.upload và youtube.readonly để xác minh đúng kênh trước khi tải video.")
    channels = _provider_json(response, "YouTube")
    items = channels.get("items")
    if not isinstance(items, list) or not items:
        raise _UploadFailure("OAuth chưa có kênh YouTube được ủy quyền.")
    if target_id and not any(isinstance(item, dict) and item.get("id") == target_id for item in items):
        raise _UploadFailure("YouTube Channel ID không khớp với tài khoản OAuth; chưa tải video.")
    privacy = options.get("privacy_status", "private")
    if privacy not in ("private", "unlisted", "public"):
        raise _UploadFailure("Quyền riêng tư YouTube phải là private, unlisted hoặc public.")
    metadata = {"snippet": {"title": title[:100], "description": description[:5000], "categoryId": "25"}, "status": {"privacyStatus": privacy}}
    response = await client.post("https://www.googleapis.com/upload/youtube/v3/videos", params={"uploadType": "resumable", "part": "snippet,status"}, headers={**headers, "X-Upload-Content-Length": str(path.stat().st_size), "X-Upload-Content-Type": _mime_type(path)}, json=metadata)
    if not 200 <= response.status_code < 300:
        _provider_json(response, "YouTube")
    session_url = _trusted_upload_url(response.headers.get("Location"), "googleapis.com")
    size = path.stat().st_size
    try:
        uploaded = _provider_json(await client.put(session_url, headers={**headers, "Content-Type": _mime_type(path), "Content-Length": str(size)}, content=_file_content(path)), "YouTube")
        return _youtube_upload_result(uploaded)
    except (httpx.HTTPError, _UploadFailure, OSError, ValueError, TypeError):
        return _pending("youtube", "Chưa nhận được xác nhận tải video YouTube; đã lưu phiên tải để kiểm tra, không gửi trùng video.", {"stage": "upload_session", "session_url": session_url, "video_size": size})


async def _tiktok(client, token, target_id, path, title, description, options):
    headers = {"Authorization": f"Bearer {token}"}
    if target_id:
        try:
            response = await client.get("https://open.tiktokapis.com/v2/user/info/", params={"fields": "open_id"}, headers=headers)
            identity = _success_data(response, "TikTok").get("user")
        except (_UploadFailure, httpx.HTTPError):
            raise _UploadFailure("Chưa xác minh được TikTok Open ID; OAuth cần quyền user.info.basic khi nhập ID kênh đích.") from None
        if not isinstance(identity, dict) or identity.get("open_id") != target_id:
            raise _UploadFailure("TikTok Open ID không khớp tài khoản OAuth; chưa gửi video.")
    try:
        creator = _success_data(await client.post(f"{_TIKTOK_ROOT}/creator_info/query/", headers=headers), "TikTok")
    except (_UploadFailure, httpx.HTTPError):
        raise _UploadFailure("Không đọc được quyền tài khoản TikTok; chưa gửi video, có thể kiểm tra kết nối rồi thử lại.") from None
    privacy = options["privacy_level"]
    if privacy not in (creator.get("privacy_level_options") or []):
        raise _UploadFailure("Quyền riêng tư đã chọn không được tài khoản TikTok này cho phép; chọn lại theo thông tin mới nhất.")
    # Probe the real media instead of trusting a duration submitted by a browser.
    from app.services.proc import FFPROBE_BIN
    try:
        process = await asyncio.create_subprocess_exec(str(FFPROBE_BIN), "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        raise _UploadFailure("Không khởi chạy được công cụ kiểm tra thời lượng; chưa gửi video lên TikTok.") from None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=20)
        duration = float(output.strip())
    except (ValueError, asyncio.TimeoutError):
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise _UploadFailure("Không xác minh được thời lượng video trước khi gửi TikTok.") from None
    max_duration = creator.get("max_video_post_duration_sec")
    if process.returncode != 0 or not math.isfinite(duration) or duration <= 0 or not isinstance(max_duration, (float, int)) or duration > max_duration:
        raise _UploadFailure("Video vượt thời lượng TikTok cho phép hoặc không đọc được thông số video.")
    size = path.stat().st_size
    chunks = tiktok_upload_chunks(size)
    chunk_size = chunks[0][1]
    chunk_count = len(chunks)
    post_info = {"title": _tiktok_caption(title, description, options), "privacy_level": privacy,
                 "disable_comment": bool(creator.get("comment_disabled", False)) or options.get("disable_comment", True) is not False,
                 "disable_duet": bool(creator.get("duet_disabled", False)) or options.get("disable_duet", True) is not False,
                 "disable_stitch": bool(creator.get("stitch_disabled", False)) or options.get("disable_stitch", True) is not False,
                 "brand_content_toggle": options.get("brand_content_toggle") is True,
                 "brand_organic_toggle": options.get("brand_organic_toggle") is True,
                 "is_aigc": options.get("is_aigc", True) is not False}
    data = _success_data(await client.post(f"{_TIKTOK_ROOT}/video/init/", headers=headers, json={"post_info": post_info, "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk_size, "total_chunk_count": chunk_count}}), "TikTok")
    publish_id = data.get("publish_id")
    if not isinstance(publish_id, str) or not publish_id:
        raise _UploadFailure("TikTok không trả Publish ID; chưa xác nhận đã đăng.", indeterminate=True)
    state = {"stage": "publish", "publish_id": publish_id, "creator_username": creator.get("creator_username", "")}
    try:
        upload_url = _trusted_upload_url(data.get("upload_url"), "tiktokapis.com")
        for index, (offset, count) in enumerate(chunks):
            response = await client.put(upload_url, headers={"Content-Type": _mime_type(path), "Content-Length": str(count), "Content-Range": f"bytes {offset}-{offset + count - 1}/{size}"}, content=_file_content(path, offset, count))
            expected_status = 201 if index == len(chunks) - 1 else 206
            if response.status_code != expected_status:
                raise _UploadFailure("TikTok chưa xác nhận đủ các phần video; cần kiểm tra Publish ID trước khi gửi lại.", indeterminate=True)
        for index in range(5):
            data = _success_data(await client.post(f"{_TIKTOK_ROOT}/status/fetch/", headers=headers, json={"publish_id": publish_id}), "TikTok")
            if data.get("status") == "PUBLISH_COMPLETE":
                ids = data.get("publicaly_available_post_id") or []
                post_id = str(ids[0]) if isinstance(ids, list) and ids else publish_id
                url = f"https://www.tiktok.com/@{creator['creator_username']}/video/{post_id}" if ids and creator.get("creator_username") else ""
                return _result("success", "TikTok đã xác nhận PUBLISH_COMPLETE.", platform_post_id=post_id, published_url=url, publish_id=publish_id)
            if data.get("status") == "FAILED":
                return _result("failed", "TikTok báo quá trình đăng thất bại; kiểm tra nội dung trong TikTok Studio.", platform_post_id=publish_id)
            if index < 4:
                await asyncio.sleep(3)
    except (httpx.HTTPError, _UploadFailure, OSError, ValueError, TypeError):
        # The publish ticket remains usable even when upload/status I/O fails.
        return _pending("tiktok", "Chưa xác nhận tiến trình TikTok; đã lưu Publish ID để kiểm tra, không gửi trùng video.", state, platform_post_id=publish_id)
    return _pending("tiktok", "TikTok đã nhận video và đang xử lý/kiểm duyệt; chưa xác nhận đã đăng. Không gửi trùng bài.", state, platform_post_id=publish_id)


async def _douyin(client, token, target_id, path, title, description, options):
    headers = {"access-token": token}
    open_id = options.get("open_id") or target_id
    # Simple upload is documented up to 300 MB. Larger files require the
    # provider's multipart-session feature and are left for the manual path.
    with path.open("rb") as file:
        data = _success_data(await client.post(f"{_DOUYIN_ROOT}/upload_video/", params={"open_id": open_id}, headers=headers, files={"video": (path.name, file, _mime_type(path))}), "Douyin")
    video = data.get("video")
    video_id = video.get("video_id") if isinstance(video, dict) else None
    if not isinstance(video_id, str) or not video_id:
        raise _UploadFailure("Douyin chưa trả Video ID sau tải lên; chưa tạo bài.", indeterminate=True)
    try:
        data = _success_data(await client.post(f"{_DOUYIN_ROOT}/create_video/", params={"open_id": open_id}, headers=headers, json={"video_id": video_id, "text": (title + "\n" + description)[:1000]}), "Douyin")
    except _UploadFailure as exc:
        if not exc.indeterminate:
            raise
        return _pending("douyin", "Douyin chưa xác nhận tạo bài; kiểm tra Creator Center trước khi gửi lại.", {"stage": "create_unknown", "video_id": video_id})
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return _pending("douyin", "Douyin chưa xác nhận tạo bài; kiểm tra Creator Center trước khi gửi lại.", {"stage": "create_unknown", "video_id": video_id})
    item_id = data.get("item_id")
    if not isinstance(item_id, str) or not item_id:
        return _pending("douyin", "Douyin chưa trả Item ID; kiểm tra Creator Center trước khi gửi lại.", {"stage": "create_unknown", "video_id": video_id})
    return _pending("douyin", "Douyin đã tạo bài và trả Item ID; nội dung còn qua kiểm duyệt, chưa xác nhận công khai.", {"stage": "moderation", "item_id": item_id, "open_id": open_id}, platform_post_id=item_id)


async def _zalo(client, token, target_id, path, title, description, options):
    headers = {"access_token": token}
    with path.open("rb") as file:
        data = _success_data(await client.post(f"{_ZALO_ROOT}/upload_video/preparevideo", headers=headers, files={"file": (path.name, file, _mime_type(path))}), "Zalo")
    upload_token = data.get("token")
    if not isinstance(upload_token, str) or not upload_token:
        raise _UploadFailure("Zalo OA chưa trả mã xử lý video; chưa tạo bài.", indeterminate=True)
    state = {"stage": "video_processing", "upload_token": upload_token,
             "title": title[:150], "description": description[:300] or title[:300],
             "avatar_url": options["avatar_url"], "disable_comment": options.get("disable_comment", False)}
    return await _zalo_resume(client, token, state)


async def _zalo_resume(client, token, state):
    """Continue one authorized publication. Caller must claim the log first."""
    state = dict(state)
    try:
        return await _zalo_continue(client, token, state)
    except (httpx.HTTPError, _UploadFailure, OSError, ValueError, TypeError, KeyError):
        # Keep the latest ticket: restoring video_processing after a successful
        # create would create another article when the status button is retried.
        return _pending("zalo", "Chưa xác nhận tiến trình Zalo OA; đã lưu bước hiện tại để kiểm tra, không gửi trùng bài.", state)


async def _zalo_continue(client, token, state):
    headers = {"access_token": token}
    if state.get("stage") == "article_create_unknown":
        return _pending("zalo", "Chưa nhận được xác nhận tạo bài Zalo OA; cần kiểm tra trực tiếp trong OA trước khi gửi lại.", state)
    if state.get("stage") == "video_processing":
        upload_token = state.get("upload_token")
        if not isinstance(upload_token, str) or not upload_token or not _public_https_url(state.get("avatar_url")):
            raise _UploadFailure("Thông tin tiếp tục tạo bài Zalo OA không hợp lệ.")
        data = _success_data(await client.get(f"{_ZALO_ROOT}/upload_video/verify", headers={**headers, "token": upload_token}), "Zalo")
        if data.get("status") in (2, 4, 5):
            return _result("failed", "Zalo OA xác nhận video bị khóa, xử lý thất bại hoặc đã xóa; chưa tạo bài.", indeterminate=False)
        if data.get("status") != 1 or not data.get("video_id"):
            return _pending("zalo", "Zalo OA đã nhận video, còn đang chuyển đổi; chưa tạo bài.", state)
        create_payload = {"type": "video", "title": state.get("title", "iNew"), "description": state.get("description", "iNew"), "video_id": str(data["video_id"]), "avatar": state["avatar_url"], "status": "show", "comment": "hide" if state.get("disable_comment") else "show"}
        state["stage"] = "article_create_unknown"
        try:
            created = _success_data(await client.post(f"{_ZALO_ROOT}/create", headers=headers, json=create_payload), "Zalo")
        except _UploadFailure as exc:
            if not exc.indeterminate:
                # A definitive rejection permits a later create attempt after
                # the account configuration has been corrected.
                state["stage"] = "video_processing"
            raise
        article_token = created.get("token")
        if not isinstance(article_token, str) or not article_token:
            raise _UploadFailure("Zalo OA chưa trả mã tạo bài; kiểm tra OA trước khi gửi lại.", indeterminate=True)
        state.clear()
        state.update({"stage": "article_processing", "article_token": article_token})
    if state.get("stage") != "article_processing" or not isinstance(state.get("article_token"), str) or not state["article_token"]:
        raise _UploadFailure("Thông tin tiếp tục kiểm tra bài Zalo OA không hợp lệ.")
    data = _success_data(await client.post(f"{_ZALO_ROOT}/verify", headers=headers, json={"token": state["article_token"]}), "Zalo")
    article_id = data.get("id")
    if isinstance(article_id, (str, int)) and str(article_id):
        return _result("success", "Zalo OA đã xác nhận tạo bài và trả Article ID.", platform_post_id=str(article_id), published_url="")
    return _pending("zalo", "Zalo OA đang tạo bài; chưa xác nhận đã đăng.", state)


async def get_upload_status(platform: str, token: str, platform_post_id: str, *, options: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Check a prior job without uploading video again.

    Zalo may continue a previously authorized create after transcoding. The
    caller must atomically claim its PublishLog before calling this function.
    """
    from app.services.security_crypto import decrypt_secret
    platform = (platform or "").strip().lower()
    if platform not in UPLOAD_URLS:
        return _result("processing", "Nền tảng kiểm tra không khớp; chưa xác nhận kết quả và chưa gửi lại video.", indeterminate=True)
    try:
        access_token, _ = parse_access_token(token)
        raw_state = (options or {}).get("resume_state")
        if raw_state:
            try:
                state = json.loads(decrypt_secret(raw_state))
            except (ValueError, TypeError):
                return _result("processing", "Thông tin kiểm tra tiến trình không hợp lệ; cần đối chiếu trên nền tảng trước khi gửi lại.", indeterminate=True)
            if not isinstance(state, dict) or state.get("platform") != platform:
                return _result("processing", "Thông tin kiểm tra tiến trình không khớp; cần đối chiếu trên nền tảng trước khi gửi lại.", indeterminate=True)
        else:
            state = {}
        if not access_token:
            return _result("processing", "Cần Access Token được ủy quyền để kiểm tra kết quả; chưa gửi lại video.", indeterminate=True)
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False, trust_env=False) as client:
            if platform == "tiktok":
                publish_id = state.get("publish_id") or platform_post_id
                if not isinstance(publish_id, str) or not publish_id:
                    return _result("processing", "Thiếu Publish ID TikTok để kiểm tra; chưa xác nhận kết quả.", indeterminate=True)
                data = _success_data(await client.post(f"{_TIKTOK_ROOT}/status/fetch/", headers={"Authorization": f"Bearer {access_token}"}, json={"publish_id": publish_id}), "TikTok")
                if data.get("status") == "PUBLISH_COMPLETE":
                    ids = data.get("publicaly_available_post_id") or []
                    post_id = str(ids[0]) if isinstance(ids, list) and ids else publish_id
                    username = state.get("creator_username")
                    url = f"https://www.tiktok.com/@{username}/video/{post_id}" if ids and username else ""
                    return _result("success", "TikTok đã xác nhận PUBLISH_COMPLETE.", platform_post_id=post_id, published_url=url)
                if data.get("status") == "FAILED":
                    return _result("failed", "TikTok báo quá trình đăng thất bại; kiểm tra nội dung trong TikTok Studio.", platform_post_id=publish_id)
                return _pending("tiktok", "TikTok còn đang xử lý/kiểm duyệt; chưa xác nhận đã đăng.", {**state, "stage": "publish", "publish_id": publish_id}, platform_post_id=publish_id)
            if platform == "zalo":
                if not state:
                    return _result("processing", "Thiếu thông tin tiếp tục; kiểm tra nội dung OA trước khi gửi lại.", indeterminate=True)
                return await _zalo_resume(client, access_token, state)
            if platform == "youtube":
                if not platform_post_id and state.get("stage") == "upload_session":
                    session_url = _trusted_upload_url(state.get("session_url"), "googleapis.com")
                    size = state.get("video_size")
                    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                        raise _UploadFailure("Thông tin phiên tải YouTube không hợp lệ.")
                    # The official empty PUT queries upload status and sends no
                    # video bytes. It returns the original resource if complete.
                    response = await client.put(session_url, headers={"Authorization": f"Bearer {access_token}", "Content-Length": "0", "Content-Range": f"bytes */{size}"}, content=b"")
                    if response.status_code == 308:
                        return _result("failed", "YouTube xác nhận phiên tải chưa nhận đủ video; chưa hoàn tất tải, có thể gửi lại.", indeterminate=False)
                    return _youtube_upload_result(_provider_json(response, "YouTube"))
                if not platform_post_id:
                    return _result("processing", "Chưa có YouTube Video ID; kiểm tra YouTube Studio trước khi gửi lại.", indeterminate=True)
                response = await client.get("https://www.googleapis.com/youtube/v3/videos", headers={"Authorization": f"Bearer {access_token}"}, params={"part": "status", "id": platform_post_id})
                data = _provider_json(response, "YouTube")
                items = data.get("items")
                resource = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {"id": platform_post_id}
                return _youtube_upload_result(resource)
            message = "Douyin chưa xác nhận tạo bài; cần kiểm tra Creator Center trước khi gửi lại." if state.get("stage") == "create_unknown" else "Douyin đã tạo bài; cần kiểm tra trạng thái kiểm duyệt trong Douyin Creator Center."
            return _pending("douyin", message, state, platform_post_id=platform_post_id)
    except _UploadFailure as exc:
        return _failure_result(exc, checking_status=True)
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
        return _result("processing", "Chưa xác nhận được tiến trình; kiểm tra tài khoản trước khi gửi lại.", indeterminate=True)


async def upload_video(platform: str, token: str, target_id: str, video_path: Any, title: str, description: str, *, options: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Upload only after validation; never turn a manual task into success."""
    platform = (platform or "").strip().lower()
    if platform not in UPLOAD_URLS:
        return _result("failed", "Nền tảng chưa được hỗ trợ.")
    if options is not None and not isinstance(options, dict):
        return _result("failed", "Tùy chọn xuất bản phải là đối tượng JSON.", indeterminate=False)
    try:
        path = Path(video_path)
        has_video = path.is_file() and path.stat().st_size > 0
    except (OSError, TypeError, ValueError):
        has_video = False
    if not has_video:
        return _result("failed", "Không tìm thấy video hoặc video rỗng.")
    if path.suffix.lower() not in (".mp4", ".mov", ".webm", ".avi"):
        return _result("failed", "Định dạng video chưa được hỗ trợ.")
    try:
        access_token, credential_options = parse_access_token(token)
    except ValueError as exc:
        return _result("failed", str(exc))
    # Consent is intentionally NEVER read from persistent OAuth JSON.
    credential_options.pop("consent", None)
    if platform == "tiktok":
        if path.suffix.lower() not in (".mp4", ".mov", ".webm"):
            return _result("failed", "TikTok chỉ hỗ trợ video MP4, MOV hoặc WebM.", indeterminate=False)
        credential_options.pop("title", None)
    effective_options = {**credential_options, **(options or {})}
    if not access_token:
        return _manual(platform, "Chưa có Access Token được ủy quyền; tải gói video để đăng thủ công.")
    if platform == "youtube" and access_token.startswith("AIza"):
        return _manual(platform, "YouTube cần OAuth Access Token có quyền youtube.upload; API Key không cấp quyền đăng video.")
    if platform == "tiktok":
        privacy = effective_options.get("privacy_level")
        if privacy is not None and not isinstance(privacy, str):
            return _result("failed", "Quyền riêng tư TikTok không hợp lệ.")
        if not privacy:
            return _manual(platform, "Chọn quyền riêng tư TikTok cho bài này trước khi đăng tự động.")
        if privacy not in _PRIVACY:
            return _result("failed", "Quyền riêng tư TikTok không hợp lệ.")
        if effective_options.get("consent") is not True:
            return _manual(platform, "Cần đồng ý gửi video lên TikTok cho từng bài đăng.")
        try:
            _tiktok_caption(title or "iNew", description or "", effective_options)
        except ValueError as exc:
            return _result("failed", str(exc), indeterminate=False)
        if path.stat().st_size > 4 * 1024 * 1024 * 1024:
            return _manual(platform, "Video vượt giới hạn 4 GB của TikTok; cần xử lý lại video.")
    if platform == "douyin":
        open_id = effective_options.get("open_id")
        if open_id is not None and (not isinstance(open_id, str) or not open_id.strip()):
            return _result("failed", "Douyin Open ID trong OAuth JSON phải là chuỗi không rỗng.", indeterminate=False)
        if target_id and open_id and open_id != target_id:
            return _result("failed", "Douyin Open ID trong OAuth JSON không khớp ID kênh đã chọn; chưa gửi video.", indeterminate=False)
        if not (effective_options.get("open_id") or target_id):
            return _result("failed", "Thiếu Douyin Open ID của tài khoản được ủy quyền.")
        if effective_options.get("consent") is not True:
            return _manual(platform, "Cần đồng ý gửi video lên Douyin cho từng bài đăng.")
        if path.stat().st_size > 300 * 1024 * 1024:
            return _manual(platform, "Video Douyin lớn hơn 300 MB cần tải theo phần; tải gói để đăng thủ công.")
    if platform == "zalo":
        if path.suffix.lower() not in (".mp4", ".avi"):
            return _manual(platform, "Zalo OA chỉ hỗ trợ MP4 hoặc AVI cho luồng tải video bài viết.")
        if not effective_options.get("avatar_url"):
            return _manual(platform, "Cần URL ảnh đại diện avatar_url công khai cho bài video Zalo OA.")
        if not _public_https_url(effective_options["avatar_url"]):
            return _result("failed", "URL ảnh đại diện Zalo phải là HTTPS công khai.")
        if path.stat().st_size > 50 * 1024 * 1024:
            return _manual(platform, "Video Zalo OA vượt giới hạn 50 MB; cần nén lại trước khi tải.")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=False, trust_env=False) as client:
            handlers = {"youtube": _youtube, "tiktok": _tiktok, "douyin": _douyin, "zalo": _zalo}
            return await handlers[platform](client, access_token, target_id, path, title or "iNew", description or "", effective_options)
    except _UploadFailure as exc:
        return _failure_result(exc, checking_status=False)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        return _result("failed", "Kết nối hoặc phản hồi nền tảng chưa được xác nhận; kiểm tra tài khoản trước khi gửi lại.", indeterminate=True)
