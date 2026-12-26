"""Durable outputs for the newsroom -> Voice Studio -> image -> Video Studio flow."""
import asyncio
import copy
import json
import logging
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services import job_registry
from app.services.tasks import run_blocking

logger = logging.getLogger("inew.one_click")
TASKS = {}
RENDERS = set()
RENDER_TASKS = {}
STAGES = [("script", "Kịch bản tích hợp 5W1H + Tháp ngược"),
          ("voice", "Nháp lời bình, TTS và SRT"), ("scenes", "Phân cảnh và prompt chi tiết"),
          ("images", "Tạo ảnh tất cả phân cảnh"), ("timeline", "Lắp timeline theo SRT"),
          ("render", "Xuất video từ Video Studio")]
DEFAULTS = {"language": "vi", "script_length": "shorts_60s", "custom_minutes": 1.0,
            "headline_style": "sensational", "aspect_ratio": "9:16"}
IMAGE_CONCURRENCY = 2


async def gather_bounded(calls, limit=IMAGE_CONCURRENCY, *, return_exceptions=False):
    """Run independent async operations with an explicit in-flight bound."""
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("Giới hạn tác vụ đồng thời phải là số nguyên dương")
    semaphore = asyncio.Semaphore(limit)

    async def bounded(call):
        async with semaphore:
            return await call()

    return await asyncio.gather(*(bounded(call) for call in calls), return_exceptions=return_exceptions)


def normalize_preferences(values):
    result = {**DEFAULTS, **{k: v for k, v in values.items() if k in DEFAULTS and v is not None}}
    from app.services.video_languages import LANGUAGES
    from app.services.video_editor_service import FRAME_SIZES
    if result["language"] not in LANGUAGES or result["aspect_ratio"] not in FRAME_SIZES:
        raise ValueError("Ngôn ngữ hoặc tỷ lệ khung hình không hợp lệ")
    if result["script_length"] not in {"shorts_60s", "youtube_3_5m", "podcast_10_15m", "custom"}:
        raise ValueError("Độ dài kịch bản không hợp lệ")
    if result["headline_style"] not in {"sensational", "serious", "curiosity", "question", "seo"}:
        raise ValueError("Phong cách tiêu đề không hợp lệ")
    minutes = float(result["custom_minutes"])
    if not 0.25 <= minutes <= 60:
        raise ValueError("Thời lượng tùy chỉnh phải từ 0,25 đến 60 phút")
    result["custom_minutes"] = minutes
    return result


def preferences(db, user_id, values=None):
    from app.models import AppSetting
    key = f"one_click_preferences:{user_id}"
    row = db.query(AppSetting).filter_by(key=key).first()
    saved = json.loads(row.value) if row and row.value else {}
    if not saved.get("language"):
        from app.services.voice_studio import get_default_video_voice, resolve_voice
        from app.services.video_languages import language_of_voice
        info = resolve_voice(get_default_video_voice(db), db)
        saved["language"] = language_of_voice(info.get("key") or "") if info.get("type") == "edge" else "vi"
    result = normalize_preferences({**saved, **(values or {})})
    if values is not None:
        if row is None:
            row = AppSetting(key=key)
            db.add(row)
        row.value = json.dumps(result, ensure_ascii=False)
        db.commit()
    return result


class RunStore:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else settings.outputs_dir / "one_click"

    def folder(self, run_id):
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise ValueError("Mã lượt chạy không hợp lệ")
        return self.root / run_id

    def save(self, run):
        folder = self.folder(run["id"])
        folder.mkdir(parents=True, exist_ok=True)
        run["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = folder / "manifest.tmp"
        tmp.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(folder / "manifest.json")
        key = job_registry.register("one_click", run["id"], run.get("user_id"), run.get("post_id"),
                                    "Tạo video từ bài viết", run.get("status", "queued"))
        active = next((s for s in run.get("stages", []) if s["status"] in {"running", "failed"}), None)
        job_registry.observe(key, status=run.get("status"), error=run.get("error"),
                             checkpoint=active.get("label") if active else "",
                             progress=round(100*sum(s["status"] == "done" for s in run.get("stages", []))/max(1,len(STAGES))),
                             output_path=(run.get("result") or {}).get("file_path"))

    def create(self, post_id, user_id, config):
        run = {"id": uuid.uuid4().hex, "post_id": post_id, "user_id": user_id, "config": config,
               "created_at": datetime.now(timezone.utc).isoformat(),
               "status": "running", "error": None, "stages": [
                   {"key": key, "label": label, "status": "pending", "outputs": {}}
                   for key, label in STAGES]}
        key = job_registry.job_key("one_click", run["id"])
        try:
            job_registry.reserve_one_click(run["id"], user_id, post_id)
            self.save(run)
        except Exception as exc:
            # Do not leave a durable active gate when manifest persistence fails
            # before the async worker can claim ownership.
            try:
                job_registry.observe(key, status="failed", error=f"Không lưu được lượt chạy: {exc}")
            except Exception:
                logger.exception("Could not close failed one-click reservation %s", run["id"])
            raise
        return run

    def read(self, run_id, user_id):
        run = json.loads((self.folder(run_id) / "manifest.json").read_text(encoding="utf-8"))
        if run["user_id"] != user_id:
            raise PermissionError("Bạn không có quyền xem lượt chạy này")
        return run

    def find_active(self, post_id, user_id):
        for path in sorted(self.root.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (run.get("post_id") == post_id and run.get("user_id") == user_id
                    and run.get("status") in {"running", "prepared", "rendering"}):
                return run
        return None

    def stage(self, run, key, status, outputs=None, message=None, *, persist=True):
        stage = next(s for s in run["stages"] if s["key"] == key)
        if stage["status"] != status:
            stage.pop("message", None)
        stage["status"] = status
        if outputs:
            stage["outputs"].update(outputs)
        if message:
            stage["message"] = message
        if persist:
            self.save(run)
        logger.info("run=%s post=%s stage=%s status=%s %s", run["id"], run["post_id"], key, status, message or "")

    def fail(self, run, message):
        state = job_registry.get(job_registry.job_key("one_click", run["id"]))
        run["status"] = "cancelled" if state and state["cancel_requested"] else "failed"
        run["error"] = message
        active = next((s for s in run["stages"] if s["status"] == "running"), None)
        if active:
            active["status"] = "failed"
            active["message"] = message
        self.save(run)
        logger.error("run=%s failed: %s", run["id"], message)

    def notice(self, run, key, message):
        """Persist degraded choices separately from the final stage status."""
        stage = next(s for s in run["stages"] if s["key"] == key)
        notices = stage.setdefault("recoveries", [])
        if message not in notices:
            notices.append(message)
        self.save(run)
        logger.warning("run=%s stage=%s recovery=%s", run["id"], key, message)

    def artifact(self, run, name, data):
        path = self.folder(run["id"]) / name
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False, indent=2)
        path.write_text(data, encoding="utf-8")
        return str(path)

    def completed_artifact(self, run, key, name):
        stage = next(s for s in run["stages"] if s["key"] == key)
        path = Path(stage["outputs"][name]) if stage["status"] == "done" and name in stage["outputs"] else None
        return path if path and path.is_file() else None

    def reopen_studio_export(self, run):
        """Archive a completed export and request fresh, genuine Studio assembly."""
        if run.get("status") != "done" or not run.get("result"):
            raise ValueError("Chỉ xuất lại lượt đã hoàn tất; lượt đang chạy hoặc lỗi cần tiếp tục bước hiện tại")
        if not Path(run.get("prepared_path") or "").is_file():
            raise ValueError("Không còn dự án đã chuẩn bị để xuất lại")
        previous = copy.deepcopy(run["result"])
        previous["archived_at"] = datetime.now(timezone.utc).isoformat()
        run.setdefault("previous_results", []).append(previous)
        run.pop("result", None)
        run.pop("render_candidate", None)
        run.update({"status": "prepared", "error": None,
                    "render_revision": int(run.get("render_revision", 0)) + 1})
        timeline = next(s for s in run["stages"] if s["key"] == "timeline")
        timeline.update({"status": "running", "message": "Đang chờ Studio lắp lại thiết kế từ các đầu ra đã lưu"})
        render = next(s for s in run["stages"] if s["key"] == "render")
        render.update({"status": "pending", "outputs": {}})
        render.pop("message", None)
        self.save(run)


def export_availability(run):
    """Return present-tense export availability without changing history.

    A completed manifest is durable history even when the exported file was
    later removed.  Keep that distinction explicit so the UI can offer a
    genuine re-export from the prepared Studio project instead of presenting a
    stale download link as a successful output.
    """
    result = run.get("result") or {}
    raw_path = result.get("file_path")
    path = Path(raw_path) if raw_path else None
    available = bool(path and path.is_file())
    prepared = Path(run.get("prepared_path") or "")
    can_rerender = bool(run.get("status") == "done" and not available and prepared.is_file())
    return {
        "available": available,
        "can_rerender": can_rerender,
        "note": None if available else "Đầu ra đã lưu trong lịch sử nhưng tệp video hiện không còn trên máy.",
    }


class _DeferredAttemptStore:
    """Defer redundant attempt writes until the scene's durable checkpoint."""
    def __init__(self, store):
        self.store = store

    def save(self, run):
        # Attempts are already in the shared run object.  The scene completion,
        # recovery notice, or final failure will persist them with its checkpoint.
        return None

    def notice(self, run, key, message):
        # A degraded/fallback choice is important enough to persist immediately.
        return self.store.notice(run, key, message)


def align_scenes_to_srt(scenes, cues, duration):
    """Match the actual scene narration to SRT text, then choose cue boundaries."""
    if not scenes or len(cues) < len(scenes) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Không đủ mốc SRT để căn đủ các phân cảnh")
    previous_end = 0.0
    for cue in cues:
        start, end = float(cue["start"]), float(cue["end"])
        if (not math.isfinite(start) or not math.isfinite(end) or start < previous_end - 0.001
                or end <= start or end > duration + 0.05):
            raise ValueError("Mốc SRT không hợp lệ hoặc vượt thời lượng âm thanh")
        previous_end = end
    import unicodedata
    def tokens(text):
        # TTS inserts spaces between WordBoundary events, including in CJK.
        return re.findall(r"[^\W_]", unicodedata.normalize("NFC", str(text)).casefold())
    cue_tokens = [tokens(c["text"]) for c in cues]
    spoken = [tokens(s.get("spoken_text") or "") for s in scenes]
    # Every narration character must be present in order; cuts use SRT times.
    if any(not part for part in spoken) or sum(spoken, []) != sum(cue_tokens, []):
        raise ValueError("Lời bình phân cảnh phải giữ nguyên và bao phủ toàn bộ lời đọc trong SRT")
    offsets = [0]
    for part in cue_tokens:
        offsets.append(offsets[-1] + len(part))
    boundaries = [0.0]
    previous = 0
    for index in range(1, len(scenes)):
        desired = sum(len(part) for part in spoken[:index])
        last = len(cues) - (len(scenes) - index)
        boundary = min(range(previous + 1, last + 1),
                       key=lambda j: abs(offsets[j] - desired))
        boundaries.append(float(cues[boundary]["start"]))
        previous = boundary
    boundaries.append(float(duration))
    if any(b <= a for a, b in zip(boundaries, boundaries[1:])):
        raise ValueError("Mốc SRT không tăng liên tục")
    return list(zip(boundaries, boundaries[1:]))


def merge_auto_project(saved, data):
    project = copy.deepcopy(saved or {})
    project.update({"version": 1, "aspect": project.get("aspect") or data["aspect_ratio"], "trim": {"start": 0, "end": 0},
                    "timeline_images": data["timeline_images"], "subtitle_cues": data["subtitle_cues"],
                    "subtitles_srt": data["subtitles_srt"], "headline": data["headline"],
                    "voice_audio_path": data["voice_audio_path"], "voice_duration": data["voice_duration"]})
    project.setdefault("objects", [])
    project.setdefault("bg", {})
    project["voice"] = {**project.get("voice", {}), "language": data["language"], "voice_key": data["voice_key"],
                        "speed": data["voice_speed"], "text": data["voiceover"]}
    return project


def studio_config(post, language, saved):
    from urllib.parse import quote
    from app.services.video_editor_service import FRAME_SIZES
    from app.services.video_languages import LANGUAGES
    from app.services import studio_store
    media = []
    for item in post.media_items or []:
        if item.file_path and not str(item.file_path).startswith("http"):
            media.append({"rel_path": item.file_path, "url": f"/media/download?path={quote(item.file_path)}",
                          "type": item.media_type, "name": Path(item.file_path).name})
    langs = []
    for code, value in LANGUAGES.items():
        langs.append({"code": code, "labels": {"header": value["newsroom_header"], "footer": value["newsroom_footer"],
                    "source": "Nguồn" if code == "vi" else "Source", "tag": "TIN MỚI" if code == "vi" else "NEWS", "ai_label": "Ảnh minh họa AI"}})
    return {"post_id": post.id, "language": language, "languages": langs, "frame_sizes": FRAME_SIZES,
            "post_photos": [m for m in media if m["type"] == "photo"],
            "post_video": next((m for m in media if m["type"] == "video"), None),
            "project": saved, "assets": studio_store.list_assets(post.id), "templates": studio_store.list_templates(),
            "texts": {"headline": saved.get("headline") or post.title or "Bản tin", "source": "iNew",
                      **{k: LANGUAGES[language][f"newsroom_{k}"] for k in ("header", "footer")}}}


def headline_from_script(script, fallback):
    match = re.search(r"(?:5\s+GỢI Ý TIÊU ĐỀ|TIÊU ĐỀ[^\n]*|HEADLINES?[^\n]*)\n+\s*1[.)]\s*(.+)", script, re.I)
    return match.group(1).strip().strip("* ") if match else fallback


async def prepare(run):
    from app.database import SessionLocal
    from app.models import RawPost, User, AppSetting, ActionLog, RawPostMedia
    from app.services.ai_copilot import generate_integrated_script, analyze_script_scenes
    from app.services.voice_studio import clean_voiceover_script, list_voices, synthesize_to_file
    from app.services.flow_service import get_flow_config
    from app.services.ai_image import generate_image
    from app.services.video_remixer import get_media_duration_seconds, generate_srt_subtitles, parse_srt_subtitles
    from app.services.one_click_recovery import (attempt, source_script, voice_candidates, scenes_from_cues,
        configured_images, local_photos, valid_image, create_news_card, safe_error)
    store = RunStore()
    # Keep database transactions short.  Provider calls can take minutes and
    # must not hold an ORM session/read transaction for that entire period.
    db = SessionLocal()
    try:
        cfg = run["config"]
        allow_fallbacks = run.get("settings", {}).get("allow_fallbacks", True)
        post = db.query(RawPost).filter_by(id=run["post_id"]).first()
        user = db.query(User).filter_by(id=run["user_id"]).first()
        if not post or not user:
            raise ValueError("Không tìm thấy bài hoặc tài khoản")
        # Materialize the relationship before detaching the objects.  The
        # detached snapshots are read-only inputs for the rest of the run.
        _ = list(post.media_items or [])
        _ = user.role
        db.expunge_all()
        db.close()
        db = None
        folder = store.folder(run["id"])
        saved = run.get("settings", {}).get("studio", {})
        if not isinstance(saved, dict):
            if not allow_fallbacks:
                raise ValueError("Thiết kế Studio đã lưu không có cấu trúc hợp lệ; hãy mở và lưu lại thiết kế")
            saved = {}
            store.notice(run, "timeline", "Thiết kế đã lưu không đọc được; dùng bố cục Studio mặc định")
        cached_script = store.completed_artifact(run, "script", "script")
        cached_audio = store.completed_artifact(run, "voice", "audio")
        cached_scenes = store.completed_artifact(run, "scenes", "scenes")
        # A previously generated narration may have missed the requested length.
        # Retry it from the source rather than reusing a short/long script forever.
        if cfg.get("script_length") == "youtube_3_5m":
            previous_duration = run.get("actual_voice_duration")
            if cached_audio:
                previous_duration = await run_blocking(get_media_duration_seconds, str(cached_audio))
            if previous_duration and not 180 <= float(previous_duration) <= 300:
                cached_script = cached_audio = cached_scenes = None
                store.stage(run, "script", "running", message=f"Điều chỉnh lời bình từ {float(previous_duration):.2f} giây để khớp cài đặt 3–5 phút")
        store.stage(run, "script", "running")
        # Always start from source, never mistake a previous narration for a fresh integrated script.
        source = post.article_text or post.original_text or post.normalized_text or post.title or ""
        if not source.strip():
            raise ValueError("Bài viết không có nội dung nguồn")
        async def write_script():
            result = await generate_integrated_script(text=source, user_id=user.id, **cfg)
            if (not result or len(result.strip()) < 50 or result.startswith(("Chưa cấu hình", "Lỗi kết nối", "Không thể kết nối"))
                    or len(clean_voiceover_script(result).strip()) < 20):
                raise ValueError(result or "AI chưa tạo được kịch bản")
            return result
        try:
            script = cached_script.read_text(encoding="utf-8") if cached_script else await attempt(
                store, run, "script", "AI biên tập và các nhà cung cấp dự phòng đã cấu hình", write_script, timeout=180)
        except Exception as exc:
            if not allow_fallbacks:
                raise
            store.notice(run, "script", f"AI biên tập không khả dụng: {safe_error(exc)}")
            script = source_script(source, post.title or "Bản tin", cfg)
            store.notice(run, "script", "Dùng các câu nguyên văn từ nguồn; chưa có biên tập 5W1H, đổi tít hoặc dịch bằng AI")
        script_path = store.artifact(run, "01-script.md", script)
        headline = headline_from_script(script, post.title or "Bản tin")
        if not cached_script:
            with SessionLocal() as write_db:
                write_db.add(ActionLog(user_id=user.id, action="ai_assist", entity_type="raw_post", entity_id=post.id,
                                       message="Kịch bản tích hợp", details=script))
                write_db.commit()
        store.stage(run, "script", "done", {"script": script_path})

        store.stage(run, "voice", "running")
        speech = clean_voiceover_script(script).strip()
        if len(speech) < 20:
            raise ValueError("Không tách được lời bình từ kịch bản")
        if len(speech) > settings.VOICE_MAX_TEXT_CHARS:
            raise ValueError("Lời bình vượt giới hạn TTS; hãy giảm độ dài kịch bản")
        # A run owns narration artifacts only. Human editorial content and its
        # approval must survive all later TTS/image/render failures unchanged.
        narration_path = store.artifact(run, "02-narration.txt", speech)
        store.stage(run, "voice", "running", {"narration": narration_path})
        with SessionLocal() as settings_db:
            row = settings_db.query(AppSetting).filter_by(key="default_video_voice").first()
            saved_voice = str(row.value or "").strip() if row else ""
        voice = run.get("settings", {}).get("voice_key", saved_voice)
        selected_voice = voice
        voices = voice_candidates(selected_voice, cfg["language"], list_voices(user), allow_fallbacks=allow_fallbacks)
        if not voices:
            raise ValueError("Không có giọng khả dụng đúng ngôn ngữ đã chọn; lưu một giọng rồi Thử lại")
        try:
            raw_speed = (saved.get("voice") or {}).get("speed")
            speed = 1.0 if raw_speed is None else float(raw_speed)
            if not math.isfinite(speed) or not .5 <= speed <= 2:
                raise ValueError("Tốc độ ngoài khoảng hỗ trợ")
        except (ValueError, TypeError, AttributeError):
            if not allow_fallbacks:
                raise ValueError("Tốc độ giọng trong thiết kế đã lưu không hợp lệ; hãy lưu lại giá trị từ 0,5× đến 2×")
            speed = 1.0
            store.notice(run, "voice", "Thiết lập tốc độ giọng lỗi; dùng tốc độ chuẩn 1×")
        audio = folder / "02-voice.mp3"
        srt_path = folder / "02-subtitles.srt"
        import hashlib
        speech_hash = hashlib.sha256(speech.encode()).hexdigest()
        reuse_audio = (cached_audio and run.get("requested_voice", run.get("voice_key")) == selected_voice
                       and (allow_fallbacks or run.get("voice_key") == selected_voice)
                       and run.get("voice_speed") == speed and run.get("speech_hash", speech_hash) == speech_hash)
        if reuse_audio:
            audio = cached_audio
            voice = run.get("voice_key") or voices[0]
            measured = await run_blocking(get_media_duration_seconds, str(audio))
            if not math.isfinite(measured) or measured <= 0:
                reuse_audio = False
                audio = folder / "02-voice.mp3"
                store.notice(run, "voice", "Tệp TTS đã lưu bị hỏng; thử tạo lại với các giọng khả dụng")
        if not reuse_audio and srt_path.is_file():
            srt_path.unlink()
        if not reuse_audio:
            errors = []
            for voice in voices:
                if voice != selected_voice:
                    store.notice(run, "voice", f"Chuyển giọng dự phòng cùng ngôn ngữ: {selected_voice or 'chưa lưu giọng'} → {voice}")
                async def speak():
                    if srt_path.is_file():
                        srt_path.unlink()
                    ok = await synthesize_to_file(speech, voice, audio, speed, allow_fallback=False,
                                                  subtitle_path=srt_path, raise_on_error=True)
                    if not ok or not audio.is_file():
                        raise ValueError("Không tạo được tệp TTS")
                    measured = await run_blocking(get_media_duration_seconds, str(audio))
                    if not math.isfinite(measured) or measured <= 0:
                        raise ValueError("Âm thanh TTS không có thời lượng hợp lệ")
                    return True
                try:
                    await attempt(store, run, "voice", f"TTS {voice}", speak)
                    break
                except Exception as exc:
                    errors.append(safe_error(exc))
            else:
                raise ValueError("Các giọng cùng ngôn ngữ đều thất bại; giữ kịch bản để Thử lại. " + " | ".join(errors))
        duration = await run_blocking(get_media_duration_seconds, str(audio))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("TTS không có thời lượng hợp lệ")
        run["actual_voice_duration"] = duration
        store.save(run)
        if cfg.get("script_length") == "youtube_3_5m" and not 180 <= duration <= 300:
            raise ValueError(f"Lời đọc dài {duration:.2f} giây, chưa khớp cài đặt 3–5 phút; Thử lại sẽ tạo lại kịch bản từ nguồn")
        estimated_srt = False
        try:
            srt = srt_path.read_text(encoding="utf-8")
            cues = parse_srt_subtitles(srt)
            align_scenes_to_srt([{"spoken_text": speech}], cues, duration)
        except (OSError, ValueError, KeyError, TypeError):
            if not allow_fallbacks:
                raise ValueError("Giọng đã lưu chưa trả về mốc SRT hợp lệ khớp lời bình; chưa thể căn ảnh chính xác theo lời đọc")
            generate_srt_subtitles(speech, duration, srt_path, max_chars=42)
            srt = srt_path.read_text(encoding="utf-8")
            cues = parse_srt_subtitles(srt)
            align_scenes_to_srt([{"spoken_text": speech}], cues, duration)
            estimated_srt = True
            store.notice(run, "voice", "Thiếu hoặc lỗi mốc phụ đề TTS; dùng SRT ước lượng theo lời đọc và thời lượng âm thanh thật")
        run.update({"voice_key": voice, "requested_voice": selected_voice, "voice_speed": speed, "speech_hash": speech_hash})
        store.stage(run, "voice", "done", {"narration": narration_path, "audio": str(audio), "srt": str(srt_path)},
                    f"{voice} · {duration:.2f} giây · " + ("SRT ước lượng theo lời đọc" if estimated_srt else "SRT đã kiểm tra"))

        store.stage(run, "scenes", "running")
        response_path = str(folder / "03-scenes-provider.txt")
        async def analyze():
            try:
                result = await analyze_script_scenes(script, aspect_ratio=cfg["aspect_ratio"], user_id=user.id,
                                                    narration_text=speech, response_path=response_path)
            finally:
                responses = {"provider_response": response_path} if Path(response_path).is_file() else {}
                responses.update({f"provider_batch_{index}": str(path) for index, path in enumerate(
                    sorted(folder.glob("03-scenes-provider.batch-[0-9][0-9][0-9].txt")), 1)})
                if responses:
                    store.stage(run, "scenes", "running", responses)
            if not result or any(not str(s.get("ai_prompt") or "").strip() for s in result):
                raise ValueError("AI không trả đủ phân cảnh và prompt")
            align_scenes_to_srt(result, cues, duration)
            return result
        try:
            scenes = json.loads(cached_scenes.read_text(encoding="utf-8")) if cached_scenes else None
            if scenes:
                if not isinstance(scenes, list) or any(not str(s.get("ai_prompt") or "").strip() for s in scenes):
                    raise ValueError("Phân cảnh đã lưu thiếu prompt")
                align_scenes_to_srt(scenes, cues, duration)
            else:
                scenes = await attempt(store, run, "scenes", "AI phân cảnh theo lời đọc", analyze, timeout=180)
        except Exception as exc:
            if not allow_fallbacks:
                raise
            store.notice(run, "scenes", f"Dùng phân cảnh theo mốc SRT, giữ nguyên toàn bộ lời đọc: {safe_error(exc)}")
            scenes = scenes_from_cues(cues, duration, cfg["aspect_ratio"])
        timing = align_scenes_to_srt(scenes, cues, duration)
        if Path(response_path).is_file():
            store.stage(run, "scenes", "running", {"provider_response": response_path})
        for i, scene in enumerate(scenes, 1):
            scene["scene_id"] = i
            if not str(scene.get("ai_prompt") or "").strip():
                raise ValueError(f"Cảnh {i} thiếu prompt chi tiết")
        scene_path = store.artifact(run, "03-scenes.json", scenes)
        store.stage(run, "scenes", "done", {"scenes": scene_path}, f"{len(scenes)} phân cảnh và prompt")

        store.stage(run, "images", "running")
        flow = (run.get("settings", {}).get("image_override")
                or run.get("settings", {}).get("image") or get_flow_config())
        engine, model = str(flow.get("engine") or "flow"), flow.get("model")
        use_source_photo = engine == "source_photo"
        providers = [] if use_source_photo else configured_images(
            {"engine": engine, "model": model}, allow_fallbacks=allow_fallbacks)
        unavailable = set()
        photos = local_photos(post, source_only=use_source_photo)
        if use_source_photo and not photos:
            raise ValueError("Chưa có ảnh gốc của bài đã tải về; hãy tải ảnh nguồn trước khi tiếp tục mà không dùng Flow")
        image_config = {"engine": engine, "model": model, "aspect_ratio": cfg["aspect_ratio"],
                        "allow_fallbacks": allow_fallbacks,
                        "prompts": hashlib.sha256(json.dumps([s["ai_prompt"] for s in scenes], ensure_ascii=False).encode()).hexdigest()}
        config_changed = run.get("image_config") != image_config
        run["image_config"] = image_config
        if config_changed:
            next(s for s in run["stages"] if s["key"] == "images")["outputs"] = {}
            run["image_sources"] = {}
            store.save(run)
        # Runs created before recovery support have no provenance map yet.
        run.setdefault("image_sources", {})
        timeline = [None] * len(scenes)
        deferred_attempt_store = _DeferredAttemptStore(store)
        async def prepare_scene(index, scene, scene_timing):
            i = index + 1
            start, end = scene_timing
            image = folder / f"04-scene-{i:03d}.png"
            pending_image = image.with_name(image.stem + ".pending.png")
            store.stage(run, "images", "running", message=(f"Đang chuẩn bị ảnh gốc cho cảnh {i}/{len(scenes)}"
                        if use_source_photo else f"Đang vẽ cảnh {i}/{len(scenes)} · {engine}/{model}"), persist=False)
            reuse_image = not config_changed and str(image) in next(s for s in run["stages"] if s["key"] == "images")["outputs"].values() and image.is_file()
            if reuse_image:
                try:
                    valid_image(image)
                except Exception:
                    reuse_image = False
            provenance = run.setdefault("image_sources", {}).get(str(i), {}) if reuse_image else {}
            if not reuse_image:
                try:
                    async def generate_or_reuse():
                        for provider in providers:
                            provider_key = provider.get("engine") or "flow"
                            if provider_key in unavailable:
                                continue

                            async def draw():
                                if pending_image.exists():
                                    pending_image.unlink()
                                ok = await generate_image(scene["ai_prompt"], pending_image, aspect=cfg["aspect_ratio"],
                                    engine=provider_key, model=provider.get("model"), strict=True)
                                if not ok:
                                    return False
                                valid_image(pending_image)
                                pending_image.replace(image)
                                return valid_image(image)
                            try:
                                await attempt(deferred_attempt_store, run, "images", f"Cảnh {i} · {provider_key}/{provider.get('model') or 'mặc định'}", draw, timeout=330 if provider_key == "xkiro" else 150)
                                provenance = {"kind": "ai", "engine": provider_key, "model": provider.get("model")}
                                if provider_key != engine:
                                    store.notice(run, "images", f"Cảnh {i}: dùng nhà cung cấp dự phòng {provider_key}")
                                break
                            except Exception as exc:
                                if not allow_fallbacks:
                                    raise
                                unavailable.add(provider_key)
                                store.notice(run, "images", f"{provider_key} không khả dụng; bỏ qua ở các cảnh còn lại: {safe_error(exc)}")
                        else:
                            if not allow_fallbacks and not use_source_photo:
                                raise ValueError(f"Nguồn ảnh {engine}/{model} chưa tạo được cảnh {i}; giữ nguyên cài đặt để Thử lại")
                            if photos:
                                from PIL import Image, ImageOps
                                original = photos[(i - 1) % len(photos)]
                                with Image.open(original) as photo:
                                    ImageOps.exif_transpose(photo).convert("RGB").save(pending_image, "PNG")
                                provenance = {"kind": "source_photo", "source": str(original)}
                                store.notice(run, "images", f"Cảnh {i}: dùng ảnh gốc của bài theo lựa chọn bỏ qua Flow; không phải ảnh AI mới"
                                             if use_source_photo else f"Cảnh {i}: dùng ảnh có sẵn của bài viết, không phải ảnh AI mới")
                            else:
                                create_news_card(headline, scene["spoken_text"], pending_image, cfg["aspect_ratio"])
                                provenance = {"kind": "news_card"}
                                store.notice(run, "images", f"Cảnh {i}: dùng thẻ tin bằng chữ từ lời bình vì chưa có ảnh dùng được")
                            valid_image(pending_image)
                            pending_image.replace(image)
                        valid_image(image)
                    await generate_or_reuse()
                except BaseException:
                    pending_image.unlink(missing_ok=True)
                    raise
                run["image_sources"][str(i)] = provenance
                with SessionLocal() as write_db:
                    write_db.add(RawPostMedia(raw_post_id=post.id, media_type="photo", local_path=str(image),
                                              file_size_bytes=image.stat().st_size,
                                              origin="ai" if provenance.get("kind") == "ai" else "one_click_fallback"))
                    write_db.commit()
            timeline[index] = {"scene_id": i, "path": str(image), "start": start, "end": end, "prompt": scene["ai_prompt"]}
            # Each completed scene is a durable checkpoint; intermediate
            # "working on scene" messages are in-memory only.
            store.stage(run, "images", "running", {f"scene_{i}": str(image)},
                        message=f"Đã hoàn tất cảnh {i}/{len(scenes)}")

        outcomes = await gather_bounded(
            (lambda index=index, scene=scene: prepare_scene(index, scene, timing[index])
             for index, scene in enumerate(scenes)),
            IMAGE_CONCURRENCY,
            return_exceptions=True,
        )
        errors = [item for item in outcomes if isinstance(item, BaseException)]
        if errors:
            raise errors[0]
        store.stage(run, "images", "done", message=f"Đã chuẩn bị đủ {len(scenes)} ảnh; xem cảnh báo và nguồn ảnh nếu đã dùng dự phòng")

        store.stage(run, "timeline", "running")
        data = {"script": script, "voiceover": speech, "voice_key": voice, "voice_speed": speed,
                "voice_audio_path": str(audio), "voice_duration": duration, "scenes": scenes,
                "timeline_images": timeline, "subtitle_cues": cues, "subtitles_srt": srt,
                "headline": headline, "aspect_ratio": cfg["aspect_ratio"], "language": cfg["language"],
                "has_saved_design": isinstance(saved.get("objects"), list)}
        try:
            data["project"] = merge_auto_project(saved, data)
            if not isinstance(data["project"].get("objects"), list):
                raise ValueError("Thiết kế không có danh sách đối tượng hợp lệ")
        except (ValueError, TypeError, AttributeError) as exc:
            if not allow_fallbacks:
                raise
            store.notice(run, "timeline", f"Thiết kế đã lưu lỗi; dùng bố cục Studio mặc định: {safe_error(exc)}")
            data["project"] = merge_auto_project({}, data)
            data["has_saved_design"] = False
        payload = store.artifact(run, "05-studio.json", data)
        run["prepared_path"] = payload
        run["status"] = "prepared"
        store.stage(run, "timeline", "running", {"project": payload}, "Đã căn mốc SRT; đang chờ Studio lắp vào thiết kế đã lưu")
    except asyncio.CancelledError:
        store.fail(run, "Ứng dụng dừng trong khi đang xử lý; các đầu ra đã được giữ lại")
        raise
    except Exception as exc:
        if db is not None:
            db.rollback()
        logger.exception("One-click run %s failed", run["id"])
        store.fail(run, safe_error(exc))
    finally:
        if db is not None:
            db.close()
        TASKS.pop(run["id"], None)
