"""Real FFmpeg regression checks. Uses existing audit assets; never writes source data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "output" / "productivity-repair" / "render"
OUT.mkdir(parents=True, exist_ok=True)
os.environ["DATA_ROOT_PATH"] = str(OUT / "isolated-data")
os.environ["DATABASE_URL"] = "sqlite:///" + (OUT / "isolated-data" / "qa.db").as_posix()
os.environ["SECRET_KEY"] = "render-qa-isolated-settings-do-not-use-in-production"

from app.services import proc
from app.services.video_editor_service import (render_custom_edited_video, render_layered_video,
                                               render_canvas_in_segments, trim_subtitles_srt)


def probe(path):
    result = subprocess.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries",
                             "format=duration:stream=codec_type,codec_name,duration,width,height",
                             "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--extended", action="store_true", help="Also verify full narration and segmented real Studio timelines")
    parser.add_argument("--second-photo", type=Path,
                        default=ROOT / "data/raw_media/2026/11/19/5646/original_photo_7.jpg")
    parser.add_argument("--input", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "Temp" /
                        "inew-audit-20261207" / "workflow-qa" / "render-input.json")
    args = parser.parse_args()
    saved = json.loads(args.input.read_text(encoding="utf-8"))
    photo = Path(saved["image_paths"][0])
    audio = Path(saved["voiceover_path"])
    assert photo.is_file() and audio.is_file(), "Original audited assets must exist"
    hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (photo, audio)}
    rows = []

    def emit(name, **values):
        row = {"check": name, **values}
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        (OUT / ("baseline-results.json" if args.baseline else "results.json")).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    # Before the repair this runs FFmpeg and emits an apparently successful .4s
    # output for a request entirely outside the original narration.
    try:
        render_layered_video([str(photo)], str(audio), OUT / "invalid-bounds.mp4",
                             start_time=200, end_time=201, duration_seconds=.4)
    except ValueError as exc:
        emit("reject_out_of_bounds", passed=True, reason=str(exc))
    else:
        emit("reject_out_of_bounds", passed=False, probe=probe(OUT / "invalid-bounds.mp4"))
        raise AssertionError("Renderer accepted a trim beyond the real source duration")
    if args.baseline:
        return

    spec = {**saved, "source_media": [str(photo)], "voiceover_audio": str(audio)}
    for start, end in [(-1, 8), (8, 8), (9, 8), (0, 200), (float("nan"), 8), (0, float("inf"))]:
        try:
            render_layered_video([str(photo)], str(audio), OUT / "must-not-render.mp4",
                                 start_time=start, end_time=end)
        except ValueError:
            emit("reject_invalid_interval", passed=True, requested=[str(start), str(end)])
        else:
            raise AssertionError(f"Renderer accepted invalid interval {start}..{end}")
    for start, end, name in [(0, 8, "zero-to-eight"), (11, 15, "eleven-to-fifteen")]:
        output = OUT / f"{name}.mp4"
        result = render_custom_edited_video({**spec, "start_time": start, "end_time": end,
                                             "output_path": str(output)})
        data = probe(result)
        duration = float(data["format"]["duration"])
        stream_types = {s["codec_type"] for s in data["streams"]}
        passed = abs(duration - (end - start)) <= .2 and {"video", "audio"} <= stream_types
        emit(name, passed=passed, requested=[start, end], expected_duration=end-start, probe=data)
        assert passed, name
        subprocess.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", "1", "-i", str(result),
                        "-frames:v", "1", str(OUT / f"{name}.png")], check=True, capture_output=True)

    # Compare the decoded actual AAC output to the same original MP3 interval.
    # A correct duration with narration restarted from zero must fail this check.
    import numpy as np

    def pcm(path, start, duration):
        # Decode from the beginning: fast MP3 input seeking at later timestamps
        # can lose reservoir context and corrupt an independent reference sample.
        command = [proc.FFMPEG_BIN, "-v", "error", "-i", str(path),
                   "-af", f"atrim=start={start}:duration={duration},asetpts=PTS-STARTPTS",
                   "-vn", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"]
        raw = subprocess.run(command, check=True, capture_output=True).stdout
        return np.frombuffer(raw, dtype="<i2").astype(float)

    reference = pcm(audio, 11.1, 3.6)
    actual = pcm(OUT / "eleven-to-fifteen.mp4", .1, 3.6)
    count = min(len(reference), len(actual))
    correlation = float(np.corrcoef(reference[:count], actual[:count])[0, 1])
    emit("nonzero_audio_matches_original_interval", passed=correlation > .97, correlation=correlation,
         source_interval=[11.1, 14.7], output_interval=[.1, 3.7])
    assert correlation > .97

    if args.extended:
        project = json.loads((args.input.parent / "data/studio/projects/6874.json").read_text(encoding="utf-8"))
        source_srt = project["subtitles_srt"]
        scenes = project["timeline_images"]
        assert all(Path(scene["path"]).is_file() for scene in scenes)
        for scene in scenes:
            path = Path(scene["path"])
            hashes[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        sidecar = trim_subtitles_srt(source_srt, 20, 24)
        (OUT / "studio-trimmed.srt").write_text(sidecar, encoding="utf-8")
        assert "00:00:00,000 --> 00:00:02,605" in sidecar
        assert "00:00:02,605 --> 00:00:04,000" in sidecar
        assert "00:00:19,718" not in sidecar
        emit("saved_original_subtitles_clipped_and_rebased", passed=True, output=str(OUT / "studio-trimmed.srt"))

        def checked(name, path, expected):
            data = probe(path)
            passed = abs(float(data["format"]["duration"])-expected) <= .2
            assert {"video", "audio"} <= {s["codec_type"] for s in data["streams"]}
            emit(name, passed=passed, expected_duration=expected, probe=data)
            assert passed

        # Exercise temporal segmentation across its real 30-second boundary,
        # original scene transition at22.605, and actual saved subtitle cues.
        segmented = render_canvas_in_segments([str(photo)], str(audio), OUT / "studio-segmented.mp4", "9:16", [],
                                              scene_timeline=scenes, start_time=20, end_time=55,
                                              subtitle_text=source_srt)
        checked("segmented_studio_20_to_55", segmented, 35)
        for stamp, name in [(1, "studio-before-scene"), (4, "studio-after-scene"), (31, "studio-second-part")]:
            subprocess.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", str(stamp), "-i", str(segmented),
                            "-frames:v", "1", str(OUT / f"{name}.png")], check=True, capture_output=True)
        reference = pcm(audio, 51.1, 2)
        actual = pcm(segmented, 31.1, 2)
        count = min(len(reference), len(actual))
        correlation = float(np.corrcoef(reference[:count], actual[:count])[0, 1])
        emit("segmented_second_part_audio_correct_offset", passed=correlation > .97, correlation=correlation)
        assert correlation > .97

        # The audit's scene PNGs are byte-identical, so they cannot prove visual
        # switching. Use two distinct existing original photos, resized as normal
        # Studio image layers, to independently observe the saved22.605s boundary.
        from PIL import Image, ImageOps
        assert args.second_photo.is_file(), "A second real source photograph must exist"
        hashes[str(args.second_photo)] = hashlib.sha256(args.second_photo.read_bytes()).hexdigest()
        real_layers = []
        for idx, original_path in enumerate([photo, args.second_photo]):
            layer_path = OUT / f"real-photo-layer-{idx}.png"
            with Image.open(original_path) as image:
                ImageOps.fit(image.convert("RGB"), (1080, 1920)).save(layer_path)
            real_layers.append({"png": str(layer_path), "start": scenes[idx]["start"], "end": scenes[idx]["end"]})
        timed = render_custom_edited_video({**spec, "layers": real_layers,
                                            "start_time": 20, "end_time": 24,
                                            "output_path": str(OUT / "timed-layers.mp4")})
        checked("timed_layers_20_to_24", timed, 4)
        for stamp, scene_idx in [(1, 0), (3.5, 1)]:
            frame = OUT / f"timed-layer-{scene_idx}.png"
            subprocess.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", str(stamp), "-i", str(timed),
                            "-frames:v", "1", str(frame)], check=True, capture_output=True)
            original = Image.open(real_layers[scene_idx]["png"]).convert("RGB")
            rendered = Image.open(frame).convert("RGB")
            box = (30, 30, min(original.width, rendered.width)-30, min(original.height, rendered.height)-30)
            difference = float(np.abs(np.asarray(original.crop(box), dtype=float)-np.asarray(rendered.crop(box), dtype=float)).mean())
            emit("timed_layer_uses_saved_absolute_interval", passed=difference < 8, output_time=stamp,
                 original_scene=scene_idx+1, mean_pixel_difference=difference)
            assert difference < 8

        # Exercise the background timeline too with those distinct real assets.
        background = render_custom_edited_video({**spec, "layers": [], "scene_timeline": [
            {"path": layer["png"], "start": layer["start"], "end": layer["end"]} for layer in real_layers],
            "start_time": 20, "end_time": 24, "output_path": str(OUT / "timed-background.mp4")})
        checked("background_timeline_20_to_24", background, 4)
        for stamp, scene_idx in [(1, 0), (3.5, 1)]:
            frame = OUT / f"timed-background-{scene_idx}.png"
            subprocess.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", str(stamp), "-i", str(background),
                            "-frames:v", "1", str(frame)], check=True, capture_output=True)
            original = Image.open(real_layers[scene_idx]["png"]).convert("RGB")
            rendered = Image.open(frame).convert("RGB")
            difference = float(np.abs(np.asarray(original, dtype=float)-np.asarray(rendered, dtype=float)).mean())
            emit("background_uses_saved_absolute_interval", passed=difference < 8, output_time=stamp,
                 original_photo=scene_idx+1, mean_pixel_difference=difference)
            assert difference < 8

        original_video = next((args.input.parent / "data/outputs").glob("custom_video_*.mp4"))
        hashes[str(original_video)] = hashlib.sha256(original_video.read_bytes()).hexdigest()
        video_excerpt = render_layered_video([str(original_video)], None, OUT / "video-source-trim.mp4",
                                              start_time=11, end_time=15, original_volume=1.0, framing="cover")
        checked("existing_original_video_trim_with_original_audio", video_excerpt, 4)
        reference = pcm(original_video, 11.1, 3.6)
        actual = pcm(video_excerpt, .1, 3.6)
        count = min(len(reference), len(actual))
        correlation = float(np.corrcoef(reference[:count], actual[:count])[0, 1])
        emit("original_video_audio_offset_preserved", passed=correlation > .97, correlation=correlation)
        assert correlation > .97

        full = render_custom_edited_video({**spec, "start_time": 0, "end_time": None,
                                           "output_path": str(OUT / "untrimmed.mp4")})
        expected = float(probe(audio)["format"]["duration"])
        checked("untrimmed_original_narration_preserved", full, expected)
    emit("original_assets_unchanged", passed=all(hashlib.sha256(Path(p).read_bytes()).hexdigest() == h
                                                for p, h in hashes.items()), sha256=hashes)
    assert rows[-1]["passed"]


if __name__ == "__main__":
    main()
