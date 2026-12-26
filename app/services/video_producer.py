import os
import sys
import hashlib
import json
import logging
import math
import uuid
from pathlib import Path
from typing import List, Optional, Tuple, Dict, Any
from PIL import Image, ImageDraw, ImageFont

from app.config import settings
from app.services.voice_studio import synthesize_to_file
from app.services.proc import run_process_async, FFMPEG_BIN, FFPROBE_BIN

logger = logging.getLogger("ak_news.video_producer")

_FONT_CACHE: Dict[Tuple[int, bool, str], ImageFont.FreeTypeFont] = {}


async def _validate_generated_video_output(output_path: Path) -> float:
    """Require a readable video with narration before recording a successful render."""
    output_path = Path(output_path)
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError("Video đầu ra không tồn tại hoặc không có dữ liệu")
    code, stdout, stderr = await run_process_async([
        FFPROBE_BIN, "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json", str(output_path),
    ], timeout=30.0)
    if code != 0:
        raise RuntimeError(f"Không đọc được video đầu ra: {stderr[-1500:]}")
    try:
        probe = json.loads(stdout)
        duration = float(probe.get("format", {}).get("duration", 0))
        streams = probe.get("streams", [])
    except (ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError("Không đọc được thời lượng video đầu ra") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("Video đầu ra không có thời lượng hợp lệ")
    if not any(s.get("codec_type") == "video" and s.get("width", 0) > 0 and s.get("height", 0) > 0 for s in streams):
        raise RuntimeError("Video đầu ra không có luồng hình ảnh hợp lệ")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise RuntimeError("Video đầu ra thiếu luồng âm thanh giọng đọc")
    return duration


def _record_generated_video(
    post_id: int,
    title: str,
    relative_path: str,
    duration: float,
    voice: Optional[str],
    record_id: Optional[int] = None,
) -> int:
    from app.database import SessionLocal
    from app.models import GeneratedVideo

    db = SessionLocal()
    try:
        if record_id is None:
            record = GeneratedVideo(raw_post_id=post_id, video_type="manual")
            db.add(record)
        else:
            record = db.query(GeneratedVideo).filter_by(id=record_id, raw_post_id=post_id).first()
            if record is None:
                raise RuntimeError("Không tìm thấy tác vụ video cần cập nhật")
        record.title = title
        record.output_path = relative_path
        record.duration_seconds = duration
        record.voice_used = voice
        record.status = "ready"
        record.error_message = None
        db.flush()
        video_id = record.id
        db.commit()
        return video_id
    except Exception as exc:
        db.rollback()
        logger.error(f"Cannot save generated video for post #{post_id}: {exc}")
        raise RuntimeError(
            f"Video đã dựng tại {relative_path} nhưng không lưu được vào Kho Video. "
            "Tệp video vẫn được giữ để khôi phục."
        ) from exc
    finally:
        db.close()


def get_font(size: int = 36, bold: bool = False, lang: str = "vi") -> ImageFont.FreeTypeFont:
    cache_key = (size, bold, lang.lower())
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]

    candidate_paths: List[str] = []
    
    if sys.platform == "win32":
        if lang in ("zh", "ja", "ko"):
            candidate_paths += [
                r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
                r"C:\Windows\Fonts\simhei.ttf",
                r"C:\Windows\Fonts\malgunbd.ttf" if bold else r"C:\Windows\Fonts\malgun.ttf",
                r"C:\Windows\Fonts\meiryob.ttc" if bold else r"C:\Windows\Fonts\meiryo.ttc",
            ]
        elif lang == "th":
            candidate_paths += [
                r"C:\Windows\Fonts\tahomabd.ttf" if bold else r"C:\Windows\Fonts\tahoma.ttf",
            ]
        
        if bold:
            candidate_paths += [
                r"C:\Windows\Fonts\arialbd.ttf",
                r"C:\Windows\Fonts\tahomabd.ttf",
                r"C:\Windows\Fonts\segoeuib.ttf",
            ]
        else:
            candidate_paths += [
                r"C:\Windows\Fonts\arial.ttf",
                r"C:\Windows\Fonts\tahoma.ttf",
                r"C:\Windows\Fonts\segoeui.ttf",
            ]
    elif sys.platform == "darwin":
        candidate_paths += [
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Supplemental/Tahoma Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Tahoma.ttf",
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        ]
    else:  # Linux
        candidate_paths += [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        ]

    chosen_font = None
    for path in candidate_paths:
        if os.path.exists(path):
            try:
                chosen_font = ImageFont.truetype(path, size)
                break
            except Exception:
                continue

    if chosen_font is None:
        try:
            chosen_font = ImageFont.load_default()
            logger.warning("No TTF font found on system; falling back to default bitmap font.")
        except Exception:
            pass

    _FONT_CACHE[cache_key] = chosen_font
    return chosen_font

def _break_long_word(word: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    parts = []
    current = ""
    for char in word:
        test = current + char
        try:
            w = font.getlength(test)
        except Exception:
            w = len(test) * 15
        if w <= max_width or not current:
            current = test
        else:
            parts.append(current)
            current = char
    if current:
        parts.append(current)
    return parts

def wrap_text(text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    lines = []
    paragraphs = text.split("\n")
    for para in paragraphs:
        if not para.strip():
            lines.append("")
            continue
        words = para.split()
        current_line = []
        for word in words:
            test_line = " ".join(current_line + [word])
            try:
                line_w = font.getlength(test_line)
            except Exception:
                line_w = len(test_line) * 15

            if line_w <= max_width:
                current_line.append(word)
            else:
                if current_line:
                    lines.append(" ".join(current_line))
                    current_line = [word]
                else:
                    parts = _break_long_word(word, font, max_width)
                    lines.extend(parts[:-1])
                    current_line = [parts[-1]] if parts else []
        if current_line:
            lines.append(" ".join(current_line))
    return lines

def create_title_card(
    title: str,
    source_name: str = "iNew News",
    width: int = 1080,
    height: int = 1920,
    theme: str = "dark",
    output_path: Optional[Path] = None,
) -> Path:
    bg_color = (15, 18, 25, 255) if theme == "dark" else (240, 243, 246, 255)
    text_color = (255, 255, 255, 255) if theme == "dark" else (20, 24, 33, 255)
    accent_color = (220, 38, 38, 255)  # Crimson Red

    img = Image.new("RGBA", (width, height), bg_color)
    draw = ImageDraw.Draw(img)

    # Accent banner on top
    draw.rectangle([(0, 0), (width, 24)], fill=accent_color)

    # Source Name & Header
    font_sub = get_font(size=32, bold=True)
    draw.text((80, 120), source_name.upper(), fill=accent_color, font=font_sub)

    # Title with word wrap
    font_title = get_font(size=64, bold=True)
    wrapped_lines = wrap_text(title, font_title, max_width=width - 160)

    start_y = 200
    line_height = 80
    for line in wrapped_lines[:6]:
        draw.text((80, start_y), line, fill=text_color, font=font_title)
        start_y += line_height

    if output_path is None:
        output_path = settings.final_outputs_dir / "title_card.png"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(output_path), "PNG")
    return output_path

def create_capcut_instructions(
    capcut_dir: Path,
    post_id: int,
    audio_file: str,
    subtitle_file: str,
    media_files: List[str]
) -> Path:
    capcut_dir.mkdir(parents=True, exist_ok=True)
    doc_path = capcut_dir / "HUONG_DAN_CAPCUT.txt"
    content = f"""=== HƯỚNG DẪN IMPORT GÓI TÀI NGUYÊN VIDEO CAPCUT (POST #{post_id}) ===

Thư mục này chứa đầy đủ tài nguyên đã được iNew tự động bóc tách và tạo sẵn:

1. FILE ÂM THANH VOICE-OVER:
   - File: {audio_file}
   - Import vào track âm thanh chính của dự án CapCut.

2. FILE PHỤ ĐỀ CHUẨN TỰ ĐỘNG (SRT):
   - File: {subtitle_file}
   - Mở CapCut -> Text -> Local Subtitles -> Chọn file .srt này để hiện phụ đề đồng bộ 100%.

3. DANH SÁCH FILE ẢNH / VIDEO NGUYÊN BẢN:
"""
    for idx, f in enumerate(media_files, 1):
        content += f"   [{idx}] {f}\n"

    content += """
4. CÁC BƯỚC THỰC HIỆN TRÊN CAPCUT:
   - Bước 1: Kéo toàn bộ ảnh/video vào Timeline.
   - Bước 2: Kéo file Voiceover MP3 vào Audio Track.
   - Bước 3: Import file SRT vào Subtitle Track.
   - Bước 4: Chọn tỷ lệ khung hình 9:16 (TikTok/Reels/Shorts).
   - Bước 5: Bấm Xuất (Export) 1080p 60fps để đăng tải đa nền tảng!
"""
    doc_path.write_text(content, encoding="utf-8")
    return doc_path

async def create_ken_burns_scene_clip(
    image_path: Path | str,
    duration: float,
    output_path: Path | str,
    width: int = 1080,
    height: int = 1920,
    effect: str = "zoom_in",
    fps: int = 25,
    preset: str = "fast"
) -> bool:
    """
    Tạo một clip video ngắn từ hình ảnh tĩnh với hiệu ứng chuyển động Ken Burns mượt mà.
    Hỗ trợ 4 kiểu chuyển động: zoom_in, zoom_out, pan_left (trái qua phải), pan_right (phải qua trái).
    Tự động áp dụng cơ chế 2x Pre-scaling để triệt tiêu hiện tượng giật hình (jitter/pixelation).
    Lưu ý quan trọng: biến frame count (num_frames) được tính toán số nguyên trực tiếp trong Python string
    để khắc phục lỗi FFmpeg zoompan không nhận diện biến 'd' trong biểu thức toán học nội tại.
    """
    img_p = Path(image_path)
    if not img_p.is_file():
        logger.warning(f"create_ken_burns_scene_clip: file ảnh không tồn tại: {image_path}")
        return False

    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    dur = max(1.0, float(duration))
    num_frames = max(fps, int(round(dur * fps)))

    # Chọn công thức chuyển động phù hợp
    eff = effect.lower().strip()
    if eff == "zoom_out":
        z_expr = f"max(1.10-0.10*(on/{num_frames}),1.00)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif eff in ("pan_left", "pan_lr", "pan_left_to_right"):
        z_expr = "1.10"
        x_expr = f"(iw-iw/zoom)*(on/{num_frames})"
        y_expr = "ih/2-(ih/zoom/2)"
    elif eff in ("pan_right", "pan_rl", "pan_right_to_left"):
        z_expr = "1.10"
        x_expr = f"(iw-iw/zoom)*(1-(on/{num_frames}))"
        y_expr = "ih/2-(ih/zoom/2)"
    else:  # default "zoom_in"
        z_expr = f"min(1.0+0.10*(on/{num_frames}),1.10)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"

    # Pre-scale lên 2x để đảm bảo độ nét và khử răng cưa (tối đa 4K để tối ưu RAM/CPU)
    if width > 1920 or height > 1920:
        scale_w = width
        scale_h = height
    else:
        scale_w = min(3840, 2 * width)
        scale_h = min(3840, 2 * height)
    vf = (
        f"scale={scale_w}:{scale_h}:force_original_aspect_ratio=increase,"
        f"crop={scale_w}:{scale_h},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={num_frames}:s={width}x{height}:fps={fps},"
        f"format=yuv420p"
    )

    cmd = [
        FFMPEG_BIN, "-y",
        "-i", str(img_p),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", preset,
        "-t", f"{dur:.3f}",
        str(out_p)
    ]

    try:
        code, stdout, stderr = await run_process_async(cmd)
        if code == 0 and out_p.exists() and out_p.stat().st_size > 1000:
            return True
        logger.warning(f"Ken Burns clip render failed ({code}): {stderr[:300]}")
    except Exception as e:
        logger.warning(f"Ken Burns clip execution error: {e}")

    # Fallback an toàn: render ảnh tĩnh đơn giản có kích thước chuẩn
    try:
        fallback_vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},format=yuv420p"
        fallback_cmd = [
            FFMPEG_BIN, "-y",
            "-loop", "1",
            "-i", str(img_p),
            "-vf", fallback_vf,
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-t", f"{dur:.3f}",
            str(out_p)
        ]
        code, _, _ = await run_process_async(fallback_cmd)
        return code == 0 and out_p.exists()
    except Exception as fe:
        logger.warning(f"Ken Burns fallback clip failed: {fe}")
        return False

def calculate_scene_durations(scenes: List[Dict[str, Any]], total_duration: float) -> List[float]:
    """
    Phân bổ thời lượng hiển thị từng phân cảnh theo tỷ lệ số từ trong câu lời bình (spoken_text),
    khớp chuẩn xác với thời lượng đọc phát thanh của giọng TTS.
    """
    if not scenes:
        return []
    if len(scenes) == 1:
        return [max(2.0, float(total_duration))]

    word_counts = []
    for sc in scenes:
        text = sc.get("spoken_text") or sc.get("text") or sc.get("scene_description") or ""
        words = len(text.split())
        word_counts.append(max(1, words))

    total_words = max(1, sum(word_counts))
    durations = []
    accum = 0.0

    for idx, wc in enumerate(word_counts):
        if idx == len(word_counts) - 1:
            d = max(1.5, round(total_duration - accum, 2))
        else:
            d = max(1.5, round((wc / total_words) * total_duration, 2))
            accum += d
        durations.append(d)

    return durations

async def produce_full_video_pipeline(
    post_id: int,
    script_text: Optional[str] = None,
    voice_key: Optional[str] = None,
    hook_title: str = "",
    source_title: str = "iNew",
    media_paths: Optional[List[str]] = None,
    theme: str = "red",
    voice: Optional[str] = None,
    speed: float = 1.0,
    language: str = "vi",
    aspect_ratio: str = "9:16",
    scenes: Optional[List[Dict[str, Any]]] = None,
    scene_images: Optional[List[str]] = None,
    burn_subtitles: bool = True,
    *args,
    **kwargs
) -> Dict[str, Any]:
    """
    Quy trình sản xuất video tự động đa phân cảnh kèm hiệu ứng chuyển động Ken Burns:
    1. Tổng hợp giọng đọc TTS (voiceover.mp3) và đo thời lượng thực tế
    2. Sinh thẻ mở đầu (title card) chuẩn nhận diện thương hiệu
    3. Tạo file phụ đề đồng bộ (.srt)
    4. Sinh tài liệu gói CapCut (HUONG_DAN_CAPCUT.txt)
    5. Tạo các clip phân cảnh có hiệu ứng chuyển động Ken Burns (zoom_in / pan_left / zoom_out / pan_right)
    6. Ghép nối chuỗi phân cảnh qua FFmpeg concat demuxer (-c copy)
    7. Lồng tiếng và ép phụ đề (burned subtitles) lên video thành phẩm
    8. Ghi nhận cơ sở dữ liệu GeneratedVideo và trả kết quả đồng bộ cho UI & API
    """
    from app.database import SessionLocal
    from app.models import RawPost
    from app.services.video_remixer import get_media_duration_seconds, generate_srt_subtitles

    db = SessionLocal()
    post_title = ""
    post_resolved = ""
    source_title_val = ""
    db_media_paths: List[str] = []
    try:
        post = db.query(RawPost).filter_by(id=post_id).first()
        if post:
            post_title = post.title or ""
            post_resolved = post.resolved_text or post.title or ""
            if post.source:
                source_title_val = post.source.title or ""
            if hasattr(post, "media_items"):
                for m in post.media_items:
                    if m.media_type == "photo" and m.local_path and os.path.isfile(str(m.local_path)):
                        db_media_paths.append(str(m.local_path))
    finally:
        db.close()

    # Xác định kịch bản và lời bình
    if not script_text:
        script_text = post_resolved or post_title or "Bản tin thời sự tự động từ iNew."

    from app.services.voice_studio import clean_voiceover_script
    from app.services.video_languages import default_voice_for
    clean_speech = clean_voiceover_script(script_text)
    max_voice_chars = getattr(settings, "VOICE_MAX_TEXT_CHARS", 10000)
    if not clean_speech.strip():
        clean_speech = script_text[:max_voice_chars]

    chosen_voice = voice_key or voice or default_voice_for(language)
    title_text = hook_title or (post_title if post_title else script_text[:80])
    src_title = source_title or (source_title_val if source_title_val else "iNew News")

    out_dir = settings.final_outputs_dir / f"post_{post_id}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Tổng hợp giọng đọc phát thanh TTS
    audio_fingerprint = hashlib.sha256(
        f"{chosen_voice}:{speed:.3f}:{clean_speech[:max_voice_chars]}".encode("utf-8")
    ).hexdigest()[:16]
    audio_path = out_dir / f"voice_{post_id}_{audio_fingerprint}.mp3"
    dur = get_media_duration_seconds(str(audio_path)) if audio_path.is_file() else 0.0
    if dur <= 0:
        audio_path.unlink(missing_ok=True)
        ok_audio = await synthesize_to_file(clean_speech[:max_voice_chars], chosen_voice, audio_path, speed=speed)
        if not ok_audio:
            raise RuntimeError(f"Không thể tổng hợp giọng đọc bằng {chosen_voice}")
        dur = get_media_duration_seconds(str(audio_path))
    if dur <= 0:
        raise RuntimeError("File giọng đọc không có thời lượng hợp lệ")

    # 2. Sinh thẻ mở đầu Title Card
    dims_map = {
        "9:16": (1080, 1920),
        "16:9": (1920, 1080),
        "1:1": (1080, 1080),
        "4:5": (1080, 1350),
        "3:4": (1080, 1440),
        "4:3": (1440, 1080),
        "9:16_4k": (2160, 3840),
        "16:9_4k": (3840, 2160),
        "1:1_2k": (2160, 2160),
        "21:9": (2560, 1080),
    }
    w, h = dims_map.get(aspect_ratio, (1080, 1920))
    card_path = out_dir / f"title_card_{post_id}.png"
    create_title_card(
        title_text,
        source_name=src_title,
        width=w,
        height=h,
        output_path=card_path,
        theme="dark" if theme == "dark" else "light"
    )

    # 3. Phụ đề SRT
    sub_srt_path = out_dir / f"subtitles_{post_id}.srt"
    generate_srt_subtitles(clean_speech[:max_voice_chars], dur, sub_srt_path)

    # 4. Gói hướng dẫn CapCut
    all_media_files = [os.path.basename(p) for p in (media_paths or [])]
    doc_file = create_capcut_instructions(
        out_dir,
        post_id=post_id,
        audio_file=audio_path.name,
        subtitle_file=sub_srt_path.name,
        media_files=all_media_files
    )

    # 5. Phân tích ảnh và thời lượng từng phân cảnh
    final_video_path = out_dir / f"video_{post_id}_{uuid.uuid4().hex[:12]}.mp4"
    temp_concat_video = out_dir / f"temp_concat_{post_id}.mp4"
    concat_list_file = out_dir / f"concat_list_{post_id}.txt"

    # Chuẩn bị danh sách ảnh đại diện cho các cảnh
    target_scenes = list(scenes) if scenes else []
    scene_img_list = list(scene_images) if scene_images else []

    # Thu thập ảnh gốc từ post nếu thiếu
    fallback_images: List[str] = []
    if media_paths:
        fallback_images.extend([p for p in media_paths if os.path.isfile(p)])
    if db_media_paths:
        fallback_images.extend(db_media_paths)
    if not fallback_images and card_path.is_file():
        fallback_images.append(str(card_path))

    # Nếu không có scenes truyền vào, tự động dựng cảnh từ ảnh hoặc title card
    if not target_scenes:
        if fallback_images:
            target_scenes = [{"scene_id": idx + 1, "image_path": img} for idx, img in enumerate(fallback_images[:50])]
        else:
            target_scenes = [{"scene_id": 1, "image_path": str(card_path)}]

    scene_durations = calculate_scene_durations(target_scenes, dur)
    if scene_durations:
        scene_durations[-1] += 0.5  # Buffer to ensure video stream covers audio without truncation
    motion_effects = ["zoom_in", "pan_left", "zoom_out", "pan_right"]
    rendered_clips: List[Path] = []

    try:
        # 6. Render từng clip phân cảnh với chuyển động Ken Burns
        for idx, sc in enumerate(target_scenes):
            sc_dur = scene_durations[idx] if idx < len(scene_durations) else 3.0
            clip_path = out_dir / f"scene_clip_{post_id}_{idx}.mp4"
            effect = motion_effects[idx % len(motion_effects)]

            # Tìm ảnh cho phân cảnh
            candidate_img: Optional[str] = None
            if idx < len(scene_img_list) and scene_img_list[idx] and os.path.isfile(scene_img_list[idx]):
                candidate_img = scene_img_list[idx]
            elif sc.get("image_path") and os.path.isfile(sc.get("image_path")):
                candidate_img = sc.get("image_path")
            elif sc.get("file_path") and os.path.isfile(sc.get("file_path")):
                candidate_img = sc.get("file_path")
            elif sc.get("local_path") and os.path.isfile(sc.get("local_path")):
                candidate_img = sc.get("local_path")
            elif fallback_images:
                candidate_img = fallback_images[idx % len(fallback_images)]
            else:
                candidate_img = str(card_path)

            ok_clip = await create_ken_burns_scene_clip(
                image_path=candidate_img,
                duration=sc_dur,
                output_path=clip_path,
                width=w,
                height=h,
                effect=effect,
                fps=25,
                preset="fast"
            )
            if ok_clip and clip_path.exists():
                rendered_clips.append(clip_path)

        # 7. Ghép chuỗi các phân cảnh bằng Concat Demuxer
        multi_scene_success = False
        if len(rendered_clips) > 0:
            lines = [f"file '{c.name}'\n" for c in rendered_clips]
            concat_list_file.write_text("".join(lines), encoding="utf-8")

            concat_cmd = [
                FFMPEG_BIN, "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", concat_list_file.name,
                "-c", "copy",
                temp_concat_video.name
            ]
            code, stdout, stderr = await run_process_async(concat_cmd, cwd=str(out_dir))
            if code == 0 and temp_concat_video.exists():
                multi_scene_success = True

        # 8. Hoàn thiện video: Ghép âm thanh lồng tiếng và ép phụ đề
        video_rendered = False
        if multi_scene_success and temp_concat_video.exists():
            if burn_subtitles and sub_srt_path.exists():
                font_size = 46 if h >= 3840 else (34 if h >= 2160 else 22)
                outline = 4 if h >= 2160 else 2
                burn_cmd = [
                    FFMPEG_BIN, "-y",
                    "-i", temp_concat_video.name,
                    "-i", audio_path.name,
                    "-vf", f"subtitles={sub_srt_path.name}:force_style='FontSize={font_size},PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline={outline}'",
                    "-c:v", "libx264",
                    "-preset", "fast",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-shortest",
                    final_video_path.name
                ]
                code, stdout, stderr = await run_process_async(burn_cmd, cwd=str(out_dir))
                if code == 0 and final_video_path.exists():
                    video_rendered = True

            if not video_rendered:
                mux_cmd = [
                    FFMPEG_BIN, "-y",
                    "-i", temp_concat_video.name,
                    "-i", audio_path.name,
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-shortest",
                    final_video_path.name
                ]
                code, stdout, stderr = await run_process_async(mux_cmd, cwd=str(out_dir))
                if code == 0 and final_video_path.exists():
                    video_rendered = True

        # Fallback dự phòng toàn diện: Dựng từ ảnh tĩnh duy nhất nếu toàn bộ multi-scene gặp sự cố
        if not video_rendered or not final_video_path.exists():
            bg_input = str(card_path)
            if fallback_images and os.path.isfile(fallback_images[0]):
                bg_input = fallback_images[0]

            single_cmd = [
                FFMPEG_BIN, "-y",
                "-loop", "1",
                "-i", bg_input,
                "-i", str(audio_path),
                "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},format=yuv420p",
                "-c:v", "libx264",
                "-preset", "fast",
                "-tune", "stillimage",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(final_video_path)
            ]
            code, stdout, stderr = await run_process_async(single_cmd)
            if code != 0:
                raise RuntimeError(f"FFmpeg không dựng được video có giọng đọc cho bài #{post_id}: {stderr[-1500:]}")

        dur = await _validate_generated_video_output(final_video_path)
    finally:
        # Dọn dẹp tệp tạm thời
        try:
            if temp_concat_video.exists():
                temp_concat_video.unlink()
            if concat_list_file.exists():
                concat_list_file.unlink()
            for c in rendered_clips:
                if c.exists():
                    c.unlink()
        except Exception as cln_e:
            logger.debug(f"Cleanup temp files error: {cln_e}")

    # 9. Ghi nhận cơ sở dữ liệu
    data_root = settings.DATA_ROOT_PATH or settings.data_dir
    try:
        rel_path = final_video_path.relative_to(data_root).as_posix()
    except ValueError:
        rel_path = str(final_video_path)
    vid_id = _record_generated_video(
        post_id=post_id,
        title=title_text,
        relative_path=rel_path,
        duration=dur,
        voice=chosen_voice,
        record_id=kwargs.get("record_id"),
    )

    from urllib.parse import quote
    v_url = f"/media/download?path={quote(str(rel_path if 'rel_path' in locals() else final_video_path))}"

    return {
        "ok": True,
        "success": True,
        "status": "success",
        "video_id": vid_id,
        "post_id": post_id,
        "output_dir": str(out_dir),
        "file_path": str(final_video_path),
        "video_path": str(rel_path) if "rel_path" in locals() else str(final_video_path),
        "video_rel": str(rel_path) if "rel_path" in locals() else str(final_video_path),
        "video_url": v_url,
        "download_url": v_url,
        "audio_path": str(audio_path),
        "title_card": str(card_path),
        "subtitles_srt": str(sub_srt_path),
        "capcut_guide": str(doc_file),
        "scene_count": len(target_scenes),
        "duration": dur,
        "duration_seconds": dur,
        "script": {
            "hook_title": title_text,
            "voiceover": clean_speech,
        }
    }


async def assemble_flow_video(
    image_paths: List[str],
    title: str = "",
    script_text: str = "",
    voice: str = "edge:vi-VN-HoaiMyNeural",
    aspect_ratio: str = "9:16",
    post_id: Optional[int] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    prompts: Optional[List[str]] = None,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Quy trình tích hợp ghép ảnh Flow / AI Multi-provider với Audio Kịch Bản Đọc & Tít thành Video hoàn chỉnh.
    Tự động liên kết các tệp ảnh tạo từ các AI provider (Google Flow, Kira, xKiro, Pollinations, Gemini, OpenAI)
    với kịch bản đọc và tít mẫu, chạy qua pipeline dựng video FFmpeg Ken Burns và trả kết quả chuẩn hóa cho Web UI & API.
    """
    import time
    from urllib.parse import quote
    from app.database import SessionLocal
    from app.models import RawPost

    if isinstance(image_paths, str):
        image_paths = [image_paths]

    # Chuẩn hóa đường dẫn tệp ảnh
    resolved_images: List[str] = []
    data_root = settings.data_dir
    for img in (image_paths or []):
        if not img:
            continue
        p = Path(img)
        if p.is_file():
            resolved_images.append(str(p.resolve()))
        elif (settings.data_dir / img).is_file():
            resolved_images.append(str((settings.data_dir / img).resolve()))
        elif (data_root / img).is_file():
            resolved_images.append(str((data_root / img).resolve()))
        elif (settings.data_dir / str(img).removeprefix("data/")).is_file():
            resolved_images.append(str((settings.data_dir / str(img).removeprefix("data/")).resolve()))
        else:
            resolved_images.append(str(img))

    # Nếu chưa có ảnh nhưng có danh sách prompts, sinh ảnh bằng provider đã chọn
    if prompts and not resolved_images:
        from app.services.ai_image import generate
        out_dir = settings.outputs_dir / "image_studio"
        out_dir.mkdir(parents=True, exist_ok=True)
        for idx, prompt_text in enumerate(prompts):
            if not prompt_text:
                continue
            try:
                img_bytes = await generate(prompt_text, aspect=aspect_ratio, engine=engine, model=model)
                img_name = f"video_gen_{int(time.time())}_{idx}.png"
                img_path = out_dir / img_name
                img_path.write_bytes(img_bytes)
                resolved_images.append(str(img_path.resolve()))
            except Exception as e:
                logger.warning(f"Error generating image for prompt '{prompt_text}' with engine={engine}: {e}")

    if not resolved_images:
        raise ValueError("Chọn ít nhất một ảnh để ghép video.")
    for image_path in resolved_images:
        try:
            with Image.open(image_path) as image:
                image.verify()
        except (OSError, ValueError) as exc:
            raise ValueError("Ảnh đã chọn không tồn tại hoặc bị hỏng; hãy chọn lại ảnh.") from exc

    # Custom videos own a real draft; they must never inherit an unrelated article.
    eff_title = (title or "").strip()
    eff_script = (script_text or "").strip()
    db = SessionLocal()
    try:
        if post_id is not None:
            p_rec = db.query(RawPost).filter(
                RawPost.id == post_id, RawPost.deleted_at.is_(None),
            ).first()
            if p_rec is None:
                raise ValueError("Bài viết đã chọn không tồn tại hoặc đã bị xóa.")
            eff_title = eff_title or p_rec.title or ""
            eff_script = eff_script or p_rec.resolved_text or p_rec.title or ""
        else:
            if not eff_title or not eff_script:
                raise ValueError("Nhập tiêu đề và lời bình cho video tùy chỉnh, hoặc chọn một bài viết.")
            p_rec = RawPost(
                title=eff_title,
                original_text=eff_script,
                edited_text=eff_script,
                status="ready",
                workflow_status="editing",
                assigned_to=user_id,
                ingest_method="image_studio",
            )
            db.add(p_rec)
            db.commit()
            db.refresh(p_rec)
        effective_id = p_rec.id
        if not eff_title or not eff_script:
            raise ValueError("Bài viết chưa có đủ tiêu đề và lời bình để ghép video.")
    finally:
        db.close()

    logger.info(f"Assembling Flow video: post_id={effective_id}, images={len(resolved_images)}, title='{eff_title[:40]}'")

    res = await produce_full_video_pipeline(
        post_id=effective_id,
        script_text=eff_script,
        hook_title=eff_title,
        media_paths=resolved_images,
        scene_images=resolved_images,
        voice=voice,
        aspect_ratio=aspect_ratio,
        burn_subtitles=True
    )

    final_fp = res.get("file_path", "")
    video_url = f"/media/download?path={quote(str(final_fp))}" if final_fp else ""

    return {
        "ok": res.get("success", False),
        "success": res.get("success", False),
        "video_id": res.get("video_id"),
        "post_id": effective_id,
        "file_path": str(final_fp),
        "video_url": video_url,
        "download_url": video_url,
        "duration": res.get("duration_seconds", 0.0),
        "scenes_count": res.get("scene_count", len(resolved_images)),
        "audio_path": res.get("audio_path", ""),
        "title_card": res.get("title_card", ""),
        "subtitles_srt": res.get("subtitles_srt", "")
    }
