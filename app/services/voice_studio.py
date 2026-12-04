import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.database import SessionLocal
from app.models import AppSetting, User, VoiceJob, VoiceProfile
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run as proc_run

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

VOICES_DIR = settings.voices_dir
DEFAULT_VIDEO_VOICE_SETTING = "default_video_voice"


def get_default_video_voice(db=None) -> str:
    """Return the voice key saved in Voice Studio, falling back to the Vietnamese narrator."""
    close_db = db is None
    if db is None:
        db = SessionLocal()
    fallback = "edge:vi-VN-HoaiMyNeural"
    try:
        row = db.query(AppSetting).filter_by(key=DEFAULT_VIDEO_VOICE_SETTING).first()
        saved_key = str(row.value or "").strip() if row else ""
        if saved_key and resolve_voice(saved_key, db).get("type") != "missing_profile":
            return saved_key
        return fallback
    except Exception:
        return fallback
    finally:
        if close_db:
            db.close()


def save_default_video_voice(db, voice_key: str) -> str:
    """Persist the voice chosen in the Voice Studio video-default control."""
    key = (voice_key or "").strip()
    if not key:
        raise ValueError("Chưa chọn giọng lời bình cho video")
    resolved = resolve_voice(key, db)
    if resolved.get("type") == "missing_profile":
        raise ValueError(resolved.get("error") or "Không tìm thấy hồ sơ giọng")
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
    global _engine_loading
    if _engine_loaded or _engine_loading:
        return
    _engine_loading = True

    async def _warm():
        global _engine_loading
        try:
            await asyncio.to_thread(_load_engine)
        except Exception as e:
            logger.warning(f"Không thể load engine VieNeu-TTS: {e}")
        finally:
            _engine_loading = False

    asyncio.create_task(_warm())


def _load_engine() -> None:
    global _engine_instance, _engine_loaded, _engine_error, _engine_load_seconds
    if not vieneu_installed():
        _engine_loaded = False
        _engine_error = "Gói VieNeu chưa được cài đặt."
        return
    t0 = time.monotonic()
    try:
        from vieneu import Vieneu
        mode = getattr(settings, "VOICE_ENGINE_MODE", "v3turbo")
        precision = getattr(settings, "VOICE_ENGINE_PRECISION", "fp32")
        inst = Vieneu(mode=mode, precision=precision, local_files_only=True)
        _engine_instance = inst
        _engine_load_seconds = round(time.monotonic() - t0, 2)
        if not getattr(inst, "weights_available", lambda: False)():
            _engine_loaded = False
            _engine_error = "Chưa tải mô hình VieNeu ONNX về máy; đang dùng Edge-TTS."
            return
        # Check whether standalone inference is actually runnable (never mark loaded=True if infer() fails)
        try:
            inst.infer("Thử nghiệm", voice="Hải Đăng")
            _engine_loaded = True
            _engine_error = None
            logger.info("VieNeu-TTS engine loaded and verified in %.2fs.", _engine_load_seconds)
        except Exception as infer_exc:
            _engine_loaded = False
            _engine_error = f"VieNeu ONNX chưa sẵn sàng cho tổng hợp độc lập ({infer_exc}); dùng Edge-TTS."
            logger.warning("VieNeu-TTS weights present but standalone infer unavailable: %s", infer_exc)
    except Exception as exc:
        _engine_loaded = False
        _engine_error = str(exc)
        logger.warning(f"VieNeu-TTS load error: {exc}")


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
    vk = (voice_key or "").strip()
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


async def _synthesize_edge_audio(text: str, edge_voice: str, output_path: Path, speed: float = 1.0) -> bool:
    import edge_tts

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
        for idx, chunk in enumerate(chunks):
            c_file = tmp_root / f"chunk_{idx:03d}.mp3"
            c_timeout = max(25.0, len(chunk.split()) / 1.5 + 15.0)
            last_exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    comm = edge_tts.Communicate(chunk, edge_voice, rate=rate_str)
                    await asyncio.wait_for(comm.save(str(c_file)), timeout=c_timeout)
                    if c_file.is_file() and c_file.stat().st_size > 0:
                        last_exc = None
                        break
                    last_exc = RuntimeError(f"Edge TTS chunk {idx} produced empty file")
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

        if len(chunk_files) == 1 and not want_wav:
            shutil.copyfile(str(chunk_files[0]), str(output_path))
        elif len(chunk_files) == 1 and want_wav:
            res = proc_run(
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
                res = proc_run(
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
                res = proc_run(
                    [
                        FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
                        "-i", str(concat_list),
                        "-c", "copy",
                        str(output_path),
                    ],
                    timeout=90.0,
                )
                if res.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
                    res2 = proc_run(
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

    ok, _dur, reason = _verify_audio_file(output_path)
    if not ok:
        logger.warning(f"Edge TTS audio verification failed ({edge_voice}): {reason}")
        return False
    return True


def _synthesize_vieneu_blocking(
    text: str,
    preset_name: str,
    ref_audio: Optional[str],
    output_path: Path,
    speed: float = 1.0,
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
    for chunk in chunks:
        wav = engine.infer(chunk, voice=preset_name, ref_audio=ref_audio, speed=speed)
        arr = np.asarray(wav, dtype=np.float32)
        if arr.size == 0 or float(np.max(np.abs(arr))) <= 1e-4:
            raise RuntimeError("VieNeu returned empty or silent waveform")
        wav_parts.append(arr.reshape(-1))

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
    return True


async def synthesize_to_file(
    text: str,
    voice_key: str,
    output_path: Path,
    speed: float = 1.0,
    expressiveness: float = 0.8,
) -> bool:
    if not (text or "").strip():
        logger.warning("synthesize_to_file called with empty text; rejecting.")
        return False

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    speed = _clamp_speed(speed)
    res = resolve_voice(voice_key)

    if res["type"] == "missing_profile":
        logger.error(res.get("error") or f"Missing voice profile: {voice_key}")
        return False

    success = False
    if res["type"] == "edge":
        try:
            success = await _synthesize_edge_audio(text, res["key"], output_path, speed=speed)
        except Exception as e:
            logger.warning(f"Edge TTS synthesis failed for {voice_key}: {e}")
            success = False
    elif res["type"] in ("vieneu", "profile"):
        if vieneu_installed():
            try:
                success = await asyncio.to_thread(
                    _synthesize_vieneu_blocking,
                    text,
                    res.get("preset_name") or res.get("preset") or "Hải Đăng",
                    res.get("ref_audio"),
                    output_path,
                    speed,
                )
            except Exception as e:
                logger.warning(f"VieNeu TTS unavailable/failed ({voice_key}): {e}; routing to Edge-TTS fallback.")
                success = False
        if not success:
            fallback_edge = res.get("fallback_edge") or _edge_voice_for_gender(res.get("gender"))
            try:
                success = await _synthesize_edge_audio(text, fallback_edge, output_path, speed=speed)
            except Exception as e:
                logger.warning(f"Edge TTS fallback failed for {voice_key} -> {fallback_edge}: {e}")
                success = False

    if not success:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        return False

    verified, _dur, reason = _verify_audio_file(output_path)
    if not verified:
        logger.error(f"Audio verification failed for {voice_key} -> {output_path}: {reason}")
        try:
            if output_path.exists():
                output_path.unlink()
        except OSError:
            pass
        return False
    return True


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
    res = resolve_voice(voice_key, db)
    clamped_speed = _clamp_speed(speed)
    try:
        clamped_expr = max(0.2, min(1.5, float(expressiveness if expressiveness is not None else 0.8)))
    except (TypeError, ValueError):
        clamped_expr = 0.8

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
    task = spawn(_run_job(job.id))
    if task and hasattr(task, "add_done_callback"):
        _job_tasks[job.id] = task
        task.add_done_callback(lambda _: _job_tasks.pop(job.id, None))
    return job


async def _run_job(job_id: int) -> None:
    db = SessionLocal()
    t0 = time.monotonic()
    try:
        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if not job:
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
        )

        elapsed = round(time.monotonic() - t0, 2)
        ok_audio, dur, reason = _verify_audio_file(out_file) if success else (False, 0.0, "Synthesis returned False")

        job = db.query(VoiceJob).filter_by(id=job_id).first()
        if job:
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
    except Exception as e:
        logger.error(f"Error running voice job {job_id}: {e}")
        j = db.query(VoiceJob).filter_by(id=job_id).first()
        if j:
            j.status = "failed"
            j.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            j.error_message = str(e)
            db.commit()
    finally:
        _job_progress.pop(job_id, None)
        _job_stages.pop(job_id, None)
        db.close()


def cancel_job(db, job_id: int) -> bool:
    task = _job_tasks.get(job_id)
    if task and not task.done():
        task.cancel()
    job = db.query(VoiceJob).filter_by(id=job_id).first()
    if job and job.status in ("pending", "processing", "queued", "running"):
        job.status = "cancelled"
        job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        return True
    return False


def recover_stale_jobs(db) -> None:
    stale = db.query(VoiceJob).filter(VoiceJob.status.in_(["pending", "processing", "queued", "running"])).all()
    for j in stale:
        j.status = "failed"
        j.error_message = "Tiến trình bị gián đoạn do khởi động lại hệ thống"
    db.commit()


async def render_preview(
    voice_key: str,
    text: str,
    speed: float = 1.0,
    expressiveness: float = 0.8,
) -> Optional[Path]:
    snippet = (text or "").strip()[:240]
    if not snippet:
        return None
    speed = _clamp_speed(speed)
    h = hashlib.sha256(f"{voice_key}:{speed:.2f}:{expressiveness:.2f}:{snippet}".encode("utf-8")).hexdigest()[:16]
    prev_file = _voices_dir() / f"preview_{h}.mp3"
    if prev_file.exists():
        ok, _dur, _reason = _verify_audio_file(prev_file)
        if ok:
            return prev_file
    ok = await synthesize_to_file(snippet, voice_key, prev_file, speed=speed, expressiveness=expressiveness)
    if ok:
        verified, _dur, _reason = _verify_audio_file(prev_file)
        if verified:
            return prev_file
    return None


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
) -> VoiceProfile:
    vdir = _voices_dir()
    safe_base = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename or "sample.wav").name) or "sample.wav"
    audio_path = vdir / f"profile_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{safe_base}"
    with open(audio_path, "wb") as f:
        f.write(ref_audio_bytes)

    ref_seconds = round(_probe_audio_duration(audio_path), 2)
    norm_gender = (gender or "female").strip().lower()
    if norm_gender not in ("male", "female", ""):
        norm_gender = "female"

    p = VoiceProfile(
        speaker_name=(speaker_name or name).strip(),
        gender=norm_gender or "female",
        reference_path=str(audio_path),
        reference_seconds=ref_seconds,
        consent_note=consent_note,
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
) -> Optional[VoiceProfile]:
    p = db.query(VoiceProfile).filter_by(id=profile_id).first()
    if not p:
        return None
    p.name = name
    p.is_shared = is_shared
    if gender is not None and gender.strip().lower() in ("male", "female", ""):
        p.gender = gender.strip().lower() or "female"
    db.commit()
    db.refresh(p)
    return p


def profile_dict(p: VoiceProfile) -> Dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "speaker_name": p.speaker_name,
        "gender": p.gender,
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
    pct = _job_progress.get(j.id, j.progress or (100 if j.status == "done" else 0))
    stage = _job_stages.get(j.id) or (
        "Hoàn tất" if j.status == "done" else (
            "Thất bại" if j.status == "failed" else (
                "Đã hủy" if j.status == "cancelled" else "Đang tổng hợp"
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
    """Recover any orphaned voice jobs in 'pending'/'queued'/'processing'/'running' status after system restart."""
    from app.services.tasks import spawn

    db = SessionLocal()
    recovered = 0
    try:
        orphaned = db.query(VoiceJob).filter(VoiceJob.status.in_(["pending", "processing", "queued", "running"])).all()
        for j in orphaned:
            j.status = "queued"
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
