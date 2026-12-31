import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.services.news_budget import charge_media
from app.database import SessionLocal
from app.models import AppSetting, User, VoiceJob, VoiceProfile
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run as proc_run
from app.services.video_languages import normalize_edge_voice_key

logger = logging.getLogger("ak_news.voice_studio")

_engine_loaded = False
_engine_loading = False
_engine_instance = None
_engine_error: Optional[str] = None
_engine_load_seconds: Optional[float] = None
_weights_downloaded_cache: Optional[bool] = None
_vieneu_speed_factor = 1.0
_job_tasks: Dict[int, asyncio.Task] = {}
_job_progress: Dict[int, int] = {}
_job_stages: Dict[int, str] = {}
_vieneu_inference_lock = threading.Lock()
_tts_slots = threading.BoundedSemaphore(2)

VOICES_DIR = settings.voices_dir
DEFAULT_VIDEO_VOICE_SETTING = "default_video_voice"
VOICE_PREVIEW_MAX_CHARS = 240


class VoiceProfileValidationError(ValueError):
    """Raised when an uploaded reference cannot meet configured profile requirements."""


def get_default_video_voice(db=None) -> str:
    """Return the voice key saved in Voice Studio, falling back to the Vietnamese narrator."""
    close_db = db is None
    if db is None:
        db = SessionLocal()
    fallback = "edge:vi-VN-HoaiMyNeural"
    try:
        row = db.query(AppSetting).filter_by(key=DEFAULT_VIDEO_VOICE_SETTING).first()
        saved_key = normalize_edge_voice_key(str(row.value or "")) if row else ""
        if saved_key:
            resolved = resolve_voice(saved_key, db)
            if resolved.get("type") == "profile" and not resolved["profile"].is_shared:
                return fallback
            if resolved.get("type") != "missing_profile":
                return saved_key
        return fallback
    except Exception:
        return fallback
    finally:
        if close_db:
            db.close()


def save_default_video_voice(db, voice_key: str) -> str:
    """Persist the voice chosen in the Voice Studio video-default control."""
    key = normalize_edge_voice_key(voice_key)
    if not key:
        raise ValueError("Chưa chọn giọng lời bình cho video")
    resolved = resolve_voice(key, db)
    if resolved.get("type") == "missing_profile":
        raise ValueError(resolved.get("error") or "Không tìm thấy hồ sơ giọng")
    if resolved.get("type") == "profile" and not resolved["profile"].is_shared:
        raise ValueError("Giọng nhân bản riêng tư không thể làm giọng mặc định cho video")
    row = db.query(AppSetting).filter_by(key=DEFAULT_VIDEO_VOICE_SETTING).first()
    if row is None:
        row = AppSetting(key=DEFAULT_VIDEO_VOICE_SETTING, value=key)
        db.add(row)
    else:
        row.value = key
    db.commit()
    return resolved.get("voice_label") or key


def _voices_dir() -> Path:
    d = settings.voices_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _generate_fallback_audio(output_path: Path, duration: float = 3.0, *args, **kwargs) -> bool:
    """Generate a standalone silent audio placeholder with FFmpeg ``anullsrc``.

    This utility is intentionally separate from :func:`synthesize_to_file`.
    Callers must opt in explicitly when a placeholder is acceptable; a failed TTS
    request must never be masked by silently generated audio.
    """
    try:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        seconds = max(0.05, float(duration))
        result = proc_run(
            [
                FFMPEG_BIN,
                "-y",
                "-f", "lavfi",
                "-i", "anullsrc=r=24000:cl=mono",
                "-t", str(seconds),
                "-q:a", "9",
                "-acodec", "libmp3lame",
                str(output_path),
            ],
            timeout=30.0,
        )
        return (
            result.returncode == 0
            and output_path.is_file()
            and output_path.stat().st_size > 0
        )
    except Exception as exc:
        logger.error("Fallback audio generation failed: %s", exc)
        return False


_LEGACY_VIENEU_MAP: Dict[str, Dict[str, str]] = {
    "nu_mien_bac": {
        "preset_name": "Mai Anh",
        "label": "VieNeu Nữ Miền Bắc — Mai Anh (Offline)",
        "gender": "female",
        "region": "Bắc",
    },
    "nam_mien_bac": {
        "preset_name": "Hải Đăng",
        "label": "VieNeu Nam Miền Bắc — Hải Đăng (Offline)",
        "gender": "male",
        "region": "Bắc",
    },
    "nu_mien_nam": {
        "preset_name": "Thùy Dung",
        "label": "VieNeu Nữ Miền Nam — Thùy Dung (Offline)",
        "gender": "female",
        "region": "Nam",
    },
    "nam_mien_nam": {
        "preset_name": "Minh Triết",
        "label": "VieNeu Nam Miền Nam — Minh Triết (Offline)",
        "gender": "male",
        "region": "Nam",
    },
}


def _load_vieneu_presets_meta() -> Dict[str, Dict[str, Any]]:
    try:
        import vieneu
        pfile = Path(vieneu.__file__).resolve().parent / "assets" / "voices_v3_turbo.json"
        if pfile.is_file():
            data = json.loads(pfile.read_text(encoding="utf-8"))
            presets = data.get("presets") or {}
            if isinstance(presets, dict):
                return presets
    except Exception:
        pass
    return {}


def _probe_audio_duration(path: Path) -> float:
    if not path.is_file() or path.stat().st_size == 0:
        return 0.0
    try:
        res = proc_run(
            [
                FFPROBE_BIN,
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_type:format=duration",
                "-of", "json",
                str(path),
            ],
            timeout=20.0,
        )
        if res.returncode != 0:
            return 0.0
        payload = json.loads(res.stdout or "{}")
        streams = payload.get("streams") or []
        if not any(s.get("codec_type") == "audio" for s in streams):
            return 0.0
        dur = float((payload.get("format") or {}).get("duration") or 0.0)
        return dur if dur > 0.0 else 0.0
    except Exception:
        return 0.0


def _verify_audio_file(path: Path) -> Tuple[bool, float, str]:
    """Validate that path is a non-empty, ffprobe-readable, non-silent audio file."""
    p = Path(path)

    def _reject(reason: str) -> Tuple[bool, float, str]:
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
        return False, 0.0, reason

    if not p.is_file() or p.stat().st_size <= 0:
        return _reject("Output audio file missing or 0 bytes")

    dur = _probe_audio_duration(p)
    if dur <= 0.05:
        return _reject(f"ffprobe rejected audio or duration too short ({dur:.3f}s)")

    try:
        vol = proc_run(
            [FFMPEG_BIN, "-i", str(p), "-af", "volumedetect", "-f", "null", "-"],
            timeout=30.0,
        )
        m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", vol.stderr or "")
        if not m:
            return _reject("volumedetect returned no audio statistics")
        max_db = float(m.group(1))
        if max_db <= -80.0:
            return _reject(f"Output audio is effectively silent (max_volume={max_db:.1f} dB)")
    except Exception as exc:
        return _reject(f"volumedetect failed: {exc}")

    return True, dur, ""


def _write_measured_segment_srt(
    text_segments: List[str],
    sample_counts: List[int],
    sample_rate: int,
    srt_path: Path,
) -> None:
    """Write cue boundaries from each synthesized segment's measured samples.

    Segment boundaries are cumulative ``samples / sample_rate`` measurements,
    not estimated word timings. Samples come from the synthesized waveforms
    after VieNeu has applied the selected speaking speed.
    """
    if len(text_segments) != len(sample_counts) or not text_segments:
        raise ValueError("VieNeu subtitle segments do not match synthesized audio segments")
    if not isinstance(sample_rate, int) or sample_rate <= 0:
        raise ValueError("VieNeu returned an invalid sample rate")
    if any(not str(text).strip() or int(count) <= 0 for text, count in zip(text_segments, sample_counts)):
        raise ValueError("VieNeu returned an empty text or audio segment")

    def timestamp(seconds: float) -> str:
        total_ms = max(0, round(seconds * 1000))
        total_seconds, milliseconds = divmod(total_ms, 1000)
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds_part = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds_part:02d},{milliseconds:03d}"

    lines = []
    cumulative_samples = 0
    for index, (text, count) in enumerate(zip(text_segments, sample_counts), 1):
        start = cumulative_samples / sample_rate
        cumulative_samples += int(count)
        end = cumulative_samples / sample_rate
        lines.append(f"{index}\n{timestamp(start)} --> {timestamp(end)}\n{text.strip()}\n")

    path = Path(srt_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def clean_voiceover_script(raw_text: str) -> str:
    """Extract and sanitize voiceover speech text from a structured video/scene script.
    Strips scene markers, timecodes, visual instructions (HÌNH ẢNH GỢI Ý), camera prompts, and hashtags,
    retaining only the pure spoken narration sentences for TTS voice synthesis.
    """
    if not raw_text or not raw_text.strip():
        return ""
    raw = raw_text.strip()

    # Pattern 1: Section with explicit LỜI BÌNH KỊCH BẢN VOICE-OVER
    if re.search(r"LỜI\s*BÌNH\s*KỊCH\s*BẢN\s*VOICE[\-_]OVER", raw, re.IGNORECASE):
        m = re.search(
            r"#?\s*🎙️?\s*LỜI\s*BÌNH\s*KỊCH\s*BẢN\s*VOICE[\-_]OVER[^\n]*\n([\s\S]*?)(?:\n\s*[-=]{3,}|\n\s*#|\Z)",
            raw,
            re.IGNORECASE,
        )
        if m:
            section = m.group(1).strip()
            lines = []
            for l in section.split("\n"):
                line = l.strip()
                if not line:
                    continue
                if line.startswith("(") and line.endswith(")"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    continue
                if re.match(r"^(?:#|===|---|\*\*\*)", line):
                    continue
                lines.append(line)
            res = "\n\n".join(lines).strip()
            if len(res) > 20:
                return res

    # Pattern 2: Storyboard format with explicit LỜI BÌNH / VOICEOVER / LỜI THOẠI markers
    spoken_marker_pattern = re.compile(
        r"^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:🗣️|🎙️)?\s*(?:\[?\d+[\-–:]\d+\s*s?\]?\s*)?(?:LỜI\s*BÌNH|VOICEOVER|VOICE[\-_]OVER|LỜI\s*THOẠI|THUYẾT\s*MINH|LỜI\s*DẪN)\s*(?:\*{1,2}|_{1,2})?\s*:\s*(.*)$",
        re.IGNORECASE,
    )

    ignore_marker_pattern = re.compile(
        r"^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:🖼️|🎬|📷|🎵|🏷️|📌)?\s*(?:HÌNH\s*ẢNH(?:\s*GỢI\s*Ý)?|MÔ\s*TẢ(?:\s*HÌNH\s*ẢNH)?|VISUAL|B-ROLL|CAMERA|PROMPT(?:\s*ẢNH)?|ÂM\s*THANH|SFX|BGM|NHẠC\s*NỀN|HASHTAGS?|NOTE|GHI\s*CHÚ|TIÊU\s*ĐỀ|5\s*GỢI\s*Ý|5W1H|SA-PÔ|CẢNH\s*\d+|PHÂN\s*CẢNH\s*\d+|SCENE\s*\d+)\s*(?:\*{1,2}|_{1,2})?\s*:",
        re.IGNORECASE,
    )

    header_or_timecode_pattern = re.compile(
        r"^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:\[\s*\d+[\-–:]\d+\s*s?\s*\]|\(\s*\d+[\-–:]\d+\s*s?\s*\))\s*(?:HOOK|THÂN\s*BÀI|KẾT|CTA|CẢNH|\d+\s*CẢNH)?[^\n]*(?:\*{1,2}|_{1,2})?$",
        re.IGNORECASE,
    )

    scene_title_pattern = re.compile(
        r"^(?:[\*\-\•]\s*)?(?:\*{1,2}|_{1,2})?\s*(?:CẢNH|PHÂN\s*CẢNH|SCENE|PHẦN)\s*\d+.*(?:\*{1,2}|_{1,2})?$",
        re.IGNORECASE,
    )

    has_explicit_spoken = bool(spoken_marker_pattern.search(raw)) or bool(re.search(r"LỜI\s*BÌNH\s*:", raw, re.IGNORECASE))

    if has_explicit_spoken:
        spoken_blocks = []
        current_spoken = []
        in_spoken_block = False

        for line in raw.split("\n"):
            line_str = line.strip()
            if not line_str:
                continue

            m_spoken = spoken_marker_pattern.match(line_str)
            if m_spoken:
                if current_spoken:
                    spoken_blocks.append(" ".join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = True
                content = m_spoken.group(1).strip()
                content = re.sub(r"^\*{1,2}|_{1,2}", "", content)
                content = re.sub(r"\*{1,2}$|_{1,2}$", "", content).strip()
                if content:
                    current_spoken.append(content)
                continue

            if ignore_marker_pattern.match(line_str) or header_or_timecode_pattern.match(line_str) or scene_title_pattern.match(line_str):
                if in_spoken_block and current_spoken:
                    spoken_blocks.append(" ".join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = False
                continue

            if re.match(r"^(?:===|---|[-*•]{3,}|#+)", line_str):
                if in_spoken_block and current_spoken:
                    spoken_blocks.append(" ".join(current_spoken).strip())
                    current_spoken = []
                in_spoken_block = False
                continue

            if in_spoken_block:
                clean_cont = re.sub(r"^\*{1,2}|_{1,2}", "", line_str)
                clean_cont = re.sub(r"\*{1,2}$|_{1,2}$", "", clean_cont).strip()
                current_spoken.append(clean_cont)

        if current_spoken:
            spoken_blocks.append(" ".join(current_spoken).strip())

        if spoken_blocks:
            return "\n\n".join(spoken_blocks)

    return raw


def vieneu_installed() -> bool:
    try:
        import vieneu  # noqa: F401
        return hasattr(vieneu, "Vieneu")
    except ImportError:
        return False


def _check_weights_downloaded() -> bool:
    global _weights_downloaded_cache
    if _weights_downloaded_cache is not None:
        return _weights_downloaded_cache
    if not vieneu_installed():
        _weights_downloaded_cache = False
        return False
    try:
        from vieneu import Vieneu
        inst = Vieneu(
            mode=getattr(settings, "VOICE_ENGINE_MODE", "v3turbo"),
            precision=getattr(settings, "VOICE_ENGINE_PRECISION", "fp32"),
            local_files_only=True,
        )
        _weights_downloaded_cache = bool(getattr(inst, "weights_available", lambda: False)())
    except Exception:
        _weights_downloaded_cache = False
    return _weights_downloaded_cache


def start_engine_loading() -> None:
    global _engine_loading, _engine_error, _weights_downloaded_cache
    if _engine_loaded or _engine_loading:
        return
    loop = asyncio.get_running_loop()
    _engine_loading = True
    _engine_error = None
    _weights_downloaded_cache = None

    async def _warm():
        global _engine_loading
        try:
            await asyncio.to_thread(_load_engine)
        except Exception as e:
            logger.warning(f"Không thể load engine VieNeu-TTS: {e}")
        finally:
            _engine_loading = False

    loop.create_task(_warm())


def _load_engine() -> None:
    # Warmup and synthesis share one model. Replacing it while an inference is
    # active can load a second set of ONNX graphs and race model initialization.
    with _vieneu_inference_lock:
        _load_engine_locked()


def _load_engine_locked() -> None:
    global _engine_instance, _engine_loaded, _engine_error, _engine_load_seconds, _weights_downloaded_cache
    if _engine_loaded and _engine_instance is not None:
        return
    if not vieneu_installed():
        _engine_loaded = False
        _engine_error = "Gói VieNeu chưa được cài đặt."
        return
    t0 = time.monotonic()
    try:
        from vieneu import Vieneu
        mode = getattr(settings, "VOICE_ENGINE_MODE", "v3turbo")
        precision = getattr(settings, "VOICE_ENGINE_PRECISION", "fp32")
        inst = _engine_instance
        if inst is None:
            inst = Vieneu(mode=mode, precision=precision, local_files_only=True)
        _engine_instance = inst
        _weights_downloaded_cache = bool(getattr(inst, "weights_available", lambda: False)())
        if not _weights_downloaded_cache:
            _engine_loaded = False
            _engine_error = "Chưa tải mô hình VieNeu ONNX về máy; đang dùng Edge-TTS."
            return
        # Check whether standalone inference is actually runnable (never mark loaded=True if infer() fails)
        try:
            import numpy as np
            audio = np.asarray(inst.infer("Thử nghiệm", voice="Hải Đăng"), dtype=np.float32)
            if not audio.size or not np.isfinite(audio).all() or float(np.max(np.abs(audio))) <= 1e-4:
                raise RuntimeError("VieNeu trả về âm thanh trống hoặc không hợp lệ")
            _engine_loaded = True
            _engine_error = None
            _engine_load_seconds = round(time.monotonic() - t0, 2)
            logger.info("VieNeu-TTS engine loaded and verified in %.2fs.", _engine_load_seconds)
        except Exception as infer_exc:
            _engine_loaded = False
            _engine_error = f"VieNeu ONNX chưa sẵn sàng cho tổng hợp độc lập ({infer_exc}); dùng Edge-TTS."
            logger.warning("VieNeu-TTS weights present but standalone infer unavailable: %s", infer_exc)
    except Exception as exc:
        _engine_loaded = False
        _engine_error = str(exc)
        logger.warning(f"VieNeu-TTS load error: {exc}")
    finally:
        _engine_load_seconds = round(time.monotonic() - t0, 2)


def engine_status() -> Dict[str, Any]:
    inst = vieneu_installed()
    ffmpeg_ok = bool(Path(FFMPEG_BIN).is_file() or shutil.which(FFMPEG_BIN))
    downloaded = _check_weights_downloaded()
    return {
        "engine": "vieneu" if (_engine_loaded and _engine_error is None) else "edge",
        "installed": inst,
        "vieneu_installed": inst,
        "loaded": _engine_loaded,
        "loading": _engine_loading,
        "downloaded": downloaded,
        "download_mb": 610.0 if downloaded else 0.0,
        "download_total_mb": 610.0,
        "ffmpeg": ffmpeg_ok,
        "ffmpeg_error": None if ffmpeg_ok else "Thiếu ffmpeg: chưa xuất được MP3.",
        "mode": getattr(settings, "VOICE_ENGINE_MODE", "v3turbo"),
        "precision": getattr(settings, "VOICE_ENGINE_PRECISION", "fp32"),
        "load_seconds": _engine_load_seconds,
        "error": _engine_error,
    }


def list_preset_voices() -> List[Dict[str, Any]]:
    presets: List[Dict[str, Any]] = [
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
        {"key": "edge:fr-FR-YvetteNeural", "label": "Yvette (Edge, Pháp Nữ)", "engine": "edge", "lang": "fr"},
        {"key": "edge:fr-FR-YvesNeural", "label": "Yves (Edge, Pháp Nam)", "engine": "edge", "lang": "fr"},
        # German
        {"key": "edge:de-DE-TanjaNeural", "label": "Tanja (Edge, Đức Nữ)", "engine": "edge", "lang": "de"},
        {"key": "edge:de-DE-ChristophNeural", "label": "Christoph (Edge, Đức Nam)", "engine": "edge", "lang": "de"},
        # Spanish
        {"key": "edge:es-ES-ElviraNeural", "label": "Elvira (Edge, Tây Ban Nha Nữ)", "engine": "edge", "lang": "es"},
        {"key": "edge:es-ES-AlvaroNeural", "label": "Alvaro (Edge, Tây Ban Nha Nam)", "engine": "edge", "lang": "es"},
    ]
    if vieneu_installed():
        for legacy_key, info in _LEGACY_VIENEU_MAP.items():
            presets.append({
                "key": f"vieneu:{legacy_key}",
                "label": info["label"],
                "engine": "vieneu",
                "lang": "vi",
                "gender": info["gender"],
                "region": info["region"],
                "preset_name": info["preset_name"],
            })
        v3_presets = _load_vieneu_presets_meta()
        ordered = sorted(
            v3_presets.items(),
            key=lambda kv: (kv[1].get("featured") is None, kv[1].get("featured") or 999, kv[0]),
        )
        for pname, meta in ordered:
            gender = str(meta.get("gender") or "female").lower()
            region = str(meta.get("region") or "Bắc")
            desc = str(meta.get("description") or "").strip()
            g_vi = "Nam" if gender == "male" else "Nữ"
            label = f"{pname} (VieNeu, {g_vi} {region}" + (f", {desc}" if desc else "") + ")"
            presets.append({
                "key": f"vieneu:{pname}",
                "label": label,
                "engine": "vieneu",
                "lang": "vi",
                "gender": gender,
                "region": region,
                "style": meta.get("style"),
            })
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
                "gender": getattr(p, "gender", "female") or "female",
            })
    finally:
        db.close()
    return voices


def _edge_voice_for_gender(gender: Optional[str]) -> str:
    return "vi-VN-NamMinhNeural" if (gender or "").strip().lower() == "male" else "vi-VN-HoaiMyNeural"


def resolve_voice(voice_key: str, db=None) -> Dict[str, Any]:
    vk = normalize_edge_voice_key(voice_key)
    if vk.startswith("profile:") or vk.startswith("clone:"):
        raw_id = vk.split(":", 1)[1].strip()
        try:
            profile_id = int(raw_id)
        except (ValueError, TypeError):
            return {
                "type": "missing_profile",
                "engine": "none",
                "voice_label": vk,
                "error": f"Mã hồ sơ giọng không hợp lệ: {vk}",
            }

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            p = db.query(VoiceProfile).filter_by(id=profile_id).first()
            if p:
                gender = (getattr(p, "gender", None) or "female").strip().lower()
                return {
                    "type": "profile",
                    "profile": p,
                    "profile_id": p.id,
                    "ref_audio": p.ref_audio_path,
                    "gender": gender,
                    "fallback_edge": _edge_voice_for_gender(gender),
                    "engine": "vieneu" if vieneu_installed() else "edge",
                    "voice_label": p.name,
                }
            return {
                "type": "missing_profile",
                "engine": "none",
                "voice_label": vk,
                "error": f"Không tìm thấy hồ sơ giọng #{profile_id}",
            }
        finally:
            if close_db:
                db.close()

    if vk.startswith("vieneu:"):
        preset = vk.split(":", 1)[1].strip()
        if preset in _LEGACY_VIENEU_MAP:
            info = _LEGACY_VIENEU_MAP[preset]
            gender = info["gender"]
            return {
                "type": "vieneu",
                "preset": preset,
                "preset_name": info["preset_name"],
                "gender": gender,
                "fallback_edge": _edge_voice_for_gender(gender),
                "engine": "vieneu",
                "voice_label": info["label"],
            }
        v3_presets = _load_vieneu_presets_meta()
        matched_name = preset
        gender = "male" if "nam" in preset.lower() else "female"
        for pname, meta in v3_presets.items():
            aliases = [str(a).lower() for a in (meta.get("aliases") or [])]
            if pname.lower() == preset.lower() or preset.lower() in aliases:
                matched_name = pname
                gender = str(meta.get("gender") or "female").lower()
                break
        return {
            "type": "vieneu",
            "preset": preset,
            "preset_name": matched_name,
            "gender": gender,
            "fallback_edge": _edge_voice_for_gender(gender),
            "engine": "vieneu",
            "voice_label": f"{matched_name} (VieNeu)",
        }

    clean_key = vk[5:] if vk.startswith("edge:") else vk
    return {"type": "edge", "key": clean_key, "engine": "edge", "voice_label": clean_key}


def chunk_text_for_tts(text: str, min_chars: int = 250, max_chars: int = 350) -> List[str]:
    """Split text into sentence-bounded chunks (250-350 chars) for TTS stability."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    raw_sentences = re.split(r"(?<=[.?!;\n])\s+", text)
    sentences = [s.strip() for s in raw_sentences if s.strip()]

    chunks: List[str] = []
    current_chunk = ""

    for s in sentences:
        if len(s) > max_chars:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = ""
            clauses = re.split(r"(?<=[,:])\s+", s)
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


def _clamp_speed(speed: Any) -> float:
    try:
        val = float(1.0 if speed is None else speed)
    except (TypeError, ValueError):
        val = 1.0
    return max(0.5, min(2.0, val))


def _clamp_expressiveness(value: Any) -> float:
    try:
        value = float(0.8 if value is None else value)
    except (TypeError, ValueError):
        return 0.8
    return max(0.2, min(1.5, value)) if math.isfinite(value) else 0.8


def _encode_wav_to_target(wav_path: Path, output_path: Path, speed: float = 1.0) -> bool:
    cmd = [FFMPEG_BIN, "-y", "-i", str(wav_path)]
    if abs(speed - 1.0) > 0.01:
        cmd.extend(["-filter:a", f"atempo={speed:.3f}"])
    if output_path.suffix.lower() == ".wav":
        cmd.extend(["-acodec", "pcm_s16le", "-ar", "24000", "-ac", "1", str(output_path)])
    else:
        cmd.extend(["-acodec", "libmp3lame", "-q:a", "2", str(output_path)])
    res = proc_run(cmd, timeout=90.0)
    return res.returncode == 0 and output_path.is_file() and output_path.stat().st_size > 0


async def _synthesize_edge_audio(text: str, edge_voice: str, output_path: Path, speed: float = 1.0, subtitle_path: Optional[Path] = None) -> bool:
    import edge_tts
    from edge_tts.exceptions import NoAudioReceived

    chunks = chunk_text_for_tts(text, min_chars=250, max_chars=350)
    if not chunks:
        return False
    if not edge_voice or not edge_voice.strip():
        return False

    speed = _clamp_speed(speed)
    rate_pct = int(round((speed - 1.0) * 100))
    rate_str = f"{rate_pct:+d}%"
    want_wav = output_path.suffix.lower() == ".wav"

    with tempfile.TemporaryDirectory(prefix="inew_edge_tts_") as tmpdir:
        tmp_root = Path(tmpdir)
        chunk_files: List[Path] = []
        boundary_events = []
        audio_offset = 0
        for idx, chunk in enumerate(chunks):
            c_file = tmp_root / f"chunk_{idx:03d}.mp3"
            metadata = tmp_root / f"chunk_{idx:03d}.jsonl" if subtitle_path else None
            c_timeout = max(25.0, len(chunk.split()) / 1.5 + 15.0)
            last_exc: Optional[Exception] = None
            for attempt in range(3):
                await charge_media("voice")
                try:
                    # Word timing is supported by the selected voice and also avoids
                    # the intermittent empty SentenceBoundary response from Edge.
                    # Each attempt starts clean; partial audio must never be reused.
                    c_file.unlink(missing_ok=True)
                    if metadata:
                        metadata.unlink(missing_ok=True)
                    comm = edge_tts.Communicate(chunk, edge_voice, rate=rate_str, boundary="WordBoundary")
                    save = comm.save(str(c_file), str(metadata)) if metadata else comm.save(str(c_file))
                    await asyncio.wait_for(save, timeout=c_timeout)
                    if c_file.is_file() and c_file.stat().st_size > 0:
                        last_exc = None
                        break
                    last_exc = RuntimeError(f"Edge TTS chunk {idx} produced empty file")
                except NoAudioReceived as exc:
                    last_exc = RuntimeError(
                        f"Dịch vụ Edge chưa trả âm thanh cho đoạn {idx + 1}/{len(chunks)} "
                        f"(giọng {edge_voice}) sau {attempt + 1}/3 lần thử. "
                        "Nội dung và giọng đã chọn được giữ nguyên; có thể thử lại khi dịch vụ phục hồi."
                    )
                    logger.warning("Edge returned no audio for chunk %d, attempt %d/3", idx + 1, attempt + 1)
                except ValueError:
                    raise
                except Exception as exc:
                    last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
            if last_exc is not None:
                raise last_exc
            if not c_file.is_file() or c_file.stat().st_size == 0:
                raise RuntimeError(f"Edge TTS chunk {idx} failed or produced empty file")
            chunk_files.append(c_file)
            if metadata:
                for line in metadata.read_text(encoding="utf-8").splitlines():
                    event = json.loads(line)
                    if event["type"] == "WordBoundary":
                        event["offset"] += audio_offset
                        boundary_events.append(event)
                from app.services.video_remixer import get_media_duration_seconds
                chunk_duration = await asyncio.to_thread(get_media_duration_seconds, str(c_file))
                audio_offset += round(chunk_duration * 10_000_000)

        if len(chunk_files) == 1 and not want_wav:
            shutil.copyfile(str(chunk_files[0]), str(output_path))
        elif len(chunk_files) == 1 and want_wav:
            res = await asyncio.to_thread(proc_run,
                [FFMPEG_BIN, "-y", "-i", str(chunk_files[0]), "-acodec", "pcm_s16le", "-ar", "24000", "-ac", "1", str(output_path)],
                timeout=60.0,
            )
            if res.returncode != 0:
                return False
        else:
            concat_list = tmp_root / "concat.txt"
            concat_list.write_text(
                "\n".join(f"file '{cf.resolve().as_posix()}'" for cf in chunk_files),
                encoding="utf-8",
            )
            if want_wav:
                res = await asyncio.to_thread(proc_run,
                    [
                        FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
                        "-i", str(concat_list),
                        "-acodec", "pcm_s16le", "-ar", "24000", "-ac", "1",
                        str(output_path),
                    ],
                    timeout=90.0,
                )
                if res.returncode != 0:
                    return False
            else:
                res = await asyncio.to_thread(proc_run,
                    [
                        FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
                        "-i", str(concat_list),
                        "-c", "copy",
                        str(output_path),
                    ],
                    timeout=90.0,
                )
                if res.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
                    res2 = await asyncio.to_thread(proc_run,
                        [
                            FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
                            "-i", str(concat_list),
                            "-acodec", "libmp3lame", "-q:a", "2",
                            str(output_path),
                        ],
                        timeout=90.0,
                    )
                    if res2.returncode != 0:
                        return False

    if subtitle_path:
        if not boundary_events:
            raise RuntimeError("Dịch vụ TTS không trả mốc thời gian phụ đề")
        maker = edge_tts.SubMaker()
        group = None
        for event in boundary_events:
            if group and (len(group["text"]) + len(event["text"]) > 42 or group["text"].endswith((".", "!", "?"))):
                maker.feed(group)
                group = None
            if group is None:
                group = dict(event)
            else:
                group["text"] += " " + event["text"]
                group["duration"] = event["offset"] + event["duration"] - group["offset"]
        if group:
            maker.feed(group)
        Path(subtitle_path).write_text(maker.get_srt(), encoding="utf-8")
    ok, _dur, reason = await asyncio.to_thread(_verify_audio_file, output_path)
    if not ok:
        logger.warning(f"Edge TTS audio verification failed ({edge_voice}): {reason}")
        return False
    return True


def _synthesize_vieneu_blocking_locked(
    text: str,
    preset_name: str,
    ref_audio: Optional[str],
    output_path: Path,
    speed: float = 1.0,
    temperature: float = 0.8,
    subtitle_path: Optional[Path] = None,
) -> bool:
    import numpy as np
    from vieneu import Vieneu

    global _engine_instance
    if _engine_instance is None:
        _engine_instance = Vieneu(
            mode=getattr(settings, "VOICE_ENGINE_MODE", "v3turbo"),
            precision=getattr(settings, "VOICE_ENGINE_PRECISION", "fp32"),
            local_files_only=True,
        )
    engine = _engine_instance
    chunks = chunk_text_for_tts(text, min_chars=150, max_chars=240)
    if not chunks:
        return False

    wav_parts = []
    sample_counts = []
    for chunk in chunks:
        wav = engine.infer(chunk, voice=preset_name, ref_audio=ref_audio, speed=speed,
                           temperature=_clamp_expressiveness(temperature))
        arr = np.asarray(wav, dtype=np.float32)
        if arr.size == 0 or not np.isfinite(arr).all() or float(np.max(np.abs(arr))) <= 1e-4:
            raise RuntimeError("VieNeu returned empty or silent waveform")
        segment = arr.reshape(-1)
        wav_parts.append(segment)
        sample_counts.append(int(segment.size))

    full_wav = np.concatenate(wav_parts) if len(wav_parts) > 1 else wav_parts[0]
    with tempfile.TemporaryDirectory(prefix="inew_vieneu_") as tmpdir:
        tmp_wav = Path(tmpdir) / "vieneu_raw.wav"
        engine.save_wav(full_wav, str(tmp_wav), sr=getattr(engine, "sample_rate", 48000))
        if not _encode_wav_to_target(tmp_wav, output_path, speed=1.0):
            return False

    ok, _dur, reason = _verify_audio_file(output_path)
    if not ok:
        logger.warning(f"VieNeu audio verification failed: {reason}")
        return False
    if subtitle_path:
        sample_rate = int(getattr(engine, "sample_rate", 48000) or 0)
        _write_measured_segment_srt(chunks, sample_counts, sample_rate, Path(subtitle_path))
    return True


def _synthesize_vieneu_blocking(
    text: str,
    preset_name: str,
    ref_audio: Optional[str],
    output_path: Path,
    speed: float = 1.0,
    temperature: float = 0.8,
    subtitle_path: Optional[Path] = None,
) -> bool:
    """Serialize access to the shared VieNeu engine instance."""
    with _vieneu_inference_lock:
        return _synthesize_vieneu_blocking_locked(text, preset_name, ref_audio, output_path, speed, temperature,
                                                   subtitle_path)


async def _synthesize_to_file(
    text: str,
    voice_key: str,
    output_path: Path,
    speed: float = 1.0,
    expressiveness: float = 0.8,
    allow_fallback: bool = True,
    subtitle_path: Optional[Path] = None,
    raise_on_error: bool = False,
) -> bool:
    if not (text or "").strip():
        logger.warning("synthesize_to_file called with empty text; rejecting.")
        return False

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    speed = _clamp_speed(speed)
    res = resolve_voice(voice_key)

    if res["type"] == "missing_profile":
        error = res.get("error") or f"Missing voice profile: {voice_key}"
        logger.error(error)
        if raise_on_error:
            raise RuntimeError(error)
        return False

    success = False
    last_error = None
    if res["type"] == "edge":
        try:
            success = await _synthesize_edge_audio(text, res["key"], output_path, speed=speed, **({"subtitle_path": subtitle_path} if subtitle_path else {}))
        except Exception as e:
            last_error = e
            logger.warning(f"Edge TTS synthesis failed for {voice_key}: {e}")
            success = False
    elif res["type"] in ("vieneu", "profile"):
        if vieneu_installed():
            try:
                # Keep ownership until the real inference thread has stopped,
                # even when the managed job receives repeated cancellation.
                from app.services.tasks import run_blocking
                vieneu_args = (
                    text,
                    res.get("preset_name") or res.get("preset") or "Hải Đăng",
                    res.get("ref_audio"),
                    output_path,
                    speed,
                    _clamp_expressiveness(expressiveness),
                )
                vieneu_kwargs = {"subtitle_path": subtitle_path} if subtitle_path else {}
                success = await run_blocking(_synthesize_vieneu_blocking, *vieneu_args, **vieneu_kwargs)
            except asyncio.CancelledError:
                try:
                    output_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            except Exception as e:
                last_error = e
                logger.warning("VieNeu TTS unavailable/failed (%s): %s%s", voice_key, e,
                               "; routing to Edge-TTS fallback." if allow_fallback else "")
                success = False
        else:
            last_error = RuntimeError("Gói VieNeu chưa được cài đặt; chưa thể tạo giọng đã chọn.")
        if not success and allow_fallback:
            fallback_edge = res.get("fallback_edge") or _edge_voice_for_gender(res.get("gender"))
            try:
                success = await _synthesize_edge_audio(text, fallback_edge, output_path, speed=speed,
                                                       subtitle_path=subtitle_path)
            except Exception as e:
                last_error = e
                logger.warning(f"Edge TTS fallback failed for {voice_key} -> {fallback_edge}: {e}")
                success = False

    if not success:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        if raise_on_error:
            raise RuntimeError(f"TTS {voice_key} thất bại: {last_error or 'không có dữ liệu âm thanh'}")
        return False

    verified, _dur, reason = await asyncio.to_thread(_verify_audio_file, output_path)
    if not verified:
        logger.error(f"Audio verification failed for {voice_key} -> {output_path}: {reason}")
        try:
            if output_path.exists():
                output_path.unlink()
        except OSError:
            pass
        if raise_on_error:
            raise RuntimeError(f"Âm thanh của {voice_key} không hợp lệ: {reason}")
        return False
    return True


async def synthesize_to_file(text: str, voice_key: str, output_path: Path, speed: float = 1.0,
                             expressiveness: float = 0.8, allow_fallback: bool = True,
                             subtitle_path: Optional[Path] = None, raise_on_error: bool = False) -> bool:
    while not _tts_slots.acquire(blocking=False):
        await asyncio.sleep(0.1)
    try:
        return await _synthesize_to_file(text, voice_key, output_path, speed, expressiveness,
                                         allow_fallback, subtitle_path, raise_on_error)
    finally:
        _tts_slots.release()


async def synthesize_voiceover_audio_async(text: str, voice_key: str, output_path: Path, speed: float = 1.0) -> bool:
    return await synthesize_to_file(text, voice_key, output_path, speed)


def start_job(
    db,
    user_id: int,
    text: str,
    voice_key: str,
    post_id: Optional[int] = None,
    speed: float = 1.0,
    expressiveness: float = 0.8,
) -> VoiceJob:
    voice_key = normalize_edge_voice_key(voice_key)
    max_chars = max(1, int(getattr(settings, "VOICE_MAX_TEXT_CHARS", 10000)))
    if len(text or "") > max_chars:
        raise ValueError(f"Văn bản vượt quá giới hạn {max_chars} ký tự.")
    res = resolve_voice(voice_key, db)
    clamped_speed = _clamp_speed(speed)
    clamped_expr = _clamp_expressiveness(expressiveness)

    job = VoiceJob(
        user_id=user_id,
        raw_post_id=post_id,
        voice_key=voice_key,
        voice_label=res.get("voice_label") or voice_key,
        text=text,
        speed=clamped_speed,
        expressiveness=clamped_expr,
        status="queued",
        progress=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    from app.services.tasks import spawn
    from app.services import job_registry
    key = job_registry.register("voice", job.id, user_id, post_id, "Giọng đọc", "queued")
    task = spawn(_run_job(job.id), job_key=key)
    if task and hasattr(task, "add_done_callback"):
        _job_tasks[job.id] = task
        task.add_done_callback(lambda _: _job_tasks.pop(job.id, None))
    return job


def can_restart_local(job,uid):
    return bool(job and job.user_id==uid and job.status in ("failed","interrupted","cancelled")
                and job.voice_key.startswith("vieneu:") and job.text.strip()
                and job.voice_key.split(":",1)[1] in _load_vieneu_presets_meta()
                and resolve_voice(job.voice_key).get("type")=="vieneu")


def restart_local_job(db,job_id,uid):
    from app.services import job_registry as registry
    from app.services.tasks import spawn
    key=registry.job_key("voice",job_id)
    previous=registry.get(key)
    job=db.get(VoiceJob,job_id)
    if not can_restart_local(job,uid) or not previous or previous["user_id"]!=uid:
        raise registry.JobConflict("Chỉ dựng lại bản đọc VieNeu cục bộ của chính bạn.")
    registry.claim(key,resume=True)
    try:
        job.status="queued"
        job.progress=0
        job.error_message=None
        job.finished_at=None
        db.commit()
        task=spawn(_run_job(job_id),job_key=key,claimed=True)
    except Exception:
        db.rollback()
        db.query(VoiceJob).filter_by(id=job_id,status="queued").update({"status":previous["status"]})
        db.commit()
        registry.rollback_claim(key,previous)
        raise
    _job_tasks[job_id]=task
    task.add_done_callback(lambda _: _job_tasks.pop(job_id,None))
    return task


async def _run_job(job_id: int) -> None:
    from app.services.tasks import run_blocking

    db = SessionLocal()
    t0 = time.monotonic()
    try:
        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if not job or job.status not in ("pending", "processing", "queued", "running"):
            return
        job.status = "running"
        job.progress = 20
        _job_progress[job_id] = 20
        _job_stages[job_id] = "Đang tổng hợp giọng đọc"
        db.commit()

        out_file = _voices_dir() / f"voice_job_{job_id}.mp3"
        _job_progress[job_id] = 45
        success = await synthesize_to_file(
            job.text,
            job.voice_key,
            out_file,
            speed=job.speed or 1.0,
            expressiveness=job.expressiveness or 0.8,
            allow_fallback=False,
            raise_on_error=True,
        )

        elapsed = round(time.monotonic() - t0, 2)
        ok_audio, dur, reason = (
            await run_blocking(_verify_audio_file, out_file)
            if success else (False, 0.0, "Synthesis returned False")
        )

        db.expire_all()
        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if job and job.status == "cancelled":
            out_file.unlink(missing_ok=True)
        elif job:
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            if ok_audio:
                job.status = "done"
                job.progress = 100
                job.output_path = str(out_file)
                job.duration_seconds = round(dur, 2)
                job.render_seconds = elapsed
                job.finished_at = now_utc
                job.error_message = None
            else:
                job.status = "failed"
                job.progress = 0
                job.render_seconds = elapsed
                job.finished_at = now_utc
                job.error_message = reason or "Không thể tổng hợp giọng đọc"
            db.commit()
    except asyncio.CancelledError:
        db.rollback()
        db.expire_all()
        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if job:
            from app.services import job_registry
            state = job_registry.get(job_registry.job_key("voice", job_id))
            job.status = "cancelled" if state and state["cancel_requested"] else "interrupted"
            job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            job.error_message = "Đã dừng tổng hợp; cần kiểm tra trước khi tạo lại"
            db.commit()
        raise
    except Exception as e:
        logger.error(f"Error running voice job {job_id}: {e}")
        db.rollback()
        db.expire_all()
        j = db.query(VoiceJob).filter_by(id=job_id).first()
        if j and j.status != "cancelled":
            j.status = "failed"
            j.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            j.error_message = str(e)
            db.commit()
    finally:
        _job_progress.pop(job_id, None)
        _job_stages.pop(job_id, None)
        from app.services import job_registry
        db.expire_all()
        final = db.query(VoiceJob).filter_by(id=job_id).first()
        if final:
            job_registry.observe(job_registry.job_key("voice", job_id), status=final.status,
                                 progress=final.progress, error=final.error_message, output_path=final.output_path)
        db.close()


def cancel_job(db, job_id: int) -> bool:
    job = db.query(VoiceJob).filter_by(id=job_id).first()
    if job and job.status in ("pending", "processing", "queued", "running"):
        from app.services import job_registry
        from app.services.tasks import cancel_local
        key = job_registry.job_key("voice", job_id)
        try:
            job_registry.request_cancel(key)
        except job_registry.JobConflict:
            return False
        cancel_local(key)
        return True
    return False


def recover_stale_jobs(db) -> None:
    from app.services import job_registry
    stale = db.query(VoiceJob).filter(VoiceJob.status.in_(["pending", "processing", "queued", "running"])).all()
    for j in stale:
        if not job_registry.interrupted(job_registry.job_key("voice", j.id)):
            continue
        j.status = "failed"
        j.error_message = "Tiến trình bị gián đoạn do khởi động lại hệ thống"
    db.commit()


async def render_preview(
    voice_key: str,
    text: str,
    speed: float = 1.0,
    expressiveness: float = 0.8,
) -> Optional[Path]:
    """Render or reuse a preview using the stable voice/text cache key."""
    if not (text or "").strip():
        return None

    voice_key = normalize_edge_voice_key(voice_key)
    snippet = text[:VOICE_PREVIEW_MAX_CHARS]
    speed = _clamp_speed(speed)
    expressiveness = _clamp_expressiveness(expressiveness)
    cache_identity = json.dumps(
        ["strict-voice-v3-variation", voice_key, snippet, round(speed, 3), round(float(expressiveness), 3)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()[:16]
    prev_file = _voices_dir() / f"preview_{fingerprint}.mp3"
    if prev_file.is_file():
        valid, _duration, _reason = await asyncio.to_thread(_verify_audio_file, prev_file)
        if valid:
            return prev_file

    # Publish complete audio atomically: concurrent previews must never read a
    # partly written MP3 or delete another request's output during validation.
    descriptor, temporary_name = tempfile.mkstemp(prefix="preview_pending_", suffix=".mp3", dir=prev_file.parent)
    os.close(descriptor)
    temporary_file = Path(temporary_name)
    try:
        ok = await synthesize_to_file(
            snippet,
            voice_key,
            temporary_file,
            speed=speed,
            expressiveness=expressiveness,
            allow_fallback=False,
            raise_on_error=True,
        )
        if ok and temporary_file.is_file():
            os.replace(temporary_file, prev_file)
            return prev_file
        return None
    finally:
        temporary_file.unlink(missing_ok=True)


def create_profile(
    db,
    user_id: int,
    name: str,
    ref_audio_bytes: bytes,
    filename: str,
    is_shared: bool = False,
    speaker_name: Optional[str] = None,
    gender: str = "female",
    consent_note: Optional[str] = None,
    description: Optional[str] = None,
) -> VoiceProfile:
    max_upload_bytes = max(0, int(getattr(settings, "VOICE_REF_MAX_UPLOAD_MB", 100))) * 1024 * 1024
    if len(ref_audio_bytes) > max_upload_bytes:
        raise VoiceProfileValidationError("Tệp mẫu giọng vượt quá giới hạn dung lượng.")
    display_name = (name or "").strip()
    display_speaker = (speaker_name or name or "").strip()
    if not display_name or not display_speaker:
        raise VoiceProfileValidationError("Hãy nhập tên giọng và tên người nói.")

    vdir = _voices_dir()
    safe_base = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename or "sample.wav").name) or "sample.wav"
    audio_path = vdir / f"profile_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{safe_base}"
    with open(audio_path, "wb") as f:
        f.write(ref_audio_bytes)

    probed_seconds = _probe_audio_duration(audio_path)
    min_seconds = float(getattr(settings, "VOICE_REF_MIN_SECONDS", 3))
    max_seconds = float(getattr(settings, "VOICE_REF_MAX_SECONDS", 30))
    if not min_seconds <= probed_seconds <= max_seconds:
        try:
            audio_path.unlink()
        except OSError:
            pass
        if probed_seconds <= 0:
            raise VoiceProfileValidationError("Không đọc được âm thanh trong tệp mẫu.")
        raise VoiceProfileValidationError(
            f"Mẫu giọng phải dài từ {min_seconds:g} đến {max_seconds:g} giây."
        )
    ref_seconds = round(probed_seconds, 2)
    valid_audio, _duration, reason = _verify_audio_file(audio_path)
    if not valid_audio:
        raise VoiceProfileValidationError("Mẫu giọng không có âm thanh rõ hoặc tệp bị hỏng. Hãy chọn bản ghi có tiếng nói.")
    norm_gender = ("female" if gender is None else gender).strip().lower()
    if norm_gender not in ("male", "female", ""):
        norm_gender = "female"

    p = VoiceProfile(
        name=display_name,
        speaker_name=display_speaker,
        gender=norm_gender,
        reference_path=str(audio_path),
        reference_seconds=ref_seconds,
        consent_note=consent_note,
        description=(description or "").strip()[:512] or None,
        is_shared=is_shared,
        created_by_id=user_id,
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


def update_profile(
    db,
    profile_id: int,
    name: str,
    is_shared: bool,
    gender: Optional[str] = None,
    description: Optional[str] = None,
) -> Optional[VoiceProfile]:
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p:
        return None
    p.name = name
    p.is_shared = is_shared
    if gender is not None and gender.strip().lower() in ("male", "female", ""):
        p.gender = gender.strip().lower()
    if description is not None:
        p.description = description.strip()[:512] or None
    db.commit()
    db.refresh(p)
    return p


def profile_dict(p: VoiceProfile) -> Dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "speaker_name": p.speaker_name,
        "gender": p.gender,
        "description": p.description,
        "ref_audio_path": p.ref_audio_path,
        "reference_path": p.reference_path,
        "reference_seconds": p.reference_seconds,
        "consent_note": p.consent_note,
        "voice_key": f"profile:{p.id}",
        "is_shared": p.is_shared,
        "created_by_user_id": p.created_by_user_id,
        "created_by_id": p.created_by_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def job_dict(j: VoiceJob) -> Dict[str, Any]:
    terminal = j.status in ("done", "failed", "cancelled", "interrupted")
    pct = (100 if j.status == "done" else 0) if terminal else _job_progress.get(j.id, j.progress or 0)
    stage = (None if terminal else _job_stages.get(j.id)) or (
        "Hoàn tất" if j.status == "done" else (
            "Thất bại" if j.status == "failed" else (
                "Đã hủy" if j.status == "cancelled" else (
                    "Đã gián đoạn" if j.status == "interrupted" else "Đang tổng hợp"
                )
            )
        )
    )
    return {
        "id": j.id,
        "user_id": j.user_id,
        "post_id": j.raw_post_id,
        "voice_key": j.voice_key,
        "voice_label": j.voice_label or j.voice_key,
        "text": j.text,
        "speed": j.speed,
        "expressiveness": j.expressiveness,
        "status": j.status,
        "progress": {"percent": pct, "stage": stage},
        "output_path": j.output_path,
        "audio_path": j.output_path,
        "duration_seconds": j.duration_seconds,
        "render_seconds": j.render_seconds,
        "error": j.error_message,
        "error_message": j.error_message,
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def recover_pending_voice_jobs() -> int:
    """Do not repeat a paid synthesis or reset work owned by another process."""
    from app.services import job_registry
    job_registry.recover_dead_owners()
    recovered = 0
    with SessionLocal() as db:
        for job in db.query(VoiceJob).filter(VoiceJob.status.in_(["pending", "processing", "queued", "running"])).all():
            if job_registry.interrupted(job_registry.job_key("voice", job.id)):
                job.status = "interrupted"
                job.error_message = "Tiến trình đã dừng; kiểm tra rồi tạo lại giọng với cài đặt đã lưu"
                job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                recovered += 1
        db.commit()
    return recovered
