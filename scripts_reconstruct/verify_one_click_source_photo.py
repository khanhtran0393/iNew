"""Verify the opt-in image source against real project records; optionally resume it."""
import asyncio
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.database import SessionLocal
from app.models import RawPost, User
from app.services.one_click_recovery import local_photos
from app.services.one_click_video import RunStore, TASKS, align_scenes_to_srt
from app.services.video_remixer import parse_srt_subtitles

RUN_ID = "79b37bab1db641adb3e20cbc69528122"
ASSETS = ["01-script.md", "02-narration.txt", "02-voice.mp3", "02-subtitles.srt", "03-scenes.json"]


def hashes(folder):
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in ASSETS}


async def main():
    with SessionLocal() as db:
        post = db.query(RawPost).filter_by(id=6874).one()
        photos = local_photos(post, source_only=True)
        assert photos, "Download the actual original source photo before resuming"
        expected = {Path(m.file_path).resolve() for m in post.media_items if m.origin == "source"}
        assert all(photo.resolve() in expected for photo in photos)
        assert not any("one_click" in str(photo) for photo in photos)
        print("REAL_ORIGINAL_PHOTOS=" + str(len(photos)), flush=True)
        print("PRIOR_GENERATED_AND_FALLBACK_IMAGES_EXCLUDED=True", flush=True)
        if "--resume" not in sys.argv:
            return
        from app.web.routes.one_click import RetryRequest, retry
        user = db.query(User).filter_by(id=1, is_active=True).one()
        store = RunStore()
        folder = store.folder(RUN_ID)
        before = hashes(folder)
        original = store.read(RUN_ID, user.id)
        previous_attempts = sum(len(s.get("attempts", [])) for s in original["stages"])
        assert original["status"] == "failed", "Do not repeat a completed or active run"
        result = await retry(RUN_ID, user=user, db=db, req=RetryRequest(image_source="source_photo"))
        assert result["success"]
        task = TASKS[RUN_ID][1]
        await task
        run = store.read(RUN_ID, user.id)
        assert run["status"] == "prepared", run.get("error")
        assert hashes(folder) == before
        assert run["settings"]["allow_fallbacks"] is False
        assert run["settings"]["image"] == original["settings"]["image"]
        assert run["settings"]["image_override"]["engine"] == "source_photo"
        assert run["settings"]["studio"] == original["settings"]["studio"]
        assert run["voice_key"] == original["voice_key"]
        assert sum(len(s.get("attempts", [])) for s in run["stages"]) == previous_attempts
        prepared = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
        timing = align_scenes_to_srt(prepared["scenes"], parse_srt_subtitles(prepared["subtitles_srt"]), prepared["voice_duration"])
        assert [(s["start"], s["end"]) for s in prepared["timeline_images"]] == timing
        assert len(run["image_sources"]) == len(prepared["scenes"]) == 8
        assert all(s["kind"] == "source_photo" and Path(s["source"]).resolve() in expected
                   for s in run["image_sources"].values())
        print("ACTUAL_PRODUCTION_RETRY_STATUS=" + run["status"], flush=True)
        print("ORIGINAL_SCRIPT_VOICE_SRT_SCENES_UNCHANGED=True", flush=True)
        print("NEW_AI_TTS_FLOW_CALLS=0", flush=True)
        print("STRICT_VOICE_SRT_STUDIO_POLICY_PRESERVED=True", flush=True)
        print("ACTUAL_IMAGES=8 ORIGINAL_SOURCE_PHOTOS=" + str(len(photos)), flush=True)
        print("TIMELINE_USES_REAL_SRT_BOUNDARIES=True", flush=True)
        print("ACTUAL_DURATION=" + str(prepared["voice_duration"]), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
