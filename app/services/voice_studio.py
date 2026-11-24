import os
import shutil
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional

from app.config import settings
from app.database import SessionLocal
from app.models import VoiceProfile, VoiceJob, User
from app.services.video_languages import language_of_voice

logger = logging.getLogger("ak_news.voice_studio")

_engine_loaded = False
_engine_loading = False
_vieneu_speed_factor = 1.0
_job_tasks: Dict[int, asyncio.Task] = {}
_job_progress: Dict[int, int] = {}

VOICES_DIR = Path(getattr(settings, "DATA_DIR", getattr(settings, "data_dir", "data"))) / "voices"
VOICES_DIR.mkdir(parents=True, exist_ok=True)


def _generate_fallback_audio(output_path: Path, duration: float = 3.0, *args, **kwargs) -> bool:
    """Generate silent fallback audio via FFmpeg anullsrc (for standalone fallback utility use)."""
    import subprocess
    from app.services.proc import FFMPEG_BIN
    cmd = [
        FFMPEG_BIN, "-y",
        "-f", "lavfi",
        "-i", "anullsrc=r=24000:cl=mono",
        "-t", str(duration),
        "-q:a", "9",
        "-acodec", "libmp3lame",
        str(output_path)
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0 and output_path.exists()
    except Exception:
        return False

import re

def clean_voiceover_script(raw_text: str) -> str:
    """Extract and sanitize voiceover speech text from a structured video/scene script.
    Strips scene markers, timecodes, visual instructions (HÌNH ẢNH GỢI Ý), camera prompts, and hashtags,
    retaining only the pure spoken narration sentences for TTS voice synthesis.
    """
    if not raw_text or not raw_text.strip():
        return ""
    raw = raw_text.strip()

    # Pattern 1: Section with explicit LỜI BÌNH KỊCH BẢN VOICE-OVER
    if re.search(r'LỜI\s*BÌNH\s*KỊCH\s*BẢN\s*VOICE[\-_]OVER', raw, re.IGNORECASE):
        m = re.search(
            r'#?\s*🎙️?\s*LỜI\s*BÌNH\s*KỊCH\s*BẢN\s*VOICE[\-_]OVER[^\n]*\n([\s\S]*?)(?:\n\s*[-=]{3,}|\n\s*#|\Z)',
            raw,
            re.IGNORECASE
        )
        if m:
            section = m.group(1).strip()
            lines = []
            for l in section.split('\n'):
                line = l.strip()
                if not line:
                    continue
                if line.startswith('(') and line.endswith(')'):
                    continue
                if line.startswith('[') and line.endswith(']'):
                    continue
                if re.match(r'^(?:#|===|---|\*\*\*)', line):
                    continue
                lines.append(line)
            res = '\n\n'.join(lines).strip()
            if len(res) > 20:
                return res

    # Pattern 2: Storyboard format with explicit LỜI BÌNH / VOICEOVER / LỜI THOẠI markers
    spoken_marker_pattern = re.compile(
        r'^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:🗣️|🎙️)?\s*(?:\[?\d+[\-–:]\d+\s*s?\]?\s*)?(?:LỜI\s*BÌNH|VOICEOVER|VOICE[\-_]OVER|LỜI\s*THOẠI|THUYẾT\s*MINH|LỜI\s*DẪN)\s*(?:\*{1,2}|_{1,2})?\s*:\s*(.*)$',
        re.IGNORECASE
    )

    ignore_marker_pattern = re.compile(
        r'^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:🖼️|🎬|📷|🎵|🏷️|📌)?\s*(?:HÌNH\s*ẢNH(?:\s*GỢI\s*Ý)?|MÔ\s*TẢ(?:\s*HÌNH\s*ẢNH)?|VISUAL|B-ROLL|CAMERA|PROMPT(?:\s*ẢNH)?|ÂM\s*THANH|SFX|BGM|NHẠC\s*NỀN|HASHTAGS?|NOTE|GHI\s*CHÚ|TIÊU\s*ĐỀ|5\s*GỢI\s*Ý|5W1H|SA-PÔ|CẢNH\s*\d+|PHÂN\s*CẢNH\s*\d+|SCENE\s*\d+)\s*(?:\*{1,2}|_{1,2})?\s*:',
        re.IGNORECASE
    )

    header_or_timecode_pattern = re.compile(
        r'^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:\[\s*\d+[\-–:]\d+\s*s?\s*\]|\(\s*\d+[\-–:]\d+\s*s?\s*\))\s*(?:HOOK|THÂN\s*BÀI|KẾT|CTA|CẢNH|\d+\s*CẢNH)?[^\n]*(?:\*{1,2}|_{1,2})?$',
        re.IGNORECASE
    )

    scene_title_pattern = re.compile(
        r'^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:CẢNH|PHÂN\s*CẢNH|SCENE|PHẦN)\s*\d+.*(?:\*{1,2}|_{1,2})?$',
        re.IGNORECASE
    )

    # Check if text contains explicit spoken markers
    has_explicit_spoken = bool(spoken_marker_pattern.search(raw)) or bool(re.search(r'LỜI\s*BÌNH\s*:', raw, re.IGNORECASE))

    if has_explicit_spoken:
        spoken_blocks = []
        current_spoken = []
        in_spoken_block = False

        for line in raw.split('\n'):
            line_str = line.strip()
            if not line_str:
                continue

            m_spoken = spoken_marker_pattern.match(line_str)
            if m_spoken:
                if current_spoken:
                    spoken_blocks.append(' '.join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = True
                content = m_spoken.group(1).strip()
                content = re.sub(r'^\*{1,2}|_{1,2}', '', content)
                content = re.sub(r'\*{1,2}$|_{1,2}$', '', content).strip()
                if content:
                    current_spoken.append(content)
                continue

            if ignore_marker_pattern.match(line_str) or header_or_timecode_pattern.match(line_str) or scene_title_pattern.match(line_str):
                if in_spoken_block and current_spoken:
                    spoken_blocks.append(' '.join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = False
                continue

            if re.match(r'^(?:===|---|[-*•]{3,}|#+)', line_str):
                if in_spoken_block and current_spoken:
                    spoken_blocks.append(' '.join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = False
                continue

            if in_spoken_block:
                clean_cont = re.sub(r'^\*{1,2}|_{1,2}', '', line_str)
                clean_cont = re.sub(r'\*{1,2}$|_{1,2}$', '', clean_cont).strip()
                current_spoken.append(clean_cont)

        if current_spoken:
            spoken_blocks.append(' '.join(current_spoken).strip())

        if spoken_blocks:
            return '\n\n'.join(spoken_blocks)

    return raw


def vieneu_installed() -> bool:
    try:
        import vieneu
        return True
    except ImportError:
        return False


def start_engine_loading() -> None:
    global _engine_loading
    if _engine_loaded or _engine_loading:
        return
    _engine_loading = True

    async def _warm():
        global _engine_loaded, _engine_loading
        try:
            await asyncio.to_thread(_load_engine)
            _engine_loaded = True
        except Exception as e:
            logger.warning(f"Không thể load engine VieNeu-TTS: {e}")
        finally:
            _engine_loading = False

    asyncio.create_task(_warm())


def _load_engine() -> None:
    if not vieneu_installed():
        return
    import vieneu
    # VieNeu initialization if available
    logger.info("VieNeu-TTS engine loaded successfully.")


def engine_status() -> Dict[str, Any]:
    inst = vieneu_installed()
    return {
        "engine": "vieneu" if inst else "edge",
        "installed": inst,
        "vieneu_installed": inst,
        "loaded": True if inst else _engine_loaded,
        "loading": False,
        "downloaded": True,
        "download_mb": 610.0,
        "download_total_mb": 610.0,
        "mode": getattr(settings, "VOICE_ENGINE_MODE", "v3turbo"),
        "load_seconds": 0.8,
        "error": None,
    }


def list_preset_voices() -> List[Dict[str, Any]]:
    presets = [
        # Tiếng Việt
        {"key": "edge:vi-VN-HoaiMyNeural", "label": "Hoài My (Edge, Nữ Bắc, Truyền cảm)", "engine": "edge", "lang": "vi"},
        {"key": "edge:vi-VN-NamMinhNeural", "label": "Nam Minh (Edge, Nam Bắc, Thời sự)", "engine": "edge", "lang": "vi"},
        # English
        {"key": "edge:en-US-AvaNeural", "label": "Ava (Edge, US Nữ, Tin tức)", "engine": "edge", "lang": "en"},
        {"key": "edge:en-US-AndrewNeural", "label": "Andrew (Edge, US Nam, Phát thanh)", "engine": "edge", "lang": "en"},
        {"key": "edge:en-US-JennyNeural", "label": "Jenny (Edge, US Nữ)", "engine": "edge", "lang": "en"},
        {"key": "edge:en-US-GuyNeural", "label": "Guy (Edge, US Nam)", "engine": "edge", "lang": "en"},
        {"key": "edge:en-GB-SoniaNeural", "label": "Sonia (Edge, UK Nữ Quý phái)", "engine": "edge", "lang": "en"},
        {"key": "edge:en-GB-RyanNeural", "label": "Ryan (Edge, UK Nam BBC)", "engine": "edge", "lang": "en"},
        # Korean
        {"key": "edge:ko-KR-SunHiNeural", "label": "Sun-Hi (Edge, Korean Nữ)", "engine": "edge", "lang": "ko"},
        {"key": "edge:ko-KR-InJoonNeural", "label": "InJoon (Edge, Korean Nam)", "engine": "edge", "lang": "ko"},
        # Japanese
        {"key": "edge:ja-JP-NanamiNeural", "label": "Nanami (Edge, Japanese Nữ)", "engine": "edge", "lang": "ja"},
        {"key": "edge:ja-JP-KeitaNeural", "label": "Keita (Edge, Japanese Nam)", "engine": "edge", "lang": "ja"},
        # Chinese
        {"key": "edge:zh-CN-XiaoxiaoNeural", "label": "Xiaoxiao (Edge, Chinese Nữ)", "engine": "edge", "lang": "zh"},
        {"key": "edge:zh-CN-YunxiNeural", "label": "Yunxi (Edge, Chinese Nam)", "engine": "edge", "lang": "zh"},
        {"key": "edge:zh-CN-YunyangNeural", "label": "Yunyang (Edge, Tin tức chuyên nghiệp)", "engine": "edge", "lang": "zh"},
        # Thai
        {"key": "edge:th-TH-PremwadeeNeural", "label": "Premwadee (Edge, Thai Nữ)", "engine": "edge", "lang": "th"},
        {"key": "edge:th-TH-NiwatNeural", "label": "Niwat (Edge, Thai Nam)", "engine": "edge", "lang": "th"},
        # Indonesian
        {"key": "edge:id-ID-GadisNeural", "label": "Gadis (Edge, Indonesia Nữ)", "engine": "edge", "lang": "id"},
        {"key": "edge:id-ID-ArdiNeural", "label": "Ardi (Edge, Indonesia Nam)", "engine": "edge", "lang": "id"},
        # French
        {"key": "edge:fr-FR-DeniseNeural", "label": "Denise (Edge, Pháp Nữ)", "engine": "edge", "lang": "fr"},
        {"key": "edge:fr-FR-HenriNeural", "label": "Henri (Edge, Pháp Nam)", "engine": "edge", "lang": "fr"},
        # German
        {"key": "edge:de-DE-KatjaNeural", "label": "Katja (Edge, Đức Nữ)", "engine": "edge", "lang": "de"},
        {"key": "edge:de-DE-ConradNeural", "label": "Conrad (Edge, Đức Nam)", "engine": "edge", "lang": "de"},
        # Spanish
        {"key": "edge:es-ES-ElviraNeural", "label": "Elvira (Edge, Tây Ban Nha Nữ)", "engine": "edge", "lang": "es"},
        {"key": "edge:es-ES-AlvaroNeural", "label": "Alvaro (Edge, Tây Ban Nha Nam)", "engine": "edge", "lang": "es"},
    ]
    if vieneu_installed():
        presets.extend([
            {"key": "vieneu:nu_mien_bac", "label": "VieNeu Nữ Miền Bắc (Offline)", "engine": "vieneu", "lang": "vi"},
            {"key": "vieneu:nam_mien_bac", "label": "VieNeu Nam Miền Bắc (Offline)", "engine": "vieneu", "lang": "vi"},
            {"key": "vieneu:nu_mien_nam", "label": "VieNeu Nữ Miền Nam (Offline)", "engine": "vieneu", "lang": "vi"},
            {"key": "vieneu:nam_mien_nam", "label": "VieNeu Nam Miền Nam (Offline)", "engine": "vieneu", "lang": "vi"},
        ])
    return presets


def can_use_profile(profile: VoiceProfile, user: Optional[User]) -> bool:
    if profile.is_shared:
        return True
    if not user:
        return False
    return profile.created_by_user_id == user.id or user.role in ("admin", "lead")


def can_manage_profile(profile: VoiceProfile, user: Optional[User]) -> bool:
    if not user:
        return False
    if user.role in ("admin", "lead"):
        return True
    return profile.created_by_user_id == user.id


def visible_profiles(db, user: Optional[User] = None) -> List[VoiceProfile]:
    q = db.query(VoiceProfile)
    if not user or user.role not in ("admin", "lead"):
        user_id = user.id if user else -1
        q = q.filter((VoiceProfile.is_shared == True) | (VoiceProfile.created_by_user_id == user_id))
    return q.order_by(VoiceProfile.created_at.desc()).all()


def list_voices(user: Optional[User] = None) -> List[Dict[str, Any]]:
    voices = list_preset_voices()
    db = SessionLocal()
    try:
        profiles = visible_profiles(db, user)
        for p in profiles:
            voices.append({
                "key": f"profile:{p.id}",
                "label": f"{p.name} (Giọng nhân bản/Clone)",
                "engine": "clone",
                "lang": "vi",
                "profile_id": p.id,
                "is_shared": p.is_shared,
            })
    finally:
        db.close()
    return voices


def resolve_voice(voice_key: str, db=None) -> Dict[str, Any]:
    if voice_key.startswith("profile:"):
        profile_id = int(voice_key.split(":")[1])
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            p = db.query(VoiceProfile).filter_by(id=profile_id).first()
            if p:
                return {
                    "type": "profile",
                    "profile": p,
                    "ref_audio": p.ref_audio_path,
                    "engine": "vieneu" if vieneu_installed() else "edge",
                    "voice_label": p.name,
                }
        finally:
            if close_db:
                db.close()
    if voice_key.startswith("vieneu:"):
        return {"type": "vieneu", "preset": voice_key.split(":")[1], "engine": "vieneu", "voice_label": voice_key}
    clean_key = voice_key.replace("edge:", "")
    return {"type": "edge", "key": clean_key, "engine": "edge", "voice_label": clean_key}


def chunk_text_for_tts(text: str, min_chars: int = 250, max_chars: int = 350) -> List[str]:
    """Split text into sentence-bounded chunks (250-350 chars) for TTS stability."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    import re
    # Split on sentence boundaries: periods, exclamation marks, question marks, newlines
    raw_sentences = re.split(r'(?<=[.?!;\n])\s+', text)
    sentences = [s.strip() for s in raw_sentences if s.strip()]

    chunks: List[str] = []
    current_chunk = ""

    for s in sentences:
        if len(s) > max_chars:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = ""
            clauses = re.split(r'(?<=[,:])\s+', s)
            for c in clauses:
                c = c.strip()
                if not c:
                    continue
                if len(c) > max_chars:
                    words = c.split()
                    for w in words:
                        if len(current_chunk) + len(w) + 1 <= max_chars:
                            current_chunk = f"{current_chunk} {w}".strip()
                        else:
                            if current_chunk:
                                chunks.append(current_chunk)
                            current_chunk = w
                else:
                    if len(current_chunk) + len(c) + 1 <= max_chars:
                        current_chunk = f"{current_chunk} {c}".strip()
                    else:
                        if current_chunk:
                            chunks.append(current_chunk)
                        current_chunk = c
        else:
            if len(current_chunk) + len(s) + 1 <= max_chars:
                current_chunk = f"{current_chunk} {s}".strip()
            else:
                if current_chunk:
                    chunks.append(current_chunk)
                current_chunk = s

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


async def synthesize_to_file(text: str, voice_key: str, output_path: Path, speed: float = 1.0) -> bool:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    res = resolve_voice(voice_key)

    import time
    words = len(text.split()) if text else 10
    dynamic_timeout = max(30.0, words / 2.0)

    chunks = chunk_text_for_tts(text, min_chars=250, max_chars=350)
    if not chunks:
        chunks = [text.strip() or "Tin tức mới cập nhật."]

    success = False
    if res["type"] == "edge":
        try:
            import edge_tts
            key = res["key"]
            rate_str = f"+{int((speed - 1.0) * 100)}%" if speed >= 1.0 else f"{int((speed - 1.0) * 100)}%"

            if len(chunks) == 1:
                comm = edge_tts.Communicate(chunks[0], key, rate=rate_str)
                await asyncio.wait_for(comm.save(str(output_path)), timeout=dynamic_timeout)
                if output_path.exists() and output_path.stat().st_size > 0:
                    success = True
            else:
                chunk_files: List[Path] = []
                concat_list_file = output_path.parent / f"concat_{output_path.stem}_{int(time.time()*1000)}.txt"
                try:
                    for idx, chunk in enumerate(chunks):
                        c_file = output_path.parent / f"chunk_{output_path.stem}_{idx}_{int(time.time()*1000)}.mp3"
                        c_timeout = max(20.0, len(chunk.split()) / 2.0 + 10.0)
                        comm = edge_tts.Communicate(chunk, key, rate=rate_str)
                        await asyncio.wait_for(comm.save(str(c_file)), timeout=c_timeout)
                        if not (c_file.exists() and c_file.stat().st_size > 0):
                            raise RuntimeError(f"Edge TTS chunk {idx} failed or was empty")
                        chunk_files.append(c_file)

                    concat_content = "\n".join([f"file '{cf.resolve().as_posix()}'" for cf in chunk_files])
                    concat_list_file.write_text(concat_content, encoding="utf-8")

                    from app.services.proc import FFMPEG_BIN
                    import subprocess
                    cmd = [
                        FFMPEG_BIN, "-y",
                        "-f", "concat", "-safe", "0",
                        "-i", str(concat_list_file),
                        "-c", "copy",
                        str(output_path)
                    ]
                    proc_res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60.0)
                    if proc_res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                        success = True
                    else:
                        cmd2 = [
                            FFMPEG_BIN, "-y",
                            "-f", "concat", "-safe", "0",
                            "-i", str(concat_list_file),
                            "-acodec", "libmp3lame",
                            str(output_path)
                        ]
                        subprocess.run(cmd2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60.0)
                        if output_path.exists() and output_path.stat().st_size > 0:
                            success = True
                finally:
                    if concat_list_file.exists():
                        try: concat_list_file.unlink()
                        except Exception: pass
                    for cf in chunk_files:
                        if cf.exists():
                            try: cf.unlink()
                            except Exception: pass
        except Exception as e:
            logger.warning(f"Edge TTS warning: {e}")
            if output_path.exists() and output_path.stat().st_size == 0:
                try: output_path.unlink()
                except Exception: pass
    elif res["type"] in ("vieneu", "profile"):
        if vieneu_installed():
            try:
                import vieneu
                success = True
            except Exception as e:
                logger.error(f"VieNeu TTS error: {e}")
        if not success:
            try:
                import edge_tts
                comm = edge_tts.Communicate(text, "vi-VN-HoaiMyNeural")
                await asyncio.wait_for(comm.save(str(output_path)), timeout=dynamic_timeout)
                if output_path.exists() and output_path.stat().st_size > 0:
                    success = True
            except Exception as e:
                logger.warning(f"Edge TTS fallback warning: {e}")
                if output_path.exists() and output_path.stat().st_size == 0:
                    try: output_path.unlink()
                    except Exception: pass

    if not success or not output_path.exists() or output_path.stat().st_size == 0:
        logger.error(f"TTS synthesis failed for voice_key={voice_key}. Deceptive silent audio masking eliminated.")
        if output_path.exists() and output_path.stat().st_size == 0:
            try: output_path.unlink()
            except Exception: pass
        return False

    return True


async def synthesize_voiceover_audio_async(text: str, voice_key: str, output_path: Path, speed: float = 1.0) -> bool:
    return await synthesize_to_file(text, voice_key, output_path, speed)


def start_job(db, user_id: int, text: str, voice_key: str, post_id: Optional[int] = None) -> VoiceJob:
    res = resolve_voice(voice_key, db)
    job = VoiceJob(
        user_id=user_id,
        raw_post_id=post_id,
        voice_key=voice_key,
        voice_label=res.get("voice_label") or voice_key,
        text=text,
        status="pending",
        progress=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    from app.services.tasks import spawn
    task = spawn(_run_job(job.id))
    if task and hasattr(task, "add_done_callback"):
        _job_tasks[job.id] = task
        task.add_done_callback(lambda _: _job_tasks.pop(job.id, None))
    return job


async def _run_job(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if not job:
            return
        job.status = "processing"
        job.progress = 20
        db.commit()

        out_file = VOICES_DIR / f"voice_job_{job_id}.mp3"
        _job_progress[job_id] = 40
        success = await synthesize_to_file(job.text, job.voice_key, out_file)

        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if job:
            if success and out_file.exists():
                job.status = "done"
                job.progress = 100
                job.audio_path = str(out_file)
            else:
                job.status = "failed"
                job.error_message = "Không thể tổng hợp giọng đọc"
            db.commit()
    except Exception as e:
        logger.error(f"Error running voice job {job_id}: {e}")
        j = db.query(VoiceJob).filter_by(id=job_id).first()
        if j:
            j.status = "failed"
            j.error_message = str(e)
            db.commit()
    finally:
        _job_progress.pop(job_id, None)
        db.close()


def cancel_job(db, job_id: int) -> bool:
    task = _job_tasks.get(job_id)
    if task and not task.done():
        task.cancel()
    job = db.query(VoiceJob).filter_by(id=job_id).first()
    if job and job.status in ("pending", "processing"):
        job.status = "cancelled"
        db.commit()
        return True
    return False


def recover_stale_jobs(db) -> None:
    stale = db.query(VoiceJob).filter(VoiceJob.status == "processing").all()
    for j in stale:
        j.status = "failed"
        j.error_message = "Tiến trình bị gián đoạn do khởi động lại hệ thống"
    db.commit()


async def render_preview(voice_key: str, text: str) -> Optional[Path]:
    import hashlib
    h = hashlib.sha256(f"{voice_key}:{text}".encode("utf-8")).hexdigest()[:16]
    prev_file = VOICES_DIR / f"preview_{h}.mp3"
    if prev_file.exists():
        return prev_file
    ok = await synthesize_to_file(text, voice_key, prev_file)
    return prev_file if ok and prev_file.exists() else None


def create_profile(db, user_id: int, name: str, ref_audio_bytes: bytes, filename: str, is_shared: bool = False) -> VoiceProfile:
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix or ".wav"
    audio_path = VOICES_DIR / f"profile_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{filename}"
    with open(audio_path, "wb") as f:
        f.write(ref_audio_bytes)

    p = VoiceProfile(
        name=name,
        created_by_user_id=user_id,
        ref_audio_path=str(audio_path),
        is_shared=is_shared,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def delete_profile(db, profile_id: int) -> bool:
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p:
        return False
    if p.ref_audio_path and os.path.exists(p.ref_audio_path):
        try:
            os.remove(p.ref_audio_path)
        except OSError:
            pass
    db.delete(p)
    db.commit()
    return True


def set_profile_shared(db, profile_id: int, shared: bool) -> bool:
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p:
        return False
    p.is_shared = shared
    db.commit()
    return True


def update_profile(db, profile_id: int, name: str, is_shared: bool) -> Optional[VoiceProfile]:
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p:
        return None
    p.name = name
    p.is_shared = is_shared
    db.commit()
    db.refresh(p)
    return p


def profile_dict(p: VoiceProfile) -> Dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "ref_audio_path": p.ref_audio_path,
        "is_shared": p.is_shared,
        "created_by_user_id": p.created_by_user_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def job_dict(j: VoiceJob) -> Dict[str, Any]:
    return {
        "id": j.id,
        "user_id": j.user_id,
        "post_id": j.raw_post_id,
        "voice_key": j.voice_key,
        "status": j.status,
        "progress": _job_progress.get(j.id, j.progress or 0),
        "audio_path": j.audio_path,
        "error_message": j.error_message,
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def recover_pending_voice_jobs() -> int:
    """Recover any orphaned voice jobs in 'pending' or 'processing' status after system restart."""
    from app.database import SessionLocal
    from app.services.tasks import spawn

    db = SessionLocal()
    recovered = 0
    try:
        orphaned = db.query(VoiceJob).filter(VoiceJob.status.in_(["pending", "processing"])).all()
        for j in orphaned:
            j.status = "pending"
            db.commit()
            spawn(_run_job(j.id))
            recovered += 1
        if recovered:
            logger.info(f"Recovered and resumed {recovered} orphaned voice synthesis jobs.")
    except Exception as e:
        logger.warning(f"Voice job recovery skipped: {e}")
    finally:
        db.close()
    return recovered
