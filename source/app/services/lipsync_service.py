import os
import sys
import uuid
import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import quote

from app.config import settings
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run, run_process_async
from app.services.talking_photo import (
    ensure_preset_avatars, analyze_audio_energy, is_illustrated_preset,
    render_illustrated_photo,
)

logger = logging.getLogger("ak_news.lipsync")

MODE_TALKING_PHOTO = "talking_photo"
MODE_VIDEO_LIPSYNC = "video_lipsync"

LAYOUT_FULL = "full"
LAYOUT_SPLIT = "split"
LAYOUT_PIP_BR = "pip_br"
LAYOUT_PIP_BL = "pip_bl"

# In-memory jobs tracker
_JOBS: Dict[str, Dict[str, Any]] = {}


def probe_duration(media_path: str) -> float:
    p = Path(media_path)
    if not p.exists():
        return 0.0
    try:
        cmd = [
            FFPROBE_BIN,
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(p)
        ]
        proc = run(cmd)
        if proc.returncode == 0 and proc.stdout.strip():
            return float(proc.stdout.strip())
    except Exception as e:
        logger.warning(f"Could not probe duration for {media_path}: {e}")
    return 10.0


def list_preset_avatars() -> List[Dict[str, Any]]:
    avatars = []

    avatars_dir = settings.avatars_dir
    avatars_dir.mkdir(parents=True, exist_ok=True)
    preset_paths = set()
    for preset in ensure_preset_avatars():
        path = Path(preset["path"])
        preset_paths.add(path.resolve())
        avatars.append({**preset, "rel_path": str(path),
                        "media_url": f"/media/download?path={quote(str(path))}"})

    # Scan for custom avatars uploaded by user
    for img_file in avatars_dir.glob("*.*"):
        if img_file.resolve() in preset_paths:
            continue
        if img_file.suffix.lower() in (".png", ".jpg", ".jpeg", ".mp4"):
            avatars.append({
                "id": img_file.stem,
                "name": f"Tự chọn: {img_file.name}",
                "gender": "custom",
                "path": str(img_file),
                "rel_path": str(img_file),
                "animation": "still_photo" if img_file.suffix.lower() != ".mp4" else "original_video",
                "media_url": f"/media/download?path={quote(str(img_file))}",
            })
    return avatars


async def _render_atomic_clip(cmd: List[str], output_path: str, label: str) -> bool:
    """Keep final media intact until this render succeeds; drain before cleanup."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = out.with_name(f".{out.stem}.{uuid.uuid4().hex}.partial.mp4")
    worker = asyncio.create_task(run_process_async([*cmd[:-1], str(staging)]))
    try:
        try:
            code, _, stderr = await asyncio.shield(worker)
        except asyncio.CancelledError:
            worker.cancel()
            # A second cancellation must not unlink a file still held by FFmpeg
            # (or the synchronous subprocess fallback while it is draining).
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
            raise
        if code != 0:
            logger.error("Error in %s: %s", label, stderr)
            return False
        if not staging.is_file() or staging.stat().st_size == 0:
            logger.error("Render produced empty/missing output: %s", staging)
            return False
        staging.replace(out)
        return True
    finally:
        staging.unlink(missing_ok=True)


async def render_talking_photo_clip(
    photo_path: str,
    audio_path: str,
    output_path: str,
    width: int = 1080,
    height: int = 1920
) -> bool:
    if is_illustrated_preset(photo_path):
        return await render_illustrated_photo(photo_path, audio_path, output_path, width, height)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-loop", "1",
        "-i", str(photo_path),
        "-i", str(audio_path),
        "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
        "-c:v", "libx264",
        "-tune", "stillimage",
        "-c:a", "aac",
        "-b:a", "192k",
        "-pix_fmt", "yuv420p",
        "-shortest",
        str(output_path)
    ]
    return await _render_atomic_clip(cmd, output_path, "render_talking_photo_clip")


async def render_video_lipsync_clip(
    video_path: str,
    audio_path: str,
    output_path: str,
    layout: str = LAYOUT_FULL,
    bg_video_path: Optional[str] = None
) -> bool:
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)

    if layout == LAYOUT_FULL:
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-stream_loop", "-1",
            "-i", str(video_path),
            "-i", str(audio_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            str(output_path)
        ]
    elif layout == LAYOUT_PIP_BR and bg_video_path:
        filter_complex = "[1:v]scale=360:640[mc];[0:v][mc]overlay=W-w-40:H-h-120:shortest=1[v]"
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-stream_loop", "-1",
            "-i", str(bg_video_path),
            "-stream_loop", "-1",
            "-i", str(video_path),
            "-i", str(audio_path),
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-map", "2:a:0",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            str(output_path)
        ]
    else:  # Standard audio replacement fallback
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-stream_loop", "-1",
            "-i", str(video_path),
            "-i", str(audio_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            str(output_path)
        ]

    return await _render_atomic_clip(cmd, output_path, "render_video_lipsync_clip")


async def start_lipsync_job(
    mode: str,
    source_media: str,
    voice_audio: str,
    layout: str = LAYOUT_FULL,
    bg_media: Optional[str] = None
) -> str:
    job_id = uuid.uuid4().hex[:12]
    out_dir = settings.lipsync_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"lipsync_{job_id}.mp4"

    _JOBS[job_id] = {
        "job_id": job_id,
        "mode": mode,
        "status": "processing",
        "output_path": str(out_file),
        "created_at": probe_duration(voice_audio),
        "error": None,
    }
    from app.services import job_registry
    registry_key = job_registry.register("lipsync", job_id, title="Ghép giọng vào video", status="processing")

    async def _worker():
        try:
            if mode == MODE_TALKING_PHOTO:
                ok = await render_talking_photo_clip(source_media, voice_audio, str(out_file))
            else:
                ok = await render_video_lipsync_clip(source_media, voice_audio, str(out_file), layout=layout, bg_video_path=bg_media)

            if ok and out_file.exists():
                _JOBS[job_id]["status"] = "completed"
            else:
                _JOBS[job_id]["status"] = "failed"
                _JOBS[job_id]["error"] = "FFmpeg render process failed."
        except Exception as e:
            _JOBS[job_id]["status"] = "failed"
            _JOBS[job_id]["error"] = str(e)
        finally:
            state = _JOBS[job_id]
            job_registry.observe(registry_key, status=state["status"], error=state.get("error"),
                                 output_path=state.get("output_path"))

    from app.services.tasks import spawn
    spawn(_worker(), job_key=registry_key)
    return job_id


def get_lipsync_job(job_id: str) -> Optional[Dict[str, Any]]:
    return _JOBS.get(job_id)


def get_job_status(job_id: int) -> Optional[Dict[str, Any]]:
    from app.database import SessionLocal
    from app.models import LipsyncJob
    db = SessionLocal()
    try:
        j = db.query(LipsyncJob).filter_by(id=job_id).first()
        if j:
            return {
                "id": j.id,
                "status": j.status,
                "output_path": j.output_path,
                "engine": j.engine,
                "error": j.error_message
            }
        return _JOBS.get(str(job_id))
    finally:
        db.close()


def recover_pending_lipsync_jobs() -> int:
    from app.database import SessionLocal
    from app.models import LipsyncJob
    from app.services import job_registry
    with SessionLocal() as db:
        jobs = db.query(LipsyncJob).filter(LipsyncJob.status.in_(["queued", "running", "processing", "pending"])).all()
        count = 0
        for job in jobs:
            if not job_registry.interrupted(job_registry.job_key("lipsync", job.id)):
                continue
            job.status = "interrupted"
            job.error_message = "Ứng dụng đã dừng trước khi ghép giọng hoàn tất. Hãy tạo lại video."
            job.finished_at = datetime.now(timezone.utc)
            count += 1
        db.commit()
        return count


def dispatch_lipsync_job(
    mode: str,
    avatar_path: str,
    text: str,
    voice: str = "edge:vi-VN-HoaiMyNeural",
    speed: float = 1.0,
    source_media_path: Optional[str] = None,
    layout: str = LAYOUT_PIP_BR,
    post_id: Optional[int] = None,
    audio_path: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Any:
    from app.database import SessionLocal
    from app.models import LipsyncJob
    from app.services.voice_studio import synthesize_to_file, _verify_audio_file

    if mode not in (MODE_TALKING_PHOTO, MODE_VIDEO_LIPSYNC):
        raise ValueError("Chế độ ghép giọng không hợp lệ")
    chosen_source = source_media_path or avatar_path or "local"
    if chosen_source in {preset["id"] for preset in ensure_preset_avatars()}:
        chosen_source = next(preset["path"] for preset in ensure_preset_avatars() if preset["id"] == chosen_source)
    if chosen_source.startswith("upload:"):
        chosen_source = str(settings.avatars_dir / chosen_source[len("upload:"):])
    if mode == MODE_VIDEO_LIPSYNC and not Path(chosen_source).is_file():
        raise ValueError("Không tìm thấy video nguồn đã chọn")

    db = SessionLocal()
    out_dir = settings.lipsync_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    planned_audio = audio_path or str(out_dir / f"lipsync_voice_{post_id or uuid.uuid4().hex[:8]}.mp3")
    job = LipsyncJob(
        user_id=user_id,
        source_media_path=chosen_source,
        mode=mode,
        talking_photo=mode == MODE_TALKING_PHOTO,
        raw_post_id=post_id,
        audio_path=planned_audio,
        layout=layout,
        engine=("audio_energy_illustration" if mode == MODE_TALKING_PHOTO and is_illustrated_preset(chosen_source)
                else "ffmpeg_audio_composition"),
        status="processing"
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    job_id = job.id
    db.close()
    from app.services import job_registry
    registry_key = job_registry.register("lipsync", job_id, user_id, post_id, "Ghép giọng vào video", "processing")

    async def _async_worker():
        from app.database import SessionLocal
        from app.models import LipsyncJob
        from app.services.tasks import run_blocking
        out_dir = settings.lipsync_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        audio_file = out_dir / f"lipsync_voice_{job_id}.mp3"
        out_file = out_dir / f"lipsync_{job_id}.mp4"
        started = time.monotonic()

        try:
            # 1. Synthesize voice or copy existing audio
            if audio_path and os.path.exists(audio_path):
                if os.path.abspath(audio_path) != os.path.abspath(str(audio_file)):
                    import shutil
                    shutil.copy2(audio_path, str(audio_file))
                if not audio_file.exists() or audio_file.stat().st_size == 0:
                    raise RuntimeError("Lipsync audio file is missing or empty after copy")
            else:
                ok_tts = await synthesize_to_file(text, voice, audio_file, speed=speed)
                if not ok_tts:
                    raise RuntimeError("Lipsync voice synthesis failed")
            if not audio_file.exists() or audio_file.stat().st_size == 0:
                raise RuntimeError("Lipsync audio file is missing or empty")
            valid_audio, _, audio_error = await run_blocking(_verify_audio_file, audio_file)
            if not valid_audio:
                raise RuntimeError(f"Lipsync audio validation failed: {audio_error}")

            # 2. Resolve avatar
            resolved_avatar = chosen_source
            if resolved_avatar.startswith("upload:"):
                resolved_avatar = str(settings.data_dir / "avatars" / resolved_avatar.replace("upload:", ""))
            elif not Path(resolved_avatar).is_file():
                raise RuntimeError("Không tìm thấy tệp ảnh/video đã chọn")

            # 3. Render talking photo or clip
            if mode == MODE_VIDEO_LIPSYNC:
                ok = await render_video_lipsync_clip(resolved_avatar, str(audio_file), str(out_file), layout=LAYOUT_FULL)
            else:
                ok = await render_talking_photo_clip(resolved_avatar, str(audio_file), str(out_file))

            db = SessionLocal()
            try:
                j = db.query(LipsyncJob).filter_by(id=job_id).first()
                if j:
                    j.audio_path = str(audio_file)
                    j.render_seconds = time.monotonic() - started
                    j.finished_at = datetime.now(timezone.utc)
                    if ok and out_file.exists():
                        j.status = "completed"
                        j.output_path = str(out_file)
                        j.duration_seconds = probe_duration(str(out_file))
                    else:
                        j.status = "failed"
                        j.error_message = "Không thể ghép video nhân vật ảo"
                    db.commit()
            finally:
                db.close()
        except (Exception, asyncio.CancelledError) as e:
            logger.error(f"Lipsync worker error: {e}")
            db = SessionLocal()
            try:
                j = db.query(LipsyncJob).filter_by(id=job_id).first()
                if j:
                    j.status = "cancelled" if isinstance(e, asyncio.CancelledError) else "failed"
                    j.error_message = "Tác vụ bị gián đoạn; hãy tạo lại video." if isinstance(e, asyncio.CancelledError) else str(e)
                    j.render_seconds = time.monotonic() - started
                    j.finished_at = datetime.now(timezone.utc)
                    db.commit()
            finally:
                db.close()
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            with SessionLocal() as state_db:
                current = state_db.query(LipsyncJob).filter_by(id=job_id).first()
                if current:
                    job_registry.observe(registry_key, status=current.status, error=current.error_message,
                                         output_path=current.output_path)

    from app.services.tasks import spawn
    spawn(_async_worker(), job_key=registry_key)
    return job


def composite_video(
    talking_video_path: Path,
    background_media_path: Optional[Path],
    output_path: Path,
    layout: str = LAYOUT_PIP_BR,
    aspect_ratio: str = "9:16"
) -> bool:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    aspect_map = {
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
    w, h = aspect_map.get(aspect_ratio, (1080, 1920) if aspect_ratio == "9:16" else (1920, 1080))
    layout = {"pip_bottom_right": LAYOUT_PIP_BR, "pip_bottom_left": LAYOUT_PIP_BL,
              "split_top_bottom": LAYOUT_SPLIT}.get(layout, layout)
    if layout not in (LAYOUT_FULL, LAYOUT_PIP_BR, LAYOUT_PIP_BL, LAYOUT_SPLIT):
        raise ValueError("Bố cục MC không hợp lệ")

    if layout == LAYOUT_FULL or not background_media_path or not background_media_path.exists():
        # Just scale talking video
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i", str(talking_video_path),
            "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(output_path)
        ]
    else:
        # PiP Overlay
        overlay_pos = "30:H-h-100" if layout == LAYOUT_PIP_BL else "W-w-30:H-h-100"
        if layout == LAYOUT_SPLIT:
            filter_complex = f"[0:v]scale={w}:{h//2}:force_original_aspect_ratio=increase,crop={w}:{h//2},setsar=1[bg];[1:v]scale={w}:{h//2}:force_original_aspect_ratio=increase,crop={w}:{h//2},setsar=1[mc];[bg][mc]vstack=inputs=2:shortest=1[v]"
        else:
            filter_complex = f"[1:v]scale={w//3}:{h//3}:force_original_aspect_ratio=decrease,pad={w//3}:{h//3}:(ow-iw)/2:(oh-ih)/2,setsar=1[mc];[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[bg];[bg][mc]overlay={overlay_pos}:shortest=1[v]"
        is_bg_img = background_media_path.suffix.lower() in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]
        loop_flag = ["-loop", "1"] if is_bg_img else ["-stream_loop", "-1"]
        cmd = [
            FFMPEG_BIN,
            "-y",
            *loop_flag,
            "-i", str(background_media_path),
            "-i", str(talking_video_path),
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-map", "1:a?",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-shortest",
            str(output_path)
        ]

    try:
        res = run(cmd)
        return res.returncode == 0 and output_path.exists()
    except Exception as e:
        logger.error(f"composite_video failed: {e}")
        return False
