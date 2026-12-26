"""Verify and inspect the actual final one-click export, library row and review page."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.database import SessionLocal
from app.models import GeneratedVideo, PublishLog
from app.services import proc
from app.services.one_click_video import align_scenes_to_srt

RUN_ID = "79b37bab1db641adb3e20cbc69528122"
OUT = ROOT / "output/one-click-20261206-final"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    folder = ROOT / "data/outputs/one_click" / RUN_ID
    run = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert run["status"] == "done" and all(s["status"] == "done" for s in run["stages"])
    result = run["result"]
    assert result["render_mode"] == "studio"
    prepared = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
    video = Path(result["file_path"])
    baseline = json.loads((ROOT / "output/one-click-20261206-resumed-http/original-hashes.json").read_text())
    assert all(hashlib.sha256((folder / name).read_bytes()).hexdigest() == sha for name, sha in baseline.items())
    assert align_scenes_to_srt(prepared["scenes"], prepared["subtitle_cues"], prepared["voice_duration"]) == [
        (s["start"], s["end"]) for s in prepared["timeline_images"]]
    probe = proc.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries",
                      "format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate",
                      "-of", "json", str(video)])
    assert probe.returncode == 0, probe.stderr
    info = json.loads(probe.stdout)
    (OUT / "ffprobe.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (v["codec_name"], v["width"], v["height"], a["codec_name"]) == ("h264", 1080, 1920, "aac")
    assert abs(float(info["format"]["duration"]) - prepared["voice_duration"]) < .3
    with SessionLocal() as db:
        row = db.query(GeneratedVideo).filter_by(id=result["video_id"], raw_post_id=6874, status="ready").one()
        assert Path(row.file_path).resolve() == video.resolve()
        assert row.voice_used == run["settings"]["voice_key"] == "edge:vi-VN-NamMinhNeural"
        publish_count = db.query(PublishLog).filter_by(raw_post_id=6874).count()
        assert publish_count == 0, "Inspect actual publication records; do not assume this post was never published"
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=30, follow_redirects=False) as client:
        assert client.post("/login", data={"username": os.environ.get("INEW_TEST_USERNAME", "admin"),
                                          "password": os.environ.get("INEW_TEST_PASSWORD", "admin123456")}).status_code == 303
        review = client.get("/posts/6874", params={"video_id": result["video_id"]})
        assert review.status_code == 200
        assert re.search(r"let currentVideoId\s*=\s*" + str(result["video_id"]) + r"\s*;", review.text)
        assert video.name in review.text
        playable = client.get(result["video_url"], headers={"Range": "bytes=0-1023"})
        assert playable.status_code == 206 and playable.content[4:8] == b"ftyp"
        assert client.get(f"/api/one-click/{RUN_ID}").json()["run"]["result"]["video_id"] == result["video_id"]
    contact = Image.new("RGB", (1080, 1980), "#202020")
    for index, seconds in enumerate([5, 41, 100, 157]):
        frame = OUT / f"frame-{seconds:03d}.png"
        extracted = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", str(seconds), "-i", str(video), "-frames:v", "1", str(frame)])
        assert extracted.returncode == 0, extracted.stderr
        with Image.open(frame) as image:
            image = image.convert("RGB")
            red, green, blue = image.getpixel((100, 100))
            assert red > green * 2 and red > blue * 2
            x, y = (index % 2) * 540, (index // 2) * 990
            contact.paste(image.resize((540, 960)), (x, y))
            ImageDraw.Draw(contact).text((x + 12, y + 965), f"Actual video at {seconds}s", fill="white")
    contact.save(OUT / "video-frames.jpg", quality=92)
    verified = {"run_id": RUN_ID, "status": run["status"], "video_id": result["video_id"],
                "file": str(video.resolve()), "bytes": video.stat().st_size,
                "sha256": hashlib.sha256(video.read_bytes()).hexdigest(), "duration": float(info["format"]["duration"]),
                "render_mode": "studio", "voice": row.voice_used, "scenes": len(prepared["scenes"]),
                "srt_cues": len(prepared["subtitle_cues"]), "publish_log_count": publish_count,
                "review_http": review.status_code, "video_range_http": playable.status_code,
                "original_asset_hashes_unchanged": True}
    (OUT / "verification.json").write_text(json.dumps(verified, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ACTUAL_STUDIO_RENDER_DONE=True")
    print("ACTUAL_LIBRARY_VIDEO_ID=" + str(result["video_id"]))
    print("ACTUAL_H264_AAC_1080x1920_DURATION=" + info["format"]["duration"])
    print("ACTUAL_REVIEW_SELECTED_VIDEO_HTTP=200 VIDEO_PLAYBACK_RANGE_HTTP=206")
    print("ACTUAL_POST_PUBLISH_RECORDS=" + str(publish_count))
    print("ORIGINAL_SCRIPT_NARRATION_MP3_SRT_SCENES_HASHES_UNCHANGED=True")
    print("ACTUAL_FILE=" + str(video.resolve()))
    print("ACTUAL_FILE_SHA256=" + verified["sha256"])


if __name__ == "__main__":
    main()
