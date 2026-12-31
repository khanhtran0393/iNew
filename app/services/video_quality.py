"""Full local decode and timeline checks for narrated exports."""

import argparse
import json
import math
import re
from pathlib import Path
from subprocess import TimeoutExpired

from app.services import proc


def inspect_video(path, expected_size=None, cues=None):
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("Không tìm thấy tệp video")
    probe = proc.probe_media(path)
    streams = probe.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video or not audio:
        raise ValueError("Thiếu luồng hình hoặc âm thanh")
    duration = float(probe["format"]["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Thời lượng video không hợp lệ")
    size = [video["width"], video["height"]]
    warnings = []
    if expected_size and tuple(size) != tuple(expected_size):
        warnings.append(
            f"Độ phân giải {size[0]}×{size[1]} khác thiết lập {expected_size[0]}×{expected_size[1]}"
        )
    if video.get("duration") and audio.get("duration"):
        if abs(float(video["duration"]) - float(audio["duration"])) > 0.3:
            warnings.append("Thời lượng hình và tiếng chênh lệch trên 0,3 giây")
    else:
        warnings.append("Không xác định được độ lệch thời lượng hình và tiếng")
    if cues is not None:
        if not cues:
            warnings.append("Không có phụ đề hợp lệ")
        previous = 0
        for index, cue in enumerate(cues, 1):
            start, end = float(cue["start"]), float(cue["end"])
            if not (
                max(0, previous - 0.001) <= start < end <= duration + 0.1
                and str(cue.get("text", "")).strip()
            ):
                warnings.append(
                    f"Phụ đề số {index} thiếu chữ, chồng mốc hoặc vượt thời lượng"
                )
                break
            previous = end
    # Decode all frames. Downscale only the luminance analysis to limit overhead.
    result = proc.run(
        [
            proc.FFMPEG_BIN,
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-xerror",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            "scale=320:-2,blackdetect=d=1.5:pic_th=0.98:pix_th=0.04",
            "-af",
            "silencedetect=n=-50dB:d=3",
            "-f",
            "null",
            "-",
        ],
        timeout=max(90, duration * 2),
    )
    if result.returncode:
        raise ValueError("Không giải mã được toàn bộ video và âm thanh")
    black = re.findall(r"black_start:([\d.]+)", result.stderr)
    silent = re.findall(r"silence_start: ([\d.]+)", result.stderr)
    if black:
        warnings.append(
            f"Có {len(black)} đoạn tối từ 1,5 giây, bắt đầu tại {black[0]} giây"
        )
    if silent:
        warnings.append(
            f"Có {len(silent)} đoạn lặng từ 3 giây, bắt đầu tại {silent[0]} giây"
        )
    return {
        "duration": duration,
        "size": size,
        "warnings": warnings,
        "black_starts": black,
        "silence_starts": silent,
        "subtitle_count": len(cues) if cues is not None else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--srt", type=Path)
    parser.add_argument("--size", nargs=2, type=int)
    args = parser.parse_args()
    try:
        cues = None
        if args.srt:
            from app.services.video_remixer import parse_srt_subtitles

            srt = args.srt.read_text(encoding="utf-8-sig")
            cues = parse_srt_subtitles(srt)
            if srt.count("-->") != len(cues):
                raise ValueError("Có mốc phụ đề không đọc được")
        report = inspect_video(args.video, args.size, cues)
    except (OSError, ValueError, RuntimeError, KeyError, TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report["warnings"]))


if __name__ == "__main__":
    raise SystemExit(main())
