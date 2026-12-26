import os
import re
import math
import shutil
import logging
import asyncio
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
from PIL import Image, ImageDraw, ImageFont

from app.config import settings
from app.database import SessionLocal
from app.models import RawPost, MediaItem, MediaType
from app.services import proc, video_languages
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN

logger = logging.getLogger("inew.video_remixer")


def get_media_duration_seconds(media_path: str) -> float:
    cmd = [
        FFPROBE_BIN, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(media_path)
    ]
    try:
        res = proc.run(cmd)
        val = res.stdout.strip()
        return float(val) if val else 0.0
    except Exception:
        return 0.0


def generate_srt_subtitles(text_script: str, total_duration: float, srt_path: Path, max_chars: int = 18) -> None:
    words = text_script.split()
    if not words or total_duration <= 0:
        return

    chunks = []
    curr = []
    curr_len = 0
    for w in words:
        if curr_len + len(w) > max_chars and curr:
            chunks.append(" ".join(curr))
            curr = [w]
            curr_len = len(w)
        else:
            curr.append(w)
            curr_len += len(w) + 1
    if curr:
        chunks.append(" ".join(curr))

    sec_per_chunk = total_duration / max(1, len(chunks))

    def format_time(seconds: float) -> str:
        total_ms = max(0, round(seconds * 1000))
        total_s, ms = divmod(total_ms, 1000)
        h, remainder = divmod(total_s, 3600)
        m, s = divmod(remainder, 60)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines = []
    for idx, c in enumerate(chunks):
        start_t = idx * sec_per_chunk
        end_t = min(total_duration, (idx + 1) * sec_per_chunk)
        lines.append(f"{idx + 1}\n{format_time(start_t)} --> {format_time(end_t)}\n{c}\n")

    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def parse_srt_subtitles(srt_text: str) -> List[Dict[str, Any]]:
    """Parse standard SRT cues into the time ranges used by the Studio timeline."""
    cue_re = re.compile(
        r"(?:^|\n)\s*\d+\s*\n"
        r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*"
        r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*\n"
        r"([\s\S]*?)(?=\n\s*\n|\Z)"
    )

    def to_seconds(h: str, m: str, s: str, ms: str) -> float:
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    cues = []
    for match in cue_re.finditer(srt_text or ""):
        start = to_seconds(*match.group(1, 2, 3, 4))
        end = to_seconds(*match.group(5, 6, 7, 8))
        text = " ".join(line.strip() for line in match.group(9).splitlines() if line.strip())
        if text and end > start:
            cues.append({"start": start, "end": end, "text": text})
    return cues


def _local_media_paths(post: RawPost) -> Tuple[Optional[str], List[str]]:
    local_video = None
    local_photos = []
    for item in post.media_items:
        fp = item.file_path or ""
        if fp.startswith("http"):
            continue
        p = Path(fp)
        if not p.is_file():
            # Try resolving relative to data_dir
            p2 = settings.data_dir / fp
            if p2.is_file():
                p = p2
        if p.is_file():
            if item.media_type == MediaType.VIDEO and not local_video:
                local_video = str(p.resolve())
            elif item.media_type == MediaType.PHOTO:
                local_photos.append(str(p.resolve()))
    return local_video, local_photos


async def execute_smart_video_remix(
    post_id: int,
    script_data: Optional[Dict[str, Any]] = None,
    language: str = "vi",
    burn_subtitles: bool = True,
    aspect_ratio: str = "9:16",
    voice_key: Optional[str] = None,
    record_id: Optional[int] = None,
) -> Dict[str, Any]:
    db = SessionLocal()
    try:
        post = db.query(RawPost).filter_by(id=post_id).first()
        if not post:
            return {"ok": False, "success": False, "error": "Không tìm thấy bài viết."}

        local_video, local_photos = _local_media_paths(post)
        script_data = script_data or {}
        hook_title = script_data.get("hook_title") or post.title or "Tin tức mới"
        voiceover_text = script_data.get("voiceover") or post.resolved_text or hook_title
        # Release the read transaction before network synthesis and rendering.
        db.close()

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
        font_size = 46 if h >= 3840 else (34 if h >= 2160 else 22)
        outline_sz = 4 if h >= 2160 else 2

        out_dir = settings.final_outputs_dir / f"post_{post_id}"
        out_dir.mkdir(parents=True, exist_ok=True)
        final_mp4 = out_dir / "remix.mp4"

        # Voiceover audio & subtitles
        from app.services.voice_studio import clean_voiceover_script
        clean_speech = clean_voiceover_script(voiceover_text)
        if not clean_speech.strip():
            clean_speech = voiceover_text
        max_chars = getattr(settings, "VOICE_MAX_TEXT_CHARS", 10000)
        clean_speech = clean_speech[:max_chars]

        voice = voice_key or video_languages.default_voice_for(language)
        audio_fingerprint = __import__("hashlib").sha256(
            f"{voice}:{clean_speech}".encode("utf-8")
        ).hexdigest()[:16]
        audio_path = out_dir / f"voiceover_{audio_fingerprint}.mp3"
        from app.services.voice_studio import _verify_audio_file, synthesize_to_file
        audio_valid = False
        if audio_path.is_file():
            audio_valid, _, _ = _verify_audio_file(audio_path)
        if not audio_valid:
            audio_path.unlink(missing_ok=True)
            try:
                ok_tts = await synthesize_to_file(clean_speech, voice, audio_path, raise_on_error=True)
            except Exception as e:
                logger.warning(f"Voiceover synthesis failed: {e}")
                return {"ok": False, "success": False, "error": f"Lỗi tổng hợp giọng đọc: {e}"}
            if not ok_tts:
                return {"ok": False, "success": False, "error": "Không thể tổng hợp giọng đọc. Hãy kiểm tra giọng và thử lại."}
            audio_valid, _, _ = _verify_audio_file(audio_path)
            if not audio_valid:
                return {"ok": False, "success": False, "error": "File giọng đọc không vượt qua kiểm tra hợp lệ."}
        total_duration = get_media_duration_seconds(str(audio_path))
        if total_duration <= 0:
            return {"ok": False, "success": False, "error": "File giọng đọc không có thời lượng hợp lệ."}

        srt_path = out_dir / "subtitles.srt"
        generate_srt_subtitles(clean_speech, total_duration, srt_path)

        # Build video using ffmpeg
        bg_input = None
        if local_video and os.path.exists(local_video):
            f_complex = f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=20:20[bg];[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2"
            if burn_subtitles and srt_path.exists():
                f_complex += f",subtitles={srt_path.name}:force_style='FontSize={font_size},PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline={outline_sz}'"
            f_complex += "[v]"
            cmd = [
                proc.FFMPEG_BIN,
                "-y",
                "-stream_loop", "-1",
                "-i", str(local_video),
                "-i", str(audio_path),
                "-filter_complex", f_complex,
                "-map", "[v]",
                "-map", "1:a:0",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(final_mp4)
            ]
        else:
            if local_photos and os.path.exists(local_photos[0]):
                bg_input = str(local_photos[0])
            else:
                from app.services.video_producer import create_title_card
                title_png = out_dir / "title_card.png"
                create_title_card(hook_title, source_name="iNew", width=w, height=h, output_path=title_png)
                bg_input = str(title_png)

            vf_filter = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
            if burn_subtitles and srt_path.exists():
                vf_filter += f",subtitles={srt_path.name}:force_style='FontSize={font_size},PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline={outline_sz}'"

            cmd = [
                proc.FFMPEG_BIN,
                "-y",
                "-loop", "1",
                "-i", bg_input,
                "-i", str(audio_path),
                "-vf", vf_filter,
                "-c:v", "libx264",
                "-tune", "stillimage",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(final_mp4)
            ]

        ret = -1
        stderr = ""
        try:
            ret, stdout, stderr = await proc.run_process_async(cmd, cwd=str(out_dir), timeout=300.0)
            if ret != 0 or not final_mp4.exists() or final_mp4.stat().st_size == 0:
                logger.warning(f"FFmpeg remix warning: {stderr}")
                if bg_input and os.path.exists(bg_input):
                    fb_cmd = [
                        proc.FFMPEG_BIN, "-y",
                        "-loop", "1", "-i", bg_input,
                        "-i", str(audio_path),
                        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest",
                        str(final_mp4)
                    ]
                    ret, stdout, stderr = await proc.run_process_async(fb_cmd, cwd=str(out_dir), timeout=300.0)
        except Exception as fe:
            logger.warning(f"FFmpeg execution fallback error: {fe}")
            if bg_input and os.path.exists(bg_input):
                try:
                    fb_cmd = [
                        proc.FFMPEG_BIN, "-y",
                        "-loop", "1", "-i", bg_input,
                        "-i", str(audio_path),
                        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest",
                        str(final_mp4)
                    ]
                    ret, stdout, stderr = await proc.run_process_async(fb_cmd, cwd=str(out_dir), timeout=300.0)
                except Exception:
                    pass

        if ret != 0 or not final_mp4.exists() or final_mp4.stat().st_size == 0:
            if final_mp4.exists():
                try:
                    final_mp4.unlink()
                except Exception:
                    pass
            return {"ok": False, "success": False, "error": f"FFmpeg video remix failed: {stderr or 'Tạo video không thành công'}"}

        data_root = settings.DATA_ROOT_PATH or settings.data_dir
        try:
            rel_path = final_mp4.relative_to(data_root).as_posix()
        except Exception:
            rel_path = final_mp4.as_posix()

        # Update or record into GeneratedVideo table
        from app.models import GeneratedVideo
        db = SessionLocal()
        try:
            if record_id is not None:
                rec = db.query(GeneratedVideo).filter_by(id=record_id, raw_post_id=post_id).first()
                if not rec:
                    raise RuntimeError("Không tìm thấy tác vụ video đang xử lý")
            else:
                rec = db.query(GeneratedVideo).filter_by(raw_post_id=post_id).order_by(GeneratedVideo.id.desc()).first()
            if not rec:
                rec = GeneratedVideo(
                    raw_post_id=post_id,
                    title=hook_title,
                    output_path=rel_path,
                    duration_seconds=total_duration,
                    status="ready",
                    video_type="auto"
                )
                db.add(rec)
            else:
                rec.title = hook_title
                rec.output_path = rel_path
                rec.duration_seconds = total_duration
                rec.status = "ready"
            rec.error_message = None
            rec.voice_used = voice
            db.commit()
            db.refresh(rec)
            video_id = rec.id
        except Exception as e_db:
            db.rollback()
            logger.error(f"Error saving GeneratedVideo record in remixer: {e_db}")
            return {"ok": False, "success": False, "error": f"Không lưu được video: {e_db}"}

        from urllib.parse import quote
        v_url = f"/media/download?path={quote(str(rel_path))}"

        return {
            "ok": True,
            "success": True,
            "video_id": video_id,
            "file_path": str(final_mp4),
            "video_path": str(final_mp4),
            "video_rel": rel_path,
            "video_url": v_url,
            "download_url": v_url,
            "srt_path": str(srt_path),
            "duration": total_duration,
            "duration_seconds": total_duration,
            "hook_title": hook_title,
            "script": {
                "hook_title": hook_title,
                "voiceover": clean_speech
            }
        }
    finally:
        db.close()
