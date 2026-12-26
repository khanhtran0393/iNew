"""Local prerequisite checks. Configuration is never proof of provider health."""
import shutil
import tempfile
import threading
import time
from pathlib import Path

from sqlalchemy import text
from app.config import settings
from app.database import SessionLocal
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run

_tools = {}
_lock = threading.Lock()


def _ai_candidate_configured(candidate):
    """Recognize credential-free providers supported by the runtime."""
    provider = str(candidate.get('provider') or '').strip().lower()
    return bool(candidate.get('api_key')) or provider in ('ollama', 'local', 'pollinations')


def _tool_ready(binary):
    with _lock:
        cached = _tools.get(binary)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        try:
            result = run([binary, '-version'], timeout=5)
            ok = result.returncode == 0 and bool(result.stdout.strip())
        except Exception:
            ok = False
        _tools[binary] = (time.monotonic(), ok)
        return ok


def build_readiness(operation='video'):
    checks = []
    def add(key, label, ready, message, required=True, status=None):
        checks.append({'key': key, 'label': label, 'status': status or ('passed' if ready else 'blocked'),
                       'required': required, 'message': message})
    try:
        with SessionLocal() as db:
            db.execute(text('SELECT 1'))
        add('database', 'Dữ liệu', True, 'Đọc được dữ liệu hiện tại.')
    except Exception:
        add('database', 'Dữ liệu', False, 'Chưa đọc được dữ liệu. Kiểm tra ổ đĩa và mở lại iNew.')
    try:
        root = settings.outputs_dir
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root) as handle:
            handle.write(b'inew-write-check'); handle.flush()
        free = shutil.disk_usage(root).free
        add('storage', 'Lưu kết quả', free >= 512 * 1024 * 1024,
            f'Còn {free / 1024**3:.1f} GB. Cần ít nhất 0,5 GB và đủ dung lượng cho video dự kiến.')
    except Exception:
        add('storage', 'Lưu kết quả', False, 'Không ghi được kết quả. Kiểm tra dung lượng và quyền thư mục dữ liệu.')
    for key, label, binary in (('ffmpeg', 'Tạo âm thanh/video', FFMPEG_BIN), ('ffprobe', 'Kiểm tệp kết quả', FFPROBE_BIN)):
        add(key, label, _tool_ready(binary), 'Công cụ chạy được.' if _tool_ready(binary) else 'Công cụ chưa chạy được. Cài lại bộ iNew đầy đủ hoặc kiểm tra phần mềm bảo vệ máy.')
    try:
        from app.services.ai_key_router import resolve_candidates
        candidates = resolve_candidates('auto_video')
        configured = any(_ai_candidate_configured(c) for c in candidates)
        add('ai_config', 'Kết nối AI', configured,
            'Đã có nhà cung cấp AI phù hợp; kết nối thật sẽ được kiểm khi tạo nội dung.' if configured else 'Chưa có nhà cung cấp AI phù hợp. Cấu hình AI trước khi chạy.',
            required=operation in ('one_click', 'scenes', 'script'))
    except Exception:
        add('ai_config', 'Kết nối AI', False, 'Không đọc được cấu hình AI. Kiểm tra khóa giải mã và phần Cài đặt AI.', required=operation in ('one_click', 'scenes', 'script'))
    try:
        from app.services.voice_studio import get_default_video_voice, resolve_voice, engine_status
        voice = get_default_video_voice()
        chosen = resolve_voice(voice)
        local_ready = False
        local_error = None
        if chosen.get('type') in ('vieneu', 'profile'):
            state = engine_status()
            local_error = str(state.get('error') or '').strip()
            local_ready = bool(state.get('installed') and state.get('downloaded') and not local_error)
            if chosen.get('type') == 'profile':
                profile = chosen.get('profile')
                local_ready = local_ready and bool(profile and profile.is_active and Path(chosen.get('ref_audio') or '').is_file())
        available = chosen.get('type') == 'edge' or local_ready
        voice_message = (f'Giọng đã chọn: {voice}. Dịch vụ sẽ được kiểm lúc tạo âm thanh.'
                         if available else 'Giọng đã lưu chưa sẵn sàng. Kiểm tra mẫu giọng và bộ máy giọng nói.')
        if local_error:
            voice_message = f'Bộ máy giọng đọc đã báo lỗi: {local_error[:400]}'
        add('saved_voice', 'Giọng đã lưu', available,
            voice_message,
            required=operation in ('voice', 'one_click'))
    except Exception:
        add('saved_voice', 'Giọng đã lưu', False, 'Chưa đọc được giọng đã lưu.', required=operation in ('voice', 'one_click'))
    add('external_services', 'Dịch vụ bên ngoài', True,
        'Chưa gọi AI, TTS hoặc đăng bài trong kiểm tra này. Kết quả thật được ghi riêng trong từng tác vụ.', required=False, status='not_run')
    ready = all(c['status'] == 'passed' for c in checks if c['required'])
    return {'ok': ready, 'status': 'ready' if ready else 'blocked', 'operation': operation,
            'checked_at': time.time(), 'checks': checks}


def build_one_click_preflight(db, post, user, config, saved, image_source="saved"):
    """Validate exact one-click inputs without creating a run or calling providers."""
    from app.services.one_click_recovery import configured_images, local_photos, voice_candidates
    from app.services.voice_studio import engine_status, list_voices, resolve_voice

    checks = []

    def add(key, label, ok, message, required=True, action=None, action_label=None):
        # Keep the response actionable: the browser can render a direct fix
        # link without having to infer what a generic "blocked" message means.
        actions = {
            "database": ("/", "Mở lại dữ liệu"),
            "storage": ("/settings/system", "Mở Cài đặt hệ thống"),
            "ffmpeg": ("/settings/system", "Kiểm tra bộ cài"),
            "ffprobe": ("/settings/system", "Kiểm tra bộ cài"),
            "ai_config": ("/settings/ai", "Mở Cài đặt AI"),
            "studio": ("/editor/video", "Mở Studio và lưu thiết kế"),
            "voice": ("/voice", "Mở Phòng giọng đọc"),
            "srt_capability": ("/voice", "Chọn giọng có mốc SRT"),
            "image": ("/settings/ai", "Kiểm tra nguồn ảnh"),
            "image_source": ("#one-click-image-source", "Chọn nguồn ảnh"),
        }
        href, label_text = actions.get(key, (None, None))
        if key == "studio" and post is not None and getattr(post, "id", None):
            href = f"/editor/video?post_id={int(post.id)}"
        if key in {"voice", "srt_capability"} and post is not None and getattr(post, "id", None):
            href = f"/voice?post_id={int(post.id)}"
        if key == "image_source" and image_source == "source_photo" and post is not None and getattr(post, "id", None):
            href = f"/posts/{int(post.id)}#media"
        item = {"key": key, "label": label,
                "status": "passed" if ok else "blocked",
                "required": required, "message": message,
                "action": action if action is not None else href,
                "action_label": action_label if action_label is not None else label_text}
        if key == "srt_capability" and not ok:
            post_id = getattr(post, "id", None)
            item["alternatives"] = [
                {"label": "Mở Phòng giọng đọc và chọn giọng hỗ trợ mốc SRT", "href": f"/voice?post_id={post_id}" if post_id else "/voice"},
                {"label": "Giữ giọng hiện tại và dựng thủ công trong Video Studio", "href": f"/editor/video?post_id={post_id}" if post_id else "/editor/video"},
                {"label": "Giữ nguyên cài đặt, dừng tại bước kiểm tra phụ đề", "href": None},
            ]
        checks.append(item)

    image_source = str(image_source or "saved").strip().lower()
    # ``configured`` was the original API/UI wording.  Keep accepting it while
    # exposing one canonical value to the worker and the browser.
    if image_source == "configured":
        image_source = "saved"
    add("image_source", "Nguồn ảnh theo lượt", image_source in {"saved", "source_photo"},
        "Dùng ảnh nguồn đã tải về theo lựa chọn của lượt chạy." if image_source == "source_photo"
        else "Dùng nguồn ảnh đã lưu trong Cài đặt AI." if image_source == "saved"
        else "Nguồn ảnh không hợp lệ; chọn saved hoặc source_photo.")

    try:
        if db is not None:
            db.execute(text("SELECT 1"))
        add("database", "Dữ liệu", True, "Đọc được dữ liệu hiện tại.")
    except Exception:
        add("database", "Dữ liệu", False, "Chưa đọc được dữ liệu hiện tại.")

    # Keep the exact runtime gates that the worker needs in the side-effect-free
    # preflight.  A post can be fully configured while the local machine is not
    # able to write, encode, or reach a selected AI provider.
    try:
        root = settings.outputs_dir
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root) as handle:
            handle.write(b"inew-one-click-write-check")
            handle.flush()
        free = shutil.disk_usage(root).free
        add("storage", "Lưu kết quả", free >= 512 * 1024 * 1024,
            f"Còn {free / 1024**3:.1f} GB. Cần ít nhất 0,5 GB.")
    except Exception:
        add("storage", "Lưu kết quả", False,
            "Không ghi được kết quả. Kiểm tra dung lượng và quyền thư mục dữ liệu.")
    for key, label, binary in (("ffmpeg", "Tạo âm thanh/video", FFMPEG_BIN),
                               ("ffprobe", "Kiểm tệp kết quả", FFPROBE_BIN)):
        ready = _tool_ready(binary)
        add(key, label, ready,
            "Công cụ chạy được." if ready else
            "Công cụ chưa chạy được. Kiểm tra bộ cài iNew và quyền thực thi.")
    try:
        from app.services.ai_key_router import resolve_candidates
        candidates = resolve_candidates("auto_video")
        ai_ready = any(_ai_candidate_configured(c) for c in candidates)
        add("ai_config", "Kết nối AI", ai_ready,
            "Đã có nhà cung cấp AI phù hợp; kết nối thật sẽ được kiểm lúc tạo nội dung." if ai_ready else
            "Chưa có nhà cung cấp AI phù hợp. Cấu hình AI trước khi chạy.")
    except Exception:
        add("ai_config", "Kết nối AI", False,
            "Không đọc được cấu hình AI. Kiểm tra phần Cài đặt AI.")

    studio = saved.get("studio") if isinstance(saved, dict) else None
    studio_ok = isinstance(studio, dict) and isinstance(studio.get("objects", []), list)
    add("studio", "Thiết kế Studio", studio_ok and not saved.get("studio_warning"),
        "Thiết kế Studio đã đọc được." if studio_ok and not saved.get("studio_warning")
        else "Thiết kế Studio chưa hợp lệ hoặc chưa lưu.")

    selected_voice = str((saved or {}).get("voice_key") or "").strip()
    try:
        voices = list_voices(user)
        voice_candidates(selected_voice, config.get("language", "vi"), voices, allow_fallbacks=False)
        voice_ok = True
        voice_message = f"Giọng đã lưu khả dụng cho ngôn ngữ {config.get('language', 'vi')}."
    except Exception as exc:
        voice_ok = False
        voice_message = str(exc)
    add("voice", "Giọng đã lưu", voice_ok, voice_message)

    # Edge and the installed local engine both produce measured cue timing.
    # Profiles additionally require an active, readable reference file.  This
    # mirrors the actual strict synthesis path instead of rejecting every local
    # profile merely because it is not an Edge key.
    try:
        resolved = resolve_voice(selected_voice, db)
        engine_error = ""
        if resolved.get("type") == "edge":
            srt_ok = True
        elif resolved.get("type") in {"vieneu", "profile"}:
            state = engine_status()
            engine_error = str(state.get("error") or "").strip()
            srt_ok = bool(state.get("installed") and state.get("downloaded") and not engine_error)
            if resolved.get("type") == "profile":
                profile = resolved.get("profile")
                srt_ok = srt_ok and bool(profile and profile.is_active
                                         and Path(resolved.get("ref_audio") or "").is_file())
        else:
            srt_ok = False
    except Exception:
        srt_ok = False
        engine_error = ""
    srt_message = ("Giọng đã chọn có mốc thời gian SRT." if srt_ok else
        "Giọng đã chọn chưa sẵn sàng tạo SRT hợp lệ. One-click sẽ không tự đổi giọng hoặc ước lượng mốc; hãy chọn hướng xử lý bên dưới.")
    if engine_error:
        srt_message = f"Bộ máy giọng đọc đã báo lỗi: {engine_error[:400]}"
    add("srt_capability", "Mốc phụ đề SRT", srt_ok, srt_message)

    image = (saved or {}).get("image") or {}
    if image_source == "source_photo":
        try:
            photos = local_photos(post, source_only=True) if post is not None else []
        except Exception:
            photos = []
        image_ok = bool(photos)
        image_message = "Ảnh nguồn đã tải về và đọc được." if image_ok else "Chưa có ảnh nguồn đã tải về hợp lệ."
    else:
        try:
            configured_images(image, allow_fallbacks=False)
            image_ok = True
            image_message = "Nguồn ảnh đã lưu có cấu hình tối thiểu."
        except Exception as exc:
            image_ok = False
            image_message = str(exc)
    add("image", "Nguồn ảnh", image_ok, image_message)

    ready = all(item["status"] == "passed" for item in checks if item["required"])
    return {"ok": ready, "status": "ready" if ready else "blocked", "operation": "one_click",
            "image_source": image_source, "checks": checks}
