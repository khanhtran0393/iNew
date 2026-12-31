"""Create a review package locally without remote calls or publication."""

from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from pathlib import Path
from tempfile import TemporaryDirectory
from app.services.newsroom import members, terms, numbers
from app.services.one_click_recovery import create_news_card
import re
import json


def developments(items):
    previous = set()
    result = []
    for row in reversed(items[:30]):
        tokens = terms(row.title)
        if previous:
            new = tokens - previous
            details = [w for w in (row.title or "").split() if terms(w) & new]
            if details:
                result.append((row.id, " ".join(details)))
        previous.update(tokens)
    return result[::-1]


def package(db, events, formats):
    output = BytesIO()
    with (
        TemporaryDirectory() as tmp,
        ZipFile(output, "w", compression=ZIP_DEFLATED) as zipfile,
    ):
        for e in events:
            folder = str(e["id"]) + "/"
            ms = members(db, e)
            references = {m["id"]: m["text"] for m in ms}
            sentences = []
            seen = set()
            for item in e["rows"][:5]:
                for sentence in re.split(
                    r"(?<=[.!?])\s+|\n+", references.get(item.id, "")
                ):
                    if len(sentence) < 40 or sentence == e["title"]:
                        continue
                    words = terms(sentence)
                    if len(words - seen) < 4:
                        continue
                    seen.update(words)
                    sentences.append((item.id, sentence[:1100]))
                    break
            text = e["title"] + "\n\n" + "\n\n".join(s for _, s in sentences)
            zipfile.writestr(
                folder + "sources.json",
                json.dumps(
                    dict(
                        score=e["scores"],
                        references=references,
                        sentences=sentences,
                        numbers=sorted(numbers(text)),
                    ),
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            for name, length in [
                ("facebook", 900),
                ("telegram", 550),
                ("tiktok", 200),
                ("script", 1200),
            ]:
                if name in formats:
                    zipfile.writestr(
                        folder + name + ".txt",
                        text
                        if len(text) <= length
                        else text[:length].rsplit(" ", 1)[0] + "…",
                    )
            if "web" in formats:
                zipfile.writestr(folder + "article.md", "# " + text)
            if "cards" in formats:
                for aspect in ["9:16", "16:9", "1:1"]:
                    file = Path(tmp) / (aspect.replace(":", "x") + ".png")
                    create_news_card(e["title"], "", file, aspect)
                    zipfile.write(file, folder + file.name)
    return output.getvalue()


def video_variants(source, destination):
    """Fit the entire frame over a blurred backdrop and check every encoded copy."""
    from app.services import proc
    from app.services.video_quality import inspect_video
    from app.services.video_editor_service import FRAME_SIZES
    from shutil import disk_usage

    info = proc.probe_media(source)
    length = float(info["format"]["duration"])
    if not 0 < length <= 1800 or disk_usage(destination.parent).free < max(
        512 * 1024**2, length * 5_000_000
    ):
        raise ValueError("Cần video tối đa 30 phút và đủ dung lượng trống.")
    report = {}
    with (
        TemporaryDirectory(dir=destination.parent) as tmp,
        ZipFile(destination, "w") as archive,
    ):
        for aspect in ["9:16", "16:9", "1:1"]:
            width, height = FRAME_SIZES[aspect]
            file = Path(tmp) / (aspect.replace(":", "x") + ".mp4")
            filters = (
                f"[0:v]split=2[bg][fg];[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},boxblur=25:2[back];[fg]scale={width}:{height}:"
                "force_original_aspect_ratio=decrease[front];[back][front]overlay=(W-w)/2:(H-h)/2,setsar=1[out]"
            )
            result = proc.run(
                [
                    proc.FFMPEG_BIN,
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(source),
                    "-filter_complex",
                    filters,
                    "-map",
                    "[out]",
                    "-map",
                    "0:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "21",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                    str(file),
                ],
                timeout=max(120, length * 6),
            )
            if result.returncode:
                raise ValueError("Lỗi xuất video " + aspect)
            report[aspect] = inspect_video(file, (width, height))
            archive.write(file, file.name)
            file.unlink()
        archive.writestr(
            "quality.json", json.dumps(report, ensure_ascii=False, indent=2)
        )
    return report


def recoverable(user_id):
    from app.services.one_click_video import RunStore

    store = RunStore()
    result = []
    for path in store.root.glob("*/manifest.json"):
        try:
            run = store.read(path.parent.name, user_id)
            if run["status"] not in ("failed", "interrupted", "cancelled"):
                continue
            if all(
                (path.parent / name).is_file()
                for name in ("02-subtitles.srt", "02-voice.mp3")
            ):
                result.append(
                    dict(
                        id=path.parent.name,
                        post=run["post_id"],
                        stamp=run["updated_at"][:16],
                    )
                )
        except (KeyError, ValueError, OSError):
            continue
    return sorted(result, key=lambda r: r["stamp"], reverse=True)


def restore(run_id, user_id, dest):
    from app.services.one_click_video import RunStore, align_scenes_to_srt
    from app.services.one_click_recovery import scenes_from_cues, render_simple_video
    from app.services.video_remixer import parse_srt_subtitles
    from app.services.video_quality import inspect_video
    from app.services.video_editor_service import FRAME_SIZES
    from app.services.proc import probe_media
    from shutil import disk_usage

    store = RunStore()
    run = store.read(run_id, user_id)
    if run["status"] not in ("failed", "interrupted", "cancelled"):
        raise ValueError("Lượt chạy đang hoạt động hoặc đã xong")
    folder = store.folder(run_id)
    audio = folder / "02-voice.mp3"
    duration = float(probe_media(audio)["format"]["duration"])
    if not 0 < duration <= 1800 or disk_usage(dest.parent).free < max(
        512 * 1024**2, duration * 4000000
    ):
        raise ValueError("Kiểm tra độ dài âm thanh và dung lượng đĩa")
    srt = (folder / "02-subtitles.srt").read_text(encoding="utf-8-sig")
    cues = parse_srt_subtitles(srt)
    if srt.count("-->") != len(cues):
        raise ValueError("Thiếu mốc phụ đề")
    aspect = run["config"]["aspect_ratio"]
    scenes = scenes_from_cues(cues, duration, aspect)
    times = align_scenes_to_srt(scenes, cues, duration)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        timeline = []
        for idx, (scene, (a, b)) in enumerate(zip(scenes, times)):
            card = Path(tmp) / f"{idx}.png"
            create_news_card(
                f"{idx + 1:02d} / {len(scenes):02d}", scene["spoken_text"], card, aspect
            )
            timeline.append(dict(start=a, end=b, path=str(card)))
        video = Path(tmp) / "draft.mp4"
        render_simple_video(
            dict(
                voice_audio_path=str(audio),
                voice_duration=duration,
                subtitle_cues=cues,
                timeline_images=timeline,
                aspect_ratio=aspect,
                subtitles_srt=srt,
            ),
            video,
        )
        report = inspect_video(video, FRAME_SIZES[aspect], cues)
        report["scenes"] = len(scenes)
        with ZipFile(dest, "w") as archive:
            archive.write(video, "draft.mp4")
            archive.writestr("draft.srt", srt)
            archive.writestr(
                "quality.json", json.dumps(report, ensure_ascii=False, indent=2)
            )
    return report
