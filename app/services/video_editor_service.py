import os
import re
import shutil
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
from PIL import Image, ImageDraw, ImageFont

from app.config import settings
from app.services import proc, video_languages
from app.services.video_remixer import get_media_duration_seconds, generate_srt_subtitles

logger = logging.getLogger("ak_news.video_editor")

FRAME_SIZES = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
    "3:4": (1080, 1440),
    "4:3": (1440, 1080),
    "9:16_4k": (2160, 3840),
    "16:9_4k": (3840, 2160),
    "1:1_2k": (2160, 2160),
    "21:9": (2560, 1080)
}

THEME_COLORS = {
    "red": {
        "header_bg": (220, 38, 38, 255),
        "header_text": (255, 255, 255, 255),
        "source_text": (254, 202, 202, 255),
        "card_bg": (255, 255, 255, 245),
        "card_border": (239, 68, 68, 255),
        "tag_text": (185, 28, 28, 255),
        "footer_bg": (17, 24, 39, 230),
        "footer_text": (255, 255, 255, 255)
    },
    "blue": {
        "header_bg": (37, 99, 235, 255),
        "header_text": (255, 255, 255, 255),
        "source_text": (191, 219, 254, 255),
        "card_bg": (255, 255, 255, 245),
        "card_border": (59, 130, 246, 255),
        "tag_text": (29, 78, 216, 255),
        "footer_bg": (17, 24, 39, 230),
        "footer_text": (255, 255, 255, 255)
    },
    "gold": {
        "header_bg": (217, 119, 6, 255),
        "header_text": (255, 255, 255, 255),
        "source_text": (253, 230, 138, 255),
        "card_bg": (255, 255, 255, 245),
        "card_border": (245, 158, 11, 255),
        "tag_text": (180, 83, 9, 255),
        "footer_bg": (17, 24, 39, 230),
        "footer_text": (255, 255, 255, 255)
    },
    "dark": {
        "header_bg": (31, 41, 55, 255),
        "header_text": (255, 255, 255, 255),
        "source_text": (156, 163, 175, 255),
        "card_bg": (17, 24, 39, 245),
        "card_border": (75, 85, 99, 255),
        "tag_text": (229, 231, 235, 255),
        "footer_bg": (0, 0, 0, 230),
        "footer_text": (255, 255, 255, 255)
    }
}


@dataclass
class OverlayLayer:
    png: str
    start: float
    end: float
    width: int
    height: int


def _get_font(size: int) -> ImageFont.ImageFont:
    try:
        font_path = settings.app_dir / "web" / "static" / "fonts" / "InterVariable.woff2"
        return ImageFont.truetype(str(font_path), size)
    except Exception:
        return ImageFont.load_default()


def create_editor_overlay_graphic(
    width: int,
    height: int,
    header_text: str = "BẢN TIN NÓNG 24H",
    headline_text: str = "",
    source_text: str = "",
    footer_text: str = "iNew • THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI",
    theme: str = "red",
    output_png: Optional[Path] = None,
    language: str = "vi"
) -> Path:
    colors = THEME_COLORS.get(theme, THEME_COLORS["red"])
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Header bar
    header_h = int(height * 0.08)
    draw.rectangle([(0, 0), (width, header_h)], fill=colors["header_bg"])
    h_font = _get_font(int(header_h * 0.45))
    draw.text((width // 2, header_h // 2), header_text.upper(), font=h_font, fill=colors["header_text"], anchor="mm")

    # Footer bar
    footer_h = int(height * 0.06)
    draw.rectangle([(0, height - footer_h), (width, height)], fill=colors["footer_bg"])
    f_font = _get_font(int(footer_h * 0.4))
    draw.text((width // 2, height - footer_h // 2), footer_text, font=f_font, fill=colors["footer_text"], anchor="mm")

    out = output_png or (settings.data_dir / "temp_overlay.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    return out


def render_custom_edited_video(spec: dict) -> Path:
    out_dir = settings.final_outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    post_id = spec.get("post_id", 0)
    out_path = Path(spec.get("output_path")) if spec.get("output_path") else (out_dir / f"custom_{post_id}.mp4")

    aspect = spec.get("aspect_ratio", "9:16")
    w, h = FRAME_SIZES.get(aspect, (1080, 1920))
    overlay_png = create_editor_overlay_graphic(
        width=w,
        height=h,
        header_text=spec.get("header_text", "BẢN TIN NÓNG 24H"),
        headline_text=spec.get("headline_text", ""),
        source_text=spec.get("source_text", "iNew"),
        footer_text=spec.get("footer_text", "iNew • THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI"),
        theme=spec.get("theme", "red")
    )

    source_media = spec.get("source_media") or []
    scene_timeline = spec.get("scene_timeline") or []
    audio_path = spec.get("voiceover_audio")

    custom_layers = spec.get("layers") or []
    base_overlay = {"png": str(overlay_png), "start": 0.0, "end": 999.0, "width": w, "height": h, "x": 0, "y": 0}
    combined_layers = [base_overlay] + [l for l in custom_layers if isinstance(l, dict)]

    return render_layered_video(
        source_media=source_media,
        voiceover_audio=audio_path,
        output_mp4=out_path,
        aspect_ratio=aspect,
        layers=combined_layers,
        scene_timeline=scene_timeline,
        voice_volume=spec.get("voice_volume", 1.0),
        original_volume=spec.get("original_volume", 0.0),
    )


def render_layered_video(
    source_media: List[str],
    voiceover_audio: Optional[str],
    output_mp4: Path,
    aspect_ratio: str = "9:16",
    framing: str = "blur",
    layers: Optional[List[Dict[str, Any]]] = None,
    start_time: float = 0.0,
    end_time: Optional[float] = None,
    voice_volume: float = 1.0,
    original_volume: float = 0.3,
    subtitle_text: Optional[str] = None,
    out_dir: Optional[Path] = None,
    scene_timeline: Optional[List[Dict[str, Any]]] = None
) -> Path:
    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    w, h = FRAME_SIZES.get(aspect_ratio, (1080, 1920))

    # Base media or fallback graphic
    scene_timeline = [
        scene for scene in (scene_timeline or [])
        if isinstance(scene, dict)
        and scene.get("path")
        and os.path.isfile(str(scene.get("path")))
        and float(scene.get("end", 0) or 0) > float(scene.get("start", 0) or 0)
    ]
    base_input = None
    if source_media:
        for m in source_media:
            if m and os.path.exists(m):
                base_input = str(m)
                break

    if source_media and not any(m and os.path.exists(m) for m in source_media):
        raise FileNotFoundError("Không tìm thấy tệp source media nào tồn tại")
    if not base_input:
        base_input = str(create_editor_overlay_graphic(w, h))

    is_video_input = any(base_input.lower().endswith(ext) for ext in [".mp4", ".mov", ".avi", ".mkv", ".webm"])

    cmd = [proc.FFMPEG_BIN, "-y"]
    filter_parts: List[str] = []
    if scene_timeline:
        for scene in scene_timeline:
            scene_duration = float(scene["end"]) - float(scene.get("start", 0))
            cmd.extend(["-loop", "1", "-framerate", "30", "-t", f"{scene_duration:.3f}", "-i", str(scene["path"])])
        scene_labels = []
        for idx in range(len(scene_timeline)):
            label = f"scene{idx}"
            filter_parts.append(
                f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},setsar=1,fps=30,format=yuv420p[{label}]"
            )
            scene_labels.append(f"[{label}]")
        current_video = "base"
        filter_parts.append(f"{''.join(scene_labels)}concat=n={len(scene_labels)}:v=1:a=0[{current_video}]")
        video_input_count = len(scene_timeline)
        duration_limit = max(float(scene["end"]) for scene in scene_timeline)
        has_video = True
    else:
        loop_flag = ["-stream_loop", "-1"] if is_video_input else ["-loop", "1"]
        cmd.extend([*loop_flag, "-i", base_input])
        filter_parts.append(
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[base]"
        )
        current_video = "base"
        video_input_count = 1
        duration_limit = None
        has_video = True

    usable_layers = [
        lay for lay in (layers or [])
        if isinstance(lay, dict) and lay.get("png") and os.path.isfile(str(lay["png"]))
    ]
    for idx, lay in enumerate(usable_layers):
        input_idx = video_input_count + idx
        cmd.extend(["-loop", "1", "-framerate", "30", "-i", str(lay["png"])])
        start = max(0.0, float(lay.get("start", 0) or 0))
        end = float(lay.get("end")) if lay.get("end") is not None else (duration_limit or 999999.0)
        end = max(start, end)
        label = f"layer{idx}"
        x, y = int(lay.get("x", 0)), int(lay.get("y", 0))
        enable = f"between(t,{start:.3f},{end:.3f})"
        filter_parts.append(
            f"[{current_video}][{input_idx}:v]overlay=x={x}:y={y}:"
            f"eof_action=pass:shortest=0:enable='{enable}'[{label}]"
        )
        current_video = label

    audio_input_idx = video_input_count + len(usable_layers)
    has_audio = bool(voiceover_audio and os.path.isfile(str(voiceover_audio)))
    if has_audio:
        cmd.extend(["-i", str(voiceover_audio)])
    if has_audio:
        filter_parts.append(
            f"[{audio_input_idx}:a]volume={max(0.0, float(voice_volume)):.3f},"
            f"aresample=async=1:first_pts=0[aout]"
        )
    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", f"[{current_video}]"])
    if has_audio:
        cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-tune", "stillimage" if not is_video_input else "film"])
    if duration_limit:
        cmd.extend(["-t", f"{duration_limit:.3f}"])
    elif has_audio:
        cmd.append("-shortest")
    else:
        cmd.extend(["-t", "5"])
    cmd.append(str(output_mp4))

    try:
        proc.run(cmd)
    except Exception as e:
        logger.warning(f"render_layered_video error: {e}")
        if not output_mp4.exists():
            raise RuntimeError(f"FFmpeg failed to render {output_mp4}") from e

    return output_mp4
