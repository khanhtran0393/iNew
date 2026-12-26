"""Shared publishing capabilities and safe, public channel metadata."""
import json
from typing import Any


PUBLISH_PLATFORMS = {
    "telegram": {"display_name": "Telegram", "icon": "📢", "upload_url": "https://web.telegram.org/", "id_label": "Username / Chat ID", "id_placeholder": "@ten_kenh hoặc -100123456789", "help": "Bot cần quyền đăng video trong kênh. Dùng Bot Token riêng hoặc Bot Token hệ thống. ID kênh là bắt buộc khi đăng tự động."},
    "youtube": {"display_name": "YouTube Shorts", "icon": "🔴", "upload_url": "https://studio.youtube.com/", "id_label": "YouTube Channel ID (tùy chọn)", "id_placeholder": "UC...", "help": "Đăng tự động cần OAuth access token với hai quyền youtube.upload và youtube.readonly để kiểm tra đúng kênh, không dùng API key. Có thể nhập JSON chứa access_token. Kênh đích là kênh đã cấp quyền; nếu có Channel ID, ứng dụng sẽ đối chiếu. Chọn thủ công để tải video và nội dung về."},
    "facebook": {"display_name": "Facebook (Fanpage)", "icon": "🔵", "upload_url": "https://business.facebook.com/", "id_label": "Facebook Page ID", "id_placeholder": "ID Trang Facebook", "help": "Đăng tự động cần Page ID và Page Access Token có quyền đăng video trên Trang. Không dùng token tài khoản cá nhân thay Page Token."},
    "tiktok": {"display_name": "TikTok", "icon": "🎵", "upload_url": "https://www.tiktok.com/tiktokstudio/upload", "id_label": "TikTok Open ID (tùy chọn)", "id_placeholder": "Open ID của tài khoản đã cấp quyền", "help": "Content Posting API cần ứng dụng được TikTok cho phép và token video.publish. Nếu nhập Open ID, OAuth cần thêm user.info.basic để đối chiếu đúng tài khoản trước khi tải video. Mỗi video phải chọn quyền riêng tư và xác nhận đồng ý trong màn hình xuất bản; không lưu đồng ý chung trong token. Ứng dụng chưa được duyệt có thể bị hạn chế quyền đăng. Nếu thiếu quyền, tải gói để đăng thủ công."},
    "douyin": {"display_name": "Douyin", "icon": "🎬", "upload_url": "https://creator.douyin.com/creator-micro/content/upload", "id_label": "Douyin Open ID", "id_placeholder": "Open ID do Douyin cấp", "help": "Douyin dùng tài khoản và ứng dụng Open Platform riêng, không dùng token hay trang tải lên TikTok. Đăng tự động cần access_token và open_id được cấp quyền video.create; nhập dạng JSON nếu cần."},
    "zalo": {"display_name": "Zalo OA", "icon": "💬", "upload_url": "https://oa.zalo.me/manage", "id_label": "Zalo OA ID (tùy chọn)", "id_placeholder": "ID Official Account", "help": "Đăng bài video trên Zalo OA cần OA access token và URL ảnh đại diện HTTPS công khai. Nhập JSON gồm access_token và avatar_url; ảnh phải thuộc nội dung bạn có quyền sử dụng. Thiếu thông tin bắt buộc sẽ chuyển sang tải thủ công, không báo đã đăng."},
}


def normalize_platform(value: str) -> str:
    platform = (value or "").strip().lower()
    if platform not in PUBLISH_PLATFORMS:
        raise ValueError("Nền tảng chưa được hỗ trợ. Hãy chọn một trong sáu nền tảng trong danh sách.")
    return platform


def target_options(target: Any) -> dict:
    try:
        value = json.loads(target.extra_config or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError, AttributeError):
        return {}


def get_publish_target_metadata(target: Any) -> dict:
    platform = (target.platform or "").strip().lower()
    spec = PUBLISH_PLATFORMS.get(platform, {"display_name": "Nền tảng chưa được hỗ trợ", "icon": "⚠️", "upload_url": ""})
    configured_mode = target_options(target).get("publish_mode", "automatic")
    has_token = bool(target.access_token)
    if platform == "telegram" and not has_token:
        from app.config import settings
        has_token = bool(settings.TELEGRAM_BOT_TOKEN)
    mode = "automatic" if configured_mode != "manual" and has_token and platform in PUBLISH_PLATFORMS else "manual"
    return {"id": target.id, "name": target.name, "platform": platform,
            "display_name": spec["display_name"], "icon": spec["icon"],
            "upload_url": spec["upload_url"], "publish_mode": mode,
            "configured_mode": configured_mode, "has_credentials": has_token,
            "connection_status": "unverified" if mode == "automatic" else "ready_for_manual",
            "is_active": bool(target.is_active)}


def validate_target_fields(name: str, platform: str, target_id: str, mode: str) -> tuple:
    platform = normalize_platform(platform)
    name = (name or "").strip()
    target_id = (target_id or "").strip()
    if not name or len(name) > 150:
        raise ValueError("Tên kênh phải có từ 1 đến 150 ký tự.")
    if len(target_id) > 255:
        raise ValueError("ID kênh không được dài quá 255 ký tự.")
    if mode not in ("automatic", "manual"):
        raise ValueError("Chế độ đăng không hợp lệ.")
    if mode == "automatic" and platform in ("telegram", "facebook") and not target_id:
        raise ValueError("Cần nhập ID kênh để đăng tự động lên " + PUBLISH_PLATFORMS[platform]["display_name"] + ".")
    return name, platform, target_id
