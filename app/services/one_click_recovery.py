"""Bounded, observable recovery using configured providers and real source assets."""
import asyncio
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.config import settings


def safe_error(error):
    detail = getattr(error, "detail", None)
    message = str(detail if detail else error)
    if isinstance(error, TimeoutError):
        message = "Hết thời gian chờ dịch vụ"
    message = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[redacted]", message)
    message = re.sub(r"(?i)((?:api[_-]?key|token|authorization|cookie|password|secret)[\s\"']*[:=][\s\"']*)[^\s,;&\"']+",
                     r"\1[redacted]", message)
    return message[:800]


async def attempt(store, run, key, label, operation, attempts=2, delay=1.0, timeout=None):
    """Retry a real operation at most twice; authorization/config errors fail fast."""
    stage = next(s for s in run["stages"] if s["key"] == key)
    for number in range(1, attempts + 1):
        started = time.monotonic()
        try:
            call = operation()
            result = await asyncio.wait_for(call, timeout) if timeout else await call
            if result is None or result is False or result == "" or result == []:
                raise ValueError("Không có đầu ra hợp lệ")
        except Exception as exc:
            error = safe_error(exc)
            stage.setdefault("attempts", []).append({"method": label, "attempt": number,
                "status": "failed", "error": error, "seconds": round(time.monotonic() - started, 2)})
            stage["attempts"] = stage["attempts"][-100:]
            store.save(run)
            if number == attempts or isinstance(exc, TimeoutError) or re.search(r"401|403|unauthorized|forbidden|chưa (?:có|cấu hình)|không có quyền|not finalized|not implemented", error, re.I):
                raise ValueError(f"{label}: {error}") from exc
            store.notice(run, key, f"{label} lỗi tạm thời; thử lại {number + 1}/{attempts}")
            await asyncio.sleep(delay * number)
        else:
            stage.setdefault("attempts", []).append({"method": label, "attempt": number,
                "status": "done", "seconds": round(time.monotonic() - started, 2)})
            stage["attempts"] = stage["attempts"][-100:]
            store.save(run)
            return result


def source_script(source, headline, config):
    """Extract existing sentences only. Never pretend an untranslated source is a translation."""
    language = config.get("language", "vi")
    script_ranges = {"vi": r"[đĐơƠưƯạ-ỹ]", "ja": r"[\u3040-\u30ff]",
                     "ko": r"[\uac00-\ud7af]", "zh": r"[\u4e00-\u9fff]", "th": r"[\u0e00-\u0e7f]"}
    if language not in script_ranges or not re.search(script_ranges[language], source):
        raise ValueError("AI chưa dịch được sang ngôn ngữ đã chọn; giữ nguồn để biên tập và thử lại")
    if language == "zh" and re.search(script_ranges["ja"] + "|" + script_ranges["ko"], source):
        raise ValueError("Chưa xác nhận được ngôn ngữ nguồn để dùng lời bình dự phòng")
    source = re.sub(r"https?://\S+", "", source).strip()
    minutes = {"shorts_60s": 1, "youtube_3_5m": 4, "podcast_10_15m": 12}.get(
        config.get("script_length"), float(config.get("custom_minutes", 1)))
    limit = min(settings.VOICE_MAX_TEXT_CHARS, max(300, int(minutes * 850)))
    sentences = re.split(r"(?<=[.!?。！？])\s*|\n+", source)
    parts = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(" ".join(parts + [sentence])) > limit:
            break
        parts.append(sentence)
    speech = " ".join(parts)
    if len(speech) < 20:
        raise ValueError("Nguồn chưa đủ câu hoàn chỉnh để làm lời bình dự phòng")
    return f"# TIÊU ĐỀ\n1. {headline}\n\n# 🎙️ LỜI BÌNH KỊCH BẢN VOICE-OVER\n{speech}\n\n# HASHTAGS ĐỀ XUẤT\n"


def voice_candidates(selected, language, voices, allow_fallbacks=True):
    from app.services.video_languages import normalize_edge_voice_key
    selected = normalize_edge_voice_key(selected)
    same = [v for v in voices if v.get("lang") == language]
    primary = next((v for v in same if v["key"] == selected), None)
    if not allow_fallbacks:
        if not primary:
            raise ValueError("Giọng lời bình đã lưu không khả dụng cho ngôn ngữ đã chọn; lưu lại giọng trong Phòng Giọng Đọc")
        return [primary["key"]]
    ordered = [primary] if primary else []
    def engine(voice):
        return "local" if voice.get("engine") in {"clone", "vieneu"} else voice.get("engine")
    remaining = [v for v in same if v["key"] != selected]
    # Reserve a slot for another online voice instead of exhausting the budget
    # on presets and clone profiles backed by the same unavailable local engine.
    alternate = next((v for v in remaining if not primary or engine(v) != engine(primary)), None)
    if alternate:
        ordered.append(alternate)
    if primary:
        sibling = next((v for v in remaining if engine(v) == engine(primary)), None)
        if sibling:
            ordered.append(sibling)
    ordered += remaining
    return list(dict.fromkeys(v["key"] for v in ordered))[:3]


def scenes_from_cues(cues, duration, aspect, target_seconds=10):
    from app.services.one_click_video import align_scenes_to_srt
    if not cues:
        raise ValueError("Không có SRT để chia cảnh dự phòng")
    groups, current = [], []
    for cue in cues:
        current.append(cue)
        if float(cue["end"]) - float(current[0]["start"]) >= target_seconds:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    scenes = []
    for index, group in enumerate(groups, 1):
        speech = " ".join(str(c["text"]) for c in group)
        scenes.append({"scene_id": index, "spoken_text": speech,
            "ai_prompt": f"Editorial illustration, {aspect}, no text, no logos, no identifiable real faces. "
                         f"Illustrate this narration without adding factual claims: {speech}"})
    align_scenes_to_srt(scenes, cues, duration)
    return scenes


def configured_images(primary, allow_fallbacks=True):
    if not allow_fallbacks:
        if not primary.get("engine") or not primary.get("model"):
            raise ValueError("Chưa lưu đầy đủ nguồn và model tạo ảnh")
        return [primary]
    from app.services.ai_image import IMAGE_PROVIDERS
    from app.services.ai_key_router import resolve_candidates
    from app.services.flow_service import get_flow_config
    options = [primary]
    for candidate in resolve_candidates(task="image_gen"):
        provider = str(candidate.get("provider") or "").lower()
        if provider in IMAGE_PROVIDERS and candidate.get("api_key"):
            options.append({"engine": provider, "model": candidate.get("model")})
    config = get_flow_config()
    for provider, setting in (("gemini", "GEMINI_API_KEY"), ("openai", "OPENAI_API_KEY"),
                              ("pollinations", "POLLINATIONS_API_KEY"), ("kira", "KIRA_API_KEY"), ("xkiro", "XKIRO_API_KEY")):
        if getattr(settings, setting, "") or os.environ.get(setting) or config.get(provider + "_api_key"):
            options.append({"engine": provider, "model": None})
    unique = {}
    for option in options:
        unique.setdefault(option.get("engine") or "flow", option)
    return list(unique.values())[:3]


def valid_image(path):
    with Image.open(path) as image:
        image.verify()
    return True


def local_photos(post, source_only=False):
    from app.web.routes.api_routes import _resolve_input_media
    photos = []
    for media in post.media_items or []:
        if source_only and media.origin != "source":
            continue
        if media.media_type != "photo" or not media.file_path or str(media.file_path).startswith("http"):
            continue
        try:
            path = _resolve_input_media(str(media.file_path), "ảnh nguồn")
            valid_image(path)
            if path not in photos:
                photos.append(path)
        except Exception:
            continue
    return photos


def _font(size, text=""):
    windows = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    multilingual = []
    for pattern, filename in ((r"[\u3040-\u30ff]", "meiryo.ttc"), (r"[\uac00-\ud7af]", "malgun.ttf"),
                              (r"[\u4e00-\u9fff]", "msyh.ttc"), (r"[\u0e00-\u0e7f]", "LeelawUI.ttf")):
        if re.search(pattern, text):
            multilingual.extend([windows / filename, Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")])
    candidates = [*multilingual, settings.app_dir / "web/static/fonts/InterVariable.woff2",
                  windows / "arial.ttf",
                  Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    for path in candidates:
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def create_news_card(headline, narration, output, aspect):
    """A real editorial text card, explicitly different from an AI-generated photo."""
    from app.services.video_editor_service import FRAME_SIZES
    width, height = FRAME_SIZES[aspect]
    image = Image.new("RGB", (width, height), "#0f172a")
    draw = ImageDraw.Draw(image)
    margin = int(width * .08)
    draw.rectangle((margin, height * .13, width - margin, height * .14), fill="#38bdf8")
    text = f"{headline}\n\n{narration}"
    for size in range(max(24, int(width * .045)), 17, -2):
        font = _font(size, text)
        lines = []
        for paragraph in text.splitlines():
            line = ""
            for word in re.findall(r"\S+\s*", paragraph):
                if line and draw.textlength((line + word).rstrip(), font=font) > width - margin * 2:
                    lines.append(line.rstrip())
                    line = ""
                for char in word:
                    if draw.textlength(line + char, font=font) > width - margin * 2:
                        lines.append(line.rstrip())
                        line = ""
                    line += char
            lines.append(line.rstrip())
        line_height = int(size * 1.45)
        if len(lines) * line_height < height * .66:
            break
    y = int(height * .2)
    for line in lines:
        if y + line_height > height * .88:
            break
        draw.text((margin, y), line, font=font, fill="white")
        y += line_height
    image.save(output, "PNG")
    return Path(output)


def _stamp(seconds):
    milliseconds = max(0, round(seconds * 1000))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    seconds, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _ass_stamp(seconds):
    centiseconds = max(0, round(seconds * 100))
    hours, centiseconds = divmod(centiseconds, 360_000)
    minutes, centiseconds = divmod(centiseconds, 6000)
    seconds, centiseconds = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def verify_video(path, duration=None):
    from app.services import proc
    result = proc.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,codec_name", "-of", "json", str(path)], timeout=20)
    if result.returncode:
        raise ValueError("FFprobe không đọc được video dự phòng")
    probe = json.loads(result.stdout)
    streams = {s["codec_type"]: s for s in probe.get("streams", [])}
    actual = float(probe.get("format", {}).get("duration", 0))
    if (not math.isfinite(actual) or actual <= 0 or streams.get("video", {}).get("codec_name") != "h264"
            or streams.get("audio", {}).get("codec_name") != "aac"
            or (duration and abs(actual - duration) > .3)):
        raise ValueError("Video phải có hình H264, lời đọc AAC và đúng thời lượng TTS")
    return actual


def render_simple_video(data, output):
    """Render one real scene per process, burn SRT, then mux the original narration."""
    from app.services import proc
    from app.services.one_click_video import align_scenes_to_srt
    from app.services.video_editor_service import FRAME_SIZES
    audio = Path(data["voice_audio_path"])
    if not audio.is_file():
        raise FileNotFoundError("Thiếu âm thanh TTS; không xuất video câm để báo thành công")
    duration = float(data["voice_duration"])
    cues, scenes = data["subtitle_cues"], data["timeline_images"]
    align_scenes_to_srt([{"spoken_text": " ".join(c["text"] for c in cues)}], cues, duration)
    width, height = FRAME_SIZES[data["aspect_ratio"]]
    cursor = 0.0
    for scene in scenes:
        if abs(float(scene["start"]) - cursor) > .05 or float(scene["end"]) <= cursor:
            raise ValueError("Timeline dự phòng không liên tục")
        valid_image(scene["path"])
        cursor = float(scene["end"])
    if not scenes or abs(cursor - duration) > .05:
        raise ValueError("Timeline dự phòng không phủ đủ âm thanh")
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="one_click_render_", dir=output.parent) as temp:
        folder = Path(temp)
        segments = []
        for index, scene in enumerate(scenes):
            # Quantize global boundaries once. Rounding each scene's duration
            # independently accumulates A/V drift in long videos.
            start_frame, end_frame = round(float(scene["start"]) * 25), round(float(scene["end"]) * 25)
            if end_frame <= start_frame:
                raise ValueError("Phân cảnh ngắn hơn một khung hình của bản dựng dự phòng")
            start, end = start_frame / 25, end_frame / 25
            # Explicit ASS resolution keeps portrait captions from being scaled
            # using libass's default 384x288 canvas (which makes them enormous).
            subtitles = [f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\n"
                "\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                "Alignment, MarginL, MarginR, MarginV, Encoding\n"
                f"Style: Default,Arial,{round(min(width,height)*.043)},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
                f"-1,0,0,0,100,100,0,0,1,2,1,2,{round(width*.07)},{round(width*.07)},{round(height*.09)},1\n"
                "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"]
            for cue in cues:
                a, b = max(start, float(cue["start"])), min(end, float(cue["end"]))
                if b > a:
                    text = str(cue["text"]).replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")
                    subtitles.append(f"Dialogue: 0,{_ass_stamp(a-start)},{_ass_stamp(b-start)},Default,,0,0,0,,{text}\n")
            srt_name = f"captions_{index:04d}.ass"
            (folder / srt_name).write_text("\n".join(subtitles), encoding="utf-8")
            segment = folder / f"part_{index:04d}.mp4"
            vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                  f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x0f172a,setsar=1,"
                  f"ass={srt_name}")
            result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-filter_threads", "1", "-loop", "1",
                "-framerate", "25", "-i", str(Path(scene["path"]).resolve()), "-vf", vf, "-an", "-t", f"{end-start:.6f}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-threads", "2", "-pix_fmt", "yuv420p", str(segment)],
                cwd=folder, timeout=max(180, int((end-start) * 15)))
            if result.returncode:
                raise ValueError(f"Không xuất được cảnh dự phòng {index+1}: {result.stderr[-1200:]}")
            segments.append(segment)
        listing = folder / "segments.txt"
        listing.write_text("\n".join(f"file '{p.name}'" for p in segments), encoding="utf-8")
        try:
            volume = float((data.get("project", {}).get("voice") or {}).get("voice_volume", 1))
        except (TypeError, ValueError, AttributeError):
            volume = 1.0
        if not math.isfinite(volume):
            volume = 1.0
        result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
            "-i", str(audio.resolve()), "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-af", f"volume={max(0, min(3, volume)):.3f},aresample=async=1:first_pts=0", "-t", f"{duration:.6f}", "-movflags", "+faststart", str(output)],
            cwd=folder, timeout=max(180, int(duration * 5)))
        if result.returncode:
            raise ValueError(f"Không ghép được âm thanh dự phòng: {result.stderr[-1200:]}")
    verify_video(output, duration)
    output.with_suffix(".srt").write_text(data["subtitles_srt"], encoding="utf-8")
    return output
