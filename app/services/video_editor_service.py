import logging
import tempfile
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Any
from PIL import Image, ImageDraw, ImageFont

from app.config import settings
from app.services import proc
from app.services.video_remixer import parse_srt_subtitles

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
    for name in ("BeVietnamPro-Bold.ttf", "InterVariable.woff2"):
        try:
            return ImageFont.truetype(str(settings.app_dir / "web" / "static" / "fonts" / name), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _draw_fitted_text(draw, text, box, fill, max_size):
    """Measure the rendered glyphs, wrap words, and shrink inside the safe box."""
    if not text or not str(text).strip():
        return
    left, top, right, bottom = box
    width, height = right-left, bottom-top
    for size in range(max(8, int(max_size)), 7, -1):
        font = _get_font(size)
        lines = []
        for paragraph in str(text).splitlines():
            line = ""
            for word in paragraph.split():
                # A long URL/name must also fit; split it at glyph boundaries.
                pieces = []
                piece = ""
                for char in word:
                    if piece and draw.textlength(piece+char, font=font) > width:
                        pieces.append(piece)
                        piece = ""
                    piece += char
                pieces.append(piece)
                for part in pieces:
                    candidate = (line+" "+part).strip()
                    if line and draw.textlength(candidate, font=font) > width:
                        lines.append(line)
                        line = part
                    else:
                        line = candidate
            lines.append(line)
        wrapped = "\n".join(lines)
        spacing = max(2, size // 6)
        bounds = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=spacing, align="center")
        if bounds[2]-bounds[0] <= width and bounds[3]-bounds[1] <= height:
            draw.multiline_text(((left+right)/2-(bounds[2]+bounds[0])/2,
                                 (top+bottom)/2-(bounds[3]+bounds[1])/2),
                                wrapped, font=font, fill=fill, spacing=spacing, align="center")
            return
    raise ValueError("Văn bản quá dài để vừa khung hình; hãy rút ngắn tiêu đề hoặc dòng chữ")


def resolve_render_window(duration, start_time=0.0, end_time=None):
    """Validate an absolute source interval without silently clamping the user's trim."""
    duration = float(duration)
    start = float(start_time if start_time is not None else 0.0)
    end = float(end_time) if end_time is not None else duration
    if not all(math.isfinite(v) for v in (duration, start, end)) or duration <= 0:
        raise ValueError("Thời lượng và khoảng cắt phải là số hữu hạn hợp lệ")
    if start < 0 or end <= start:
        raise ValueError("Khoảng cắt không hợp lệ: thời điểm kết thúc phải lớn hơn bắt đầu, bắt đầu không âm")
    if start >= duration or end > duration + 0.001:
        raise ValueError(f"Khoảng cắt {start:g}–{end:g}s vượt thời lượng nguồn {duration:.3f}s")
    return start, min(end, duration)


def trim_subtitles_srt(text, start_time, end_time):
    """Clip absolute SRT cues to the selected source range and reset them to zero."""
    if not text or not str(text).strip():
        return ""
    cues = parse_srt_subtitles(str(text).replace("\r\n", "\n"))
    if not cues:
        raise ValueError("Phụ đề không có mốc thời gian SRT hợp lệ")

    def stamp(value):
        seconds, ms = divmod(max(0, round(value * 1000)), 1000)
        minutes, sec = divmod(seconds, 60)
        hour, minute = divmod(minutes, 60)
        return f"{hour:02d}:{minute:02d}:{sec:02d},{ms:03d}"

    result = []
    for cue in cues:
        a, b = max(float(start_time), cue["start"]), min(float(end_time), cue["end"])
        if b > a:
            result.append(f"{len(result)+1}\n{stamp(a-start_time)} --> {stamp(b-start_time)}\n{cue['text']}\n")
    return "\n".join(result)


def _verify_render(path, expected_duration, expect_audio):
    data = proc.probe_media(path)
    duration = float((data.get("format") or {}).get("duration") or 0)
    kinds = {stream.get("codec_type") for stream in data.get("streams", [])}
    if not math.isfinite(duration) or abs(duration-expected_duration) > 0.2 or "video" not in kinds:
        raise RuntimeError(f"Video sai thời lượng: yêu cầu {expected_duration:.3f}s, thực tế {duration:.3f}s")
    if expect_audio and "audio" not in kinds:
        raise RuntimeError("Video thiếu âm thanh được yêu cầu")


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
    margin = max(12, int(width * 0.04))
    _draw_fitted_text(draw, header_text.upper(), (margin, header_h*.08, width-margin, header_h*.92),
                      colors["header_text"], header_h*.45)

    if headline_text and headline_text.strip():
        card_top, card_bottom = int(height*.71), int(height*.89)
        draw.rounded_rectangle((margin, card_top, width-margin, card_bottom), radius=max(8, width//60),
                               fill=colors["card_bg"], outline=colors["card_border"], width=max(2, width//250))
        _draw_fitted_text(draw, headline_text, (margin*1.5, card_top+height*.012,
                                               width-margin*1.5, card_bottom-height*.012),
                          colors["tag_text"], min(width*.06, height*.04))
    if source_text and source_text.strip():
        _draw_fitted_text(draw, source_text, (margin, height*.65, width-margin, height*.70),
                          colors["source_text"], height*.021)

    # Footer bar
    footer_h = int(height * 0.06)
    draw.rectangle([(0, height - footer_h), (width, height)], fill=colors["footer_bg"])
    _draw_fitted_text(draw, footer_text, (margin, height-footer_h*.9, width-margin, height-footer_h*.1),
                      colors["footer_text"], footer_h*.4)

    out = output_png or (settings.data_dir / "temp_overlay.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    return out


def render_custom_edited_video(spec: dict) -> Path:
    out_dir = settings.final_outputs_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    post_id = spec.get("post_id", 0)
    out_path = Path(spec.get("output_path")) if spec.get("output_path") else (out_dir / f"custom_{post_id}.mp4")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    aspect = spec.get("aspect_ratio", "9:16")
    w, h = FRAME_SIZES.get(aspect, (1080, 1920))
    overlay_png = create_editor_overlay_graphic(
        width=w,
        height=h,
        header_text=spec.get("header_text", "BẢN TIN NÓNG 24H"),
        headline_text=spec.get("headline_text", ""),
        source_text=spec.get("source_text", "iNew"),
        footer_text=spec.get("footer_text", "iNew • THEO DÕI ĐỂ KHÔNG BỎ LỠ TIN MỚI"),
        theme=spec.get("theme", "red"),
        output_png=out_path.with_suffix(".overlay.png"),
    )

    source_media = spec.get("source_media") or []
    scene_timeline = spec.get("scene_timeline") or []
    audio_path = spec.get("voiceover_audio")

    custom_layers = spec.get("layers") or []
    base_overlay = {"png": str(overlay_png), "start": 0.0, "end": None, "width": w, "height": h, "x": 0, "y": 0}
    # A Studio canvas is the complete design; adding a default news banner changes it.
    combined_layers = ([base_overlay] if spec.get("layers") is None else []) + [l for l in custom_layers if isinstance(l, dict)]
    if spec.get("studio_canvas"):
        bg_source = spec.get("background_source")
        if bg_source == "post" and spec.get("post_background_media"):
            source_media = spec["post_background_media"]
        elif bg_source == "post" and spec.get("scene_timeline"):
            source_media = []
        elif bg_source == "asset" and source_media:
            pass  # Preserve the selected saved background asset as the Studio base.
        else:
            backdrop = out_path.with_suffix(".background.png")
            Image.new("RGB", (w, h), spec.get("background_color") or "#0F172A").save(backdrop)
            source_media = [str(backdrop)]
        scene_timeline = []  # The actual exported image layers already carry their SRT time ranges.
        if bg_source == "post" and spec.get("scene_timeline"):
            scene_timeline = spec["scene_timeline"]
        if len(combined_layers) > 48 and audio_path:
            return render_canvas_in_segments(source_media, audio_path, out_path, aspect, combined_layers,
                                             spec.get("voice_volume", 1.0), spec.get("framing", "cover"),
                                             scene_timeline, start_time=spec.get("start_time", 0.0),
                                             end_time=spec.get("end_time"),
                                             original_volume=spec.get("original_volume", 0.0),
                                             subtitle_text=spec.get("subtitles_srt") or spec.get("subtitle_text"))

    return render_layered_video(
        source_media=source_media,
        voiceover_audio=audio_path,
        output_mp4=out_path,
        aspect_ratio=aspect,
        layers=combined_layers,
        scene_timeline=scene_timeline,
        framing=spec.get("framing", "cover"),
        voice_volume=spec.get("voice_volume", 1.0),
        original_volume=spec.get("original_volume", 0.0),
        start_time=spec.get("start_time", 0.0),
        end_time=spec.get("end_time"),
        subtitle_text=spec.get("subtitles_srt") or spec.get("subtitle_text"),
    )


def render_canvas_in_segments(source_media, audio_path, output_path, aspect, layers, voice_volume=1.0,
                              framing="cover", scene_timeline=None, start_time=0.0, end_time=None,
                              original_volume=0.0, subtitle_text=None):
    """Render bounded absolute timeline windows and mux narration at its selected offset."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    audio_data = proc.probe_media(audio_path)
    duration = float((audio_data.get("format") or {}).get("duration") or 0)
    window_start, window_end = resolve_render_window(duration, start_time, end_time)
    cuts = [window_start]
    while cuts[-1] < window_end:
        start = cuts[-1]
        end = min(window_end, start + 30)
        starts = sorted({float(l.get("start", 0) or 0) for l in layers
                         if start < float(l.get("start", 0) or 0) < end})
        if len(starts) > 24:
            # All internal cuts share the selected start's frame grid, avoiding
            # cumulative frame rounding when the requested start is fractional.
            end = min(end, window_start + math.ceil((starts[24]-window_start)*30)/30)
        if end <= start:
            raise ValueError("Timeline Studio không tiến triển; hãy kiểm tra mốc thời gian của lớp")
        cuts.append(end)
    with tempfile.TemporaryDirectory(prefix="inew_studio_segments_", dir=output_path.parent) as temp:
        folder = Path(temp)
        segments = []
        for idx, (start, end) in enumerate(zip(cuts, cuts[1:])):
            # Keep source timestamps intact. The core applies exactly one offset to
            # backgrounds, video seeking, design layers, and subtitle cues.
            active = [layer for layer in layers
                      if float(layer.get("start", 0) or 0) < end
                      and (float(layer["end"]) if layer.get("end") is not None else duration) > start]
            segment = folder / f"part_{idx:04d}.mp4"
            render_layered_video(source_media, None, segment, aspect_ratio=aspect, framing=framing,
                                 layers=active, scene_timeline=scene_timeline,
                                 duration_seconds=duration, start_time=start, end_time=end,
                                 original_volume=original_volume, subtitle_text=subtitle_text)
            segments.append(segment)
        listing = folder / "segments.txt"
        listing.write_text("\n".join(f"file '{p.as_posix()}'" for p in segments), encoding="utf-8")
        # Background audio, when present, has already been cut together with each
        # picture segment. Narration is cut once to avoid AAC delay at every join.
        segment_probe = proc.probe_media(segments[0])
        background_audio = any(s.get("codec_type") == "audio" for s in segment_probe.get("streams", []))
        cmd = [proc.FFMPEG_BIN, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
               "-ss", f"{window_start:.6f}", "-i", str(audio_path), "-map", "0:v", "-c:v", "copy"]
        voice = f"[1:a]atrim=duration={window_end-window_start:.6f},asetpts=PTS-STARTPTS,volume={max(0.0,float(voice_volume)):.3f}[voice]"
        if background_audio:
            cmd.extend(["-filter_complex", voice+";[0:a][voice]amix=inputs=2:duration=longest:normalize=0[aout]",
                        "-map", "[aout]"])
        else:
            cmd.extend(["-filter_complex", voice, "-map", "[voice]"])
        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-t", f"{window_end-window_start:.6f}", str(output_path)])
        result = proc.run(cmd, timeout=max(180.0, min(3600.0, (window_end - window_start) * 12.0 + 60.0)))
        if result.returncode:
            raise RuntimeError(f"Không ghép được timeline Studio: {result.stderr[-1800:]}")
    _verify_render(output_path, window_end-window_start, True)
    return output_path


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
    scene_timeline: Optional[List[Dict[str, Any]]] = None,
    duration_seconds: Optional[float] = None,
) -> Path:
    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    w, h = FRAME_SIZES.get(aspect_ratio, (1080, 1920))
    if isinstance(framing, dict):
        fit_mode = framing.get("fit", "cover")
        bg_scale = max(0.2, min(3.0, float(framing.get("scale", 1) or 1)))
        dx, dy = int(framing.get("dx", 0) or 0), int(framing.get("dy", 0) or 0)
    else:
        fit_mode, bg_scale, dx, dy = framing, 1.0, 0, 0

    scenes = []
    for scene in scene_timeline or []:
        if not isinstance(scene, dict) or not scene.get("path"):
            raise ValueError("Ảnh phân cảnh thiếu đường dẫn")
        if not Path(scene["path"]).is_file():
            raise FileNotFoundError(f"Không tìm thấy ảnh phân cảnh: {Path(scene['path']).name}")
        a, b = float(scene.get("start", 0) or 0), float(scene.get("end", 0) or 0)
        if not math.isfinite(a) or not math.isfinite(b) or a < 0 or b <= a:
            raise ValueError("Khoảng thời gian ảnh phân cảnh không hợp lệ")
        scenes.append({**scene, "start": a, "end": b})
    base_input = next((str(m) for m in source_media or [] if m and Path(m).is_file()), None)
    if source_media and not base_input:
        raise FileNotFoundError("Không tìm thấy tệp source media nào tồn tại")
    if not base_input:
        base_input = str(create_editor_overlay_graphic(w, h, header_text="", footer_text="",
                                                       output_png=output_mp4.with_suffix(".base.png")))
    video_extensions = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}
    is_video_input = Path(base_input).suffix.lower() in video_extensions
    base_data = proc.probe_media(base_input) if is_video_input else {}
    if voiceover_audio and not Path(voiceover_audio).is_file():
        raise FileNotFoundError("Không tìm thấy tệp giọng đọc đã chọn")
    voice_data = proc.probe_media(voiceover_audio) if voiceover_audio else {}
    has_audio = bool(voiceover_audio)
    if has_audio and not any(s.get("codec_type") == "audio" for s in voice_data.get("streams", [])):
        raise ValueError("Tệp giọng đọc không có luồng âm thanh")
    # duration_seconds supplies the full timeline length to bounded Studio parts.
    # Without an explicit interval preserve the existing scene/audio/5s behavior.
    if duration_seconds is not None:
        duration = float(duration_seconds)
    elif scenes:
        duration = max(s["end"] for s in scenes)
    elif has_audio:
        duration = float((voice_data.get("format") or {}).get("duration") or 0)
    elif is_video_input and (float(start_time or 0) != 0 or end_time is not None):
        duration = float((base_data.get("format") or {}).get("duration") or 0)
    elif not is_video_input and end_time is not None:
        # A still image has no intrinsic end; the explicitly requested endpoint
        # defines its timeline instead of the default five-second photo preview.
        duration = float(end_time)
    else:
        duration = 5.0
    window_start, window_end = resolve_render_window(duration, start_time, end_time)
    output_duration = window_end-window_start
    if has_audio and (float(start_time or 0) != 0 or end_time is not None):
        voice_duration = float((voice_data.get("format") or {}).get("duration") or 0)
        resolve_render_window(voice_duration, window_start, window_end)

    cmd = [proc.FFMPEG_BIN, "-y", "-filter_complex_threads", "2"]
    filters = []
    input_count = 0

    def add_media(path, offset=0.0):
        nonlocal input_count
        idx = input_count
        input_count += 1
        if Path(path).suffix.lower() in video_extensions:
            cmd.extend(["-stream_loop", "-1", "-ss", f"{offset:.6f}"])
        else:
            cmd.extend(["-loop", "1", "-framerate", "30"])
        cmd.extend(["-t", f"{output_duration:.6f}", "-i", str(path)])
        return idx

    add_media(base_input, window_start)
    if fit_mode == "cover" or bg_scale > 1:
        base_filter = (f"scale={w * bg_scale:.0f}:{h * bg_scale:.0f}:force_original_aspect_ratio="
                       f"{'increase' if fit_mode == 'cover' else 'decrease'},"
                       f"crop={w}:{h}:(in_w-{w})/2-{dx}:(in_h-{h})/2-{dy}")
    else:
        base_filter = (f"scale={w * bg_scale:.0f}:{h * bg_scale:.0f}:force_original_aspect_ratio=decrease,"
                       f"pad={w}:{h}:(ow-iw)/2+{dx}:(oh-ih)/2+{dy}")
    filters.append(f"[0:v]{base_filter},setsar=1,fps=30,setpts=PTS-STARTPTS,format=yuv420p[base]")
    current_video = "base"
    # Use actual timeline timestamps instead of concatenating away gaps. The base
    # remains visible in gaps and later scene entries win deliberate overlaps.
    for n, scene in enumerate(scenes):
        a, b = max(window_start, scene["start"]), min(window_end, scene["end"])
        if b <= a:
            continue
        idx = add_media(scene["path"], max(0.0, window_start-scene["start"]))
        source_label, label = f"scene_source{n}", f"scene{n}"
        filters.append(f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                       f"setsar=1,fps=30,setpts=PTS-STARTPTS+{a-window_start:.6f}/TB[{source_label}]")
        filters.append(f"[{current_video}][{source_label}]overlay=eof_action=pass:shortest=0:"
                       f"enable='gte(t,{a-window_start:.6f})*lt(t,{b-window_start:.6f})'[{label}]")
        current_video = label
    for n, layer in enumerate(layers or []):
        if not isinstance(layer, dict) or not layer.get("png"):
            raise ValueError("Lớp thiết kế thiếu ảnh")
        a = float(layer.get("start", 0) or 0)
        b = float(layer["end"]) if layer.get("end") is not None else duration
        if not math.isfinite(a) or not math.isfinite(b) or a < 0 or b <= a:
            raise ValueError("Khoảng thời gian lớp thiết kế không hợp lệ")
        a, b = max(a, window_start), min(b, window_end)
        if b <= a:
            continue
        if not Path(layer["png"]).is_file():
            raise FileNotFoundError(f"Không tìm thấy ảnh của lớp: {Path(layer['png']).name}")
        idx = add_media(layer["png"])
        label = f"layer{n}"
        filters.append(f"[{current_video}][{idx}:v]overlay=x={int(layer.get('x', 0))}:y={int(layer.get('y', 0))}:"
                       f"eof_action=pass:shortest=0:enable='gte(t,{a-window_start:.6f})*lt(t,{b-window_start:.6f})'[{label}]")
        current_video = label

    subtitle_file = None
    if subtitle_text and str(subtitle_text).strip():
        trimmed = trim_subtitles_srt(subtitle_text, window_start, window_end)
        if trimmed:
            handle = tempfile.NamedTemporaryFile(suffix=".srt", prefix="render_", dir=output_mp4.parent, delete=False)
            subtitle_file = Path(handle.name)
            handle.write(trimmed.encode("utf-8"))
            handle.close()
            escaped = subtitle_file.resolve().as_posix().replace(":", "\\:").replace("'", "\\'")
            fonts = (settings.app_dir / "web" / "static" / "fonts").resolve().as_posix().replace(":", "\\:").replace("'", "\\'")
            filters.append(f"[{current_video}]subtitles=filename='{escaped}':fontsdir='{fonts}'[subtitled]")
            current_video = "subtitled"

    audio_labels = []
    if is_video_input and float(original_volume) > 0 and any(s.get("codec_type") == "audio" for s in base_data.get("streams", [])):
        filters.append(f"[0:a]atrim=duration={output_duration:.6f},asetpts=PTS-STARTPTS,"
                       f"volume={max(0.0,float(original_volume)):.3f},apad=whole_dur={output_duration:.6f}[original]")
        audio_labels.append("[original]")
    if has_audio:
        idx = input_count
        cmd.extend(["-ss", f"{window_start:.6f}", "-i", str(voiceover_audio)])
        filters.append(f"[{idx}:a]atrim=duration={output_duration:.6f},asetpts=PTS-STARTPTS,"
                       f"volume={max(0.0,float(voice_volume)):.3f},aresample=async=1:first_pts=0[voice]")
        audio_labels.append("[voice]")
    if audio_labels:
        filters.append(f"{''.join(audio_labels)}amix=inputs={len(audio_labels)}:duration=longest:normalize=0[aout]")
    cmd.extend(["-filter_complex", ";".join(filters), "-map", f"[{current_video}]"])
    if audio_labels:
        cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-tune",
                "film" if is_video_input else "stillimage", "-t", f"{output_duration:.6f}", str(output_mp4)])
    try:
        result = proc.run(cmd, timeout=max(180.0, min(3600.0, output_duration * 12.0 + 60.0)))
        if result.returncode:
            raise RuntimeError(f"FFmpeg exited with {result.returncode}: {result.stderr[-1800:]}")
        _verify_render(output_mp4, output_duration, bool(audio_labels))
    except Exception as exc:
        logger.warning("render_layered_video error: %s", exc)
        raise RuntimeError(f"FFmpeg failed to render {output_mp4}: {exc}") from exc
    finally:
        if subtitle_file:
            subtitle_file.unlink(missing_ok=True)
    return output_mp4
