"""Local illustrated presenters animated from decoded speech energy.

The original native iNew exposes Pillow presenter drawing, PCM RMS analysis,
mouth/teeth, and frame rendering contracts. This is a readable reconstruction of
that behavior; the original numeric drawing constants were not recovered.
"""

import asyncio
import math
import struct
import tempfile
import threading
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageOps
from PIL.PngImagePlugin import PngInfo

from app.config import settings
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run_process_async


FPS = 20
MAX_SECONDS = 600
MAX_PIXELS = 1080 * 1920
PRESET_AVATARS = (
    {"id": "mc_thuhavtv", "name": "MC Thu Hà · minh họa", "gender": "female", "filename": "mc_thu_ha.png", "accent": "#e11d48"},
    {"id": "mc_tuanphong", "name": "MC Tuấn Phong · minh họa", "gender": "male", "filename": "mc_tuan_phong.png", "accent": "#2563eb"},
    {"id": "mc_lananh", "name": "MC Lan Anh · minh họa", "gender": "female", "filename": "mc_lan_anh.png", "accent": "#ec4899"},
    {"id": "mc_quanghuy", "name": "MC Quang Huy · minh họa", "gender": "male", "filename": "mc_quang_huy.png", "accent": "#d97706"},
)
_PRESET_LOCK = threading.Lock()
_ANIMATION_SLOT = threading.BoundedSemaphore(1)
# The source artwork uses a 540x960 canvas; all drawing coordinates scale from it.
MOUTH_BOX = (231, 411, 309, 451)


def _draw_preset(preset, destination: Path):
    image = Image.new("RGB", (540, 960), "#e8eef6")
    draw = ImageDraw.Draw(image)
    accent = preset["accent"]
    skin = "#e7b28d" if preset["gender"] == "female" else "#d5a07a"
    draw.rectangle((0, 690, 540, 960), fill="#d6dfed")
    draw.rounded_rectangle((28, 28, 512, 932), radius=26, outline=accent, width=7)
    if preset["gender"] == "female":
        draw.rounded_rectangle((127, 199, 413, 604), radius=122, fill="#302521")
    draw.rounded_rectangle((211, 438, 329, 594), radius=35, fill=skin)
    draw.polygon(((84, 920), (98, 651), (207, 546), (270, 594), (333, 546), (442, 651), (456, 920)), fill="#24364f")
    draw.polygon(((207, 546), (270, 594), (333, 546), (301, 733), (239, 733)), fill="#fafafa")
    draw.polygon(((253, 599), (287, 599), (296, 691), (270, 729), (244, 691)), fill=accent)
    draw.ellipse((147, 228, 393, 497), fill=skin, outline="#9b6d53", width=2)
    draw.pieslice((141, 192, 399, 376), 180, 355, fill="#302521")
    draw.arc((180, 315, 240, 347), 185, 345, fill="#473129", width=5)
    draw.arc((300, 315, 360, 347), 195, 355, fill="#473129", width=5)
    for x in (210, 330):
        draw.ellipse((x - 16, 345, x + 16, 358), fill="white")
        draw.ellipse((x - 6, 345, x + 6, 359), fill="#302521")
    draw.line(((270, 361), (259, 391), (278, 391)), fill="#b68060", width=3)
    draw.ellipse((231, 423, 309, 439), fill="#9b3d46")
    draw.line(((239, 430), (301, 430)), fill="#50242a", width=3)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".presenter_", suffix=".png", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        metadata = PngInfo()
        metadata.add_text("inew_illustrated_preset", preset["id"])
        image.save(temporary, format="PNG", pnginfo=metadata)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def ensure_preset_avatars():
    directory = settings.avatars_dir
    directory.mkdir(parents=True, exist_ok=True)
    results = []
    with _PRESET_LOCK:
        for preset in PRESET_AVATARS:
            path = directory / preset["filename"]
            if not path.is_file():
                _draw_preset(preset, path)
            animation = "audio_energy" if is_illustrated_preset(path) else "still_photo"
            results.append({**preset, "path": str(path), "animation": animation,
                            "illustrated": animation == "audio_energy", "mouth_box": MOUTH_BOX})
    return results


def is_illustrated_preset(path) -> bool:
    candidate = Path(path).resolve()
    directory = settings.avatars_dir.resolve()
    if candidate.parent != directory or candidate.name not in {p["filename"] for p in PRESET_AVATARS}:
        return False
    try:
        with Image.open(candidate) as image:
            return image.info.get("inew_illustrated_preset") in {p["id"] for p in PRESET_AVATARS}
    except (OSError, ValueError):
        return False


async def audio_duration(audio_path) -> float:
    code, stdout, stderr = await run_process_async([
        FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ], timeout=30)
    try:
        seconds = float(stdout.strip())
    except ValueError as exc:
        raise ValueError("Không đọc được thời lượng âm thanh MC.") from exc
    if code or not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
        raise ValueError(f"Âm thanh MC cần dài hơn 0 và tối đa {MAX_SECONDS // 60} phút.")
    return seconds


async def analyze_audio_energy(audio_path, fps: int = FPS, duration: Optional[float] = None):
    if not 1 <= fps <= 30:
        raise ValueError("Tốc độ khung hình MC không hợp lệ.")
    actual_duration = await audio_duration(audio_path)
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        raise ValueError("Thời lượng MC không hợp lệ.")
    seconds = min(actual_duration, duration) if duration is not None else actual_duration
    with tempfile.TemporaryDirectory(prefix="inew_cadence_") as directory:
        raw_path = Path(directory) / "speech.raw"
        code, _, stderr = await run_process_async([
            FFMPEG_BIN, "-v", "error", "-y", "-i", str(audio_path), "-vn",
            "-t", str(seconds), "-f", "s16le", "-ac", "1", "-ar", "8000", str(raw_path),
        ], timeout=90)
        if code or not raw_path.is_file() or raw_path.stat().st_size < 2:
            raise RuntimeError("Không giải mã được giọng đọc để tạo chuyển động miệng: " + stderr[-300:])
        pcm = raw_path.read_bytes()
    samples_per_frame = 8000 / fps
    values = []
    for index in range(math.ceil(seconds * fps)):
        begin = int(index * samples_per_frame) * 2
        end = min(len(pcm), int((index + 1) * samples_per_frame) * 2)
        chunk = pcm[begin:end]
        samples = [v[0] for v in struct.iter_unpack("<h", chunk)]
        values.append(math.sqrt(sum(v * v for v in samples) / len(samples)) if samples else 0.0)
    reference = sorted(values)[max(0, int(len(values) * .95) - 1)] or 1.0
    return [min(1.0, max(0.0, (value / reference - .035) / .965)) for value in values]


def render_frame(base_image, energy, index, width, height):
    """Render a known illustrated face; never infer face positions in uploads."""
    frame = base_image.copy()
    draw = ImageDraw.Draw(frame)
    sx, sy = width / 540, height / 960
    skin = base_image.getpixel((round(270 * sx), round(410 * sy)))
    def box(coords):
        return tuple(round(v * (sx if i % 2 == 0 else sy)) for i, v in enumerate(coords))
    draw.ellipse(box((226, 407, 314, 453)), fill=skin)
    open_px = max(2, round(2 + 32 * min(1.0, max(0.0, energy))))
    cy = 430
    mouth = (231, cy - open_px / 2, 309, cy + open_px / 2)
    draw.ellipse(box(mouth), fill="#54212b", outline="#a44a53", width=max(1, round(2 * sx)))
    if energy > .12:
        draw.rectangle(box((243, mouth[1] + 2, 297, min(cy, mouth[1] + 7))), fill="#fff8ee")
    if index % (FPS * 4) in (0, 1):
        for x in (210, 330):
            draw.ellipse(box((x - 20, 339, x + 20, 364)), fill=skin)
            draw.line((round((x - 15) * sx), round(352 * sy), round((x + 15) * sx), round(352 * sy)), fill="#473129", width=max(1, round(2 * sy)))
    return frame


async def render_illustrated_photo(photo_path, audio_path, output_path, width=1080, height=1920):
    # Bound the entire PCM/drawing/encoding pipeline, including its temporary
    # frame storage. FFmpeg also retains the application's shared process limit.
    while not _ANIMATION_SLOT.acquire(blocking=False):
        await asyncio.sleep(.1)
    try:
        return await _render_illustrated_photo(photo_path, audio_path, output_path, width, height)
    finally:
        _ANIMATION_SLOT.release()


async def _render_illustrated_photo(photo_path, audio_path, output_path, width, height):
    if width < 32 or height < 32 or width * height > MAX_PIXELS or width % 2 or height % 2:
        raise ValueError("Kích thước video MC không hợp lệ.")
    if not is_illustrated_preset(photo_path):
        raise ValueError("Chuyển động miệng cục bộ chỉ dùng cho MC minh họa có vùng mặt đã xác định.")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    energies = await analyze_audio_energy(audio_path)
    stop = threading.Event()
    with tempfile.TemporaryDirectory(prefix="inew_mc_frames_", dir=output.parent) as directory:
        frames = Path(directory)
        def draw_frames():
            with Image.open(photo_path) as original:
                base = ImageOps.fit(original.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)
            for index, energy in enumerate(energies):
                if stop.is_set():
                    return
                frame = render_frame(base, energy, index, width, height)
                frame.save(frames / f"f_{index:05d}.jpg", quality=88)
        task = asyncio.create_task(asyncio.to_thread(draw_frames))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # A repeated cancel must not detach the writer before its temporary
            # directory is removed. The thread cooperates between saved frames.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise
        temporary_output = frames / "complete.mp4"
        code, _, stderr = await run_process_async([
            FFMPEG_BIN, "-v", "error", "-y", "-framerate", str(FPS), "-i", str(frames / "f_%05d.jpg"),
            "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264",
            "-preset", "fast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest",
            "-movflags", "+faststart", str(temporary_output),
        ], timeout=max(120, len(energies) / FPS * 4))
        if code or not temporary_output.is_file() or temporary_output.stat().st_size == 0:
            raise RuntimeError("Không tạo được video MC minh họa: " + stderr[-500:])
        temporary_output.replace(output)
    return True
