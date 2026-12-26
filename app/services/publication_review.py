"""Local publication review contracts. This module never contacts a provider."""
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from fastapi import HTTPException

from app.config import settings
from app.models import PublishLog
from app.services.editorial_workflow import editorial_revision
from app.services.publish_platforms import get_publish_target_metadata


def package_content(post, video):
    try:
        script = json.loads(video.script_json or "{}")
        if not isinstance(script, dict): script = {}
    except (ValueError, TypeError): script = {}
    title = str(script.get("hook_title") or video.title or post.title or "Bản tin")
    caption = "\n\n".join(str(value) for value in [title, script.get("voiceover") or post.cleaned_text or post.raw_text or "",
                                                  script.get("hashtags") or "", post.original_url or ""] if value)
    return title, caption


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _file_identity(path):
    digest = hashlib.sha256()
    before = path.stat()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""): digest.update(block)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise HTTPException(409, "Tệp video đang thay đổi; hãy xuất xong rồi xem lại.")
    return {"sha256": digest.hexdigest(), "bytes": after.st_size, "mtime_ns": after.st_mtime_ns}


def build_review(db, req, user, post, video, path, targets, *, file_identity=None):
    """Describe exactly what the existing dispatchers and manual package use."""
    from app.services.multi_platform_publisher import build_telegram_caption
    from app.services.security_crypto import decrypt_secret
    from app.services.platform_uploads import parse_access_token, _tiktok_caption
    revision = editorial_revision(post)
    if not req.editorial_revision or req.editorial_revision != revision:
        raise HTTPException(409, "Bản duyệt đã thay đổi hoặc chưa được đối chiếu; tải lại bài và xem lại trước khi đăng.")
    supplied = req.script_data or req.script or {}
    raw_options = supplied.get("platform_options", {})
    if not isinstance(raw_options, dict): raise HTTPException(422, "Tùy chọn nền tảng không hợp lệ.")
    target_rows, target_versions = [], []
    for target in targets:
        try:
            config = json.loads(target.extra_config or "{}")
            if not isinstance(config, dict) or config.get("publish_mode", "automatic") not in ("automatic", "manual"):
                raise ValueError("Chế độ kênh không hợp lệ")
        except (ValueError, TypeError):
            raise HTTPException(422, f"Kênh {target.name}: cấu hình không hợp lệ, cần lưu lại kênh.") from None
        manual = config.get("publish_mode", "automatic") == "manual"
        meta = get_publish_target_metadata(target)
        per_post = raw_options.get(str(target.id), {})
        if not isinstance(per_post, dict): raise HTTPException(422, f"Kênh {target.name}: tùy chọn bài không hợp lệ.")
        title = str(supplied.get("hook_title") or post.title or "iNew")
        description = str(supplied.get("voiceover") or post.cleaned_text or post.raw_text or "")
        privacy, caption = "Chọn quyền riêng tư khi đăng thủ công trên nền tảng", ""
        if manual:
            title, caption = package_content(post, video)
        else:
            if not meta["has_credentials"]:
                raise HTTPException(422, f"Kênh {target.name}: chưa có thông tin cấp quyền; hãy cấu hình hoặc chọn chế độ thủ công.")
            try:
                token = decrypt_secret(target.access_token) if target.access_token else settings.TELEGRAM_BOT_TOKEN
                access_token, credential_options = parse_access_token(token)
                if not access_token: raise ValueError("Thiếu thông tin cấp quyền")
            except (ValueError, TypeError, OSError):
                raise HTTPException(422, f"Kênh {target.name}: không đọc được thông tin cấp quyền; cần lưu lại cấu hình.") from None
            credential_options.pop("consent", None)
            if target.platform == "tiktok": credential_options.pop("title", None)
            effective = {**credential_options, **per_post}
            if target.platform == "telegram":
                if not target.target_id: raise HTTPException(422, f"Kênh {target.name}: thiếu Chat ID.")
                title = str(supplied.get("hook_title") or post.title or "BẢN TIN 24H")
                caption = build_telegram_caption(post, target, supplied)
                privacy = "Theo quyền xem của kênh Telegram; API không đổi quyền xem"
            elif target.platform == "facebook":
                if not str(target.target_id or "").isdigit(): raise HTTPException(422, f"Kênh {target.name}: Facebook Page ID không hợp lệ.")
                title = str(supplied.get("hook_title") or post.title or "BẢN TIN 24H")
                caption = f"{title}\n\nNguồn: {getattr(post.source, 'title', 'Báo chính thống')}\n#iNew"
                privacy = "Theo quyền xem của Fanpage Facebook"
            elif target.platform == "youtube":
                if access_token.startswith("AIza"): raise HTTPException(422, f"Kênh {target.name}: cần OAuth YouTube, API key không có quyền đăng.")
                privacy = effective.get("privacy_status", "private")
                if privacy not in ("private", "unlisted", "public"): raise HTTPException(422, "Quyền riêng tư YouTube không hợp lệ.")
                title = title[:100]; caption = description[:5000]
            elif target.platform == "tiktok":
                privacy = effective.get("privacy_level")
                if privacy not in {"PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"} or per_post.get("consent") is not True:
                    raise HTTPException(422, "Cần chọn quyền riêng tư và đồng ý gửi video TikTok cho bài này.")
                try: caption = _tiktok_caption(title, description, effective)
                except ValueError as exc: raise HTTPException(422, str(exc)) from exc
            elif target.platform == "douyin":
                account = effective.get("open_id") or target.target_id
                if not account or (target.target_id and effective.get("open_id") and effective["open_id"] != target.target_id):
                    raise HTTPException(422, "Douyin thiếu hoặc không khớp Open ID tài khoản.")
                if per_post.get("consent") is not True: raise HTTPException(422, "Cần đồng ý gửi video Douyin cho bài này.")
                caption = (title + "\n" + description)[:1000]
                privacy = "Theo chế độ đăng của API Douyin; kiểm tra tài khoản trước khi gửi"
            elif target.platform == "zalo":
                if not str(effective.get("avatar_url") or "").startswith("https://"):
                    raise HTTPException(422, f"Kênh {target.name}: cần avatar_url HTTPS công khai cho video Zalo OA.")
                title = title[:150]; caption = description[:300] or title[:300]
                privacy = "Hiển thị trên Zalo OA (status=show)"
        latest = db.query(PublishLog).filter_by(raw_post_id=post.id, publish_target_id=target.id).order_by(PublishLog.id.desc()).first()
        previous = latest.status if latest else None
        target_rows.append({**meta, "account_id": target.target_id or "Tài khoản đã cấp quyền (chưa đối chiếu trực tuyến)",
                            "publish_mode": "manual" if manual else "automatic", "connection_status": "ready_for_manual" if manual else "configured_unverified",
                            "title": title, "caption": caption, "caption_format": "Telegram HTML" if target.platform == "telegram" and not manual else "Văn bản",
                            "privacy": privacy, "previous_status": previous})
        # Secret fingerprints bind review to configuration without exposing secrets.
        target_versions.append(_digest([target.id, target.name, target.platform, target.target_id,
                                        target.extra_config, target.access_token, target.is_active,
                                        settings.TELEGRAM_BOT_TOKEN if target.platform == "telegram" and not target.access_token else None]))
    identity = file_identity if file_identity is not None else _file_identity(path)
    review = {"post_id": post.id, "editorial_revision": revision,
              "video": {"id": video.id, "filename": path.name, "duration": video.duration_seconds,
                        "preview_url": "/media/download?path=" + quote(str(path)), **identity},
              "targets": target_rows}
    fingerprint = _digest({"user": user.id, "review": review, "script": supplied, "targets": target_versions,
                           "video_metadata": [video.file_path, video.script_json, video.hook_title, video.status]})
    return review, fingerprint


@dataclass(frozen=True)
class ReviewedIntent:
    """An immutable, server-created description of the confirmed send."""
    user_id: int
    post_id: int
    editorial_revision: str
    video_id: int
    video_path: str
    script_json: str
    video_binding: str
    file_identity_json: str
    targets: tuple


def _video_binding(video):
    return _digest([video.id, video.raw_post_id, video.file_path, video.script_json,
                    video.hook_title, video.status, video.duration_seconds])


def _target_binding(row, target):
    # A previous send's status is history, rather than the next send's intent.
    displayed = {key: value for key, value in row.items() if key != 'previous_status'}
    return _digest([displayed, target.extra_config, target.access_token, target.is_active,
                    settings.TELEGRAM_BOT_TOKEN if target.platform == 'telegram' and not target.access_token else None])


def freeze_dispatch_intent(req, user, post, video, path, targets, review):
    rows = {row['id']: row for row in review['targets']}
    return ReviewedIntent(
        user_id=user.id, post_id=post.id, editorial_revision=review['editorial_revision'],
        video_id=video.id, video_path=str(path.resolve()),
        script_json=json.dumps(req.script_data or req.script or {}, ensure_ascii=False, sort_keys=True),
        video_binding=_video_binding(video),
        file_identity_json=json.dumps({key: review['video'][key] for key in ('sha256', 'bytes', 'mtime_ns')}, sort_keys=True),
        targets=tuple((target.id, _target_binding(rows[target.id], target)) for target in targets),
    )


def validate_dispatch_intent(intent, post_id, target_id, video_path):
    """Read fresh state for this target and return detached send snapshots.

    Hash first, then open a new read transaction so a long file read cannot keep
    old ORM objects or an earlier SQLite read snapshot alive. No transaction or
    expiring ORM object crosses into provider I/O.
    """
    from app.config import resolve_media_path
    from app.database import SessionLocal
    from app.models import RawPost, GeneratedVideo, PublishTarget, User
    from app.services.multi_platform_publisher import _post_is_publishable
    message = 'Bản xem lại đã thay đổi; hãy xem lại nội dung, video và kênh trước khi gửi.'
    if not isinstance(intent, ReviewedIntent) or intent.post_id != post_id:
        raise HTTPException(409, message)
    expected = dict(intent.targets).get(target_id)
    path = Path(video_path).resolve()
    if expected is None or str(path) != intent.video_path:
        raise HTTPException(409, message)
    try:
        identity = _file_identity(path)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, message) from exc
    if json.dumps(identity, sort_keys=True) != intent.file_identity_json:
        raise HTTPException(409, message)
    with SessionLocal() as fresh:
        user = fresh.query(User).filter_by(id=intent.user_id, is_active=True).first()
        post = fresh.query(RawPost).filter_by(id=post_id).first()
        video = fresh.query(GeneratedVideo).filter_by(id=intent.video_id, raw_post_id=post_id, status='ready').first()
        target = fresh.query(PublishTarget).filter_by(id=target_id, is_active=True).first()
        if not user or not _post_is_publishable(post) or not video or not target:
            raise HTTPException(409, message)
        resolved = resolve_media_path(video.file_path, media_only=True)
        if not resolved or resolved.resolve() != path or _video_binding(video) != intent.video_binding:
            raise HTTPException(409, message)
        req = SimpleNamespace(editorial_revision=intent.editorial_revision,
                              script_data=json.loads(intent.script_json), script=None)
        review, _ = build_review(fresh, req, user, post, video, path, [target], file_identity=identity)
        if _target_binding(review['targets'][0], target) != expected:
            raise HTTPException(409, message)
        # Ensure all caption inputs are loaded before detaching; commit cannot
        # expire these snapshots and silently reload a later channel mutation.
        _ = post.source
        current = path.stat()
        if current.st_size != identity['bytes'] or current.st_mtime_ns != identity['mtime_ns']:
            raise HTTPException(409, message)
        fresh.expunge_all()
        fresh.commit()
        return post, target, path, json.loads(intent.script_json)


def _signature(user_id, expires, fingerprint):
    from app.web.auth import _get_signing_keys
    return hmac.new(_get_signing_keys()[0].encode(), f"publication-review:{user_id}:{expires}:{fingerprint}".encode(), hashlib.sha256).hexdigest()


def issue_review(user_id, fingerprint):
    expires = int(time.time()) + 15 * 60
    return f"{expires}.{_signature(user_id, expires, fingerprint)}"


def require_review(token, user_id, fingerprint):
    try:
        expires, signature = str(token).split(".", 1)
        expiry = int(expires)
        valid = int(time.time()) <= expiry <= int(time.time()) + 15 * 60 and hmac.compare_digest(signature, _signature(user_id, expiry, fingerprint))
    except (ValueError, TypeError): valid = False
    if not valid:
        raise HTTPException(409, "Bản xem lại đã hết hạn hoặc video/nội dung/kênh vừa thay đổi; hãy xem lại trước khi gửi.")
