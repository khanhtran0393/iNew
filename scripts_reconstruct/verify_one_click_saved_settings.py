"""Verify saved settings and SRT using this installation's real data, without substitutes."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.database import SessionLocal
from app.models import User
from app.services import one_click_video as flow
from app.services.one_click_recovery import configured_images, voice_candidates
from app.services.voice_studio import list_voices
from app.web.routes.one_click import saved_run_settings


def main():
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(username="admin").one()
        saved = saved_run_settings(db, 6874)
        options = flow.preferences(db, user.id)
        print("ACTUAL_SAVED_COPILOT=" + json.dumps(options, ensure_ascii=False))
        print("ACTUAL_SAVED_VOICE=" + saved["voice_key"])
        print("ACTUAL_SAVED_IMAGE=" + json.dumps(saved["image"], ensure_ascii=False))
        print("ACTUAL_SAVED_STUDIO_OBJECTS=" + str(len(saved["studio"].get("objects", []))))
        assert saved.get("allow_fallbacks") is False, "New runs must preserve saved choices instead of substituting providers/design"
        voices = voice_candidates(saved["voice_key"], options["language"], list_voices(user), allow_fallbacks=False)
        assert voices == [saved["voice_key"]], "The saved narration voice must be used exclusively"
        assert configured_images(saved["image"], allow_fallbacks=False) == [saved["image"]]
        print("SAVED_CHOICES_LOCKED_OK")
        # Validate original narration, cues and timings from a real completed run.
        manifest = ROOT / "data/outputs/one_click/5151aa1138a84e52b9a0f762779fbf15/manifest.json"
        original = json.loads(manifest.read_text(encoding="utf-8"))
        prepared = json.loads(Path(original["prepared_path"]).read_text(encoding="utf-8"))
        timings = flow.align_scenes_to_srt(prepared["scenes"], prepared["subtitle_cues"], prepared["voice_duration"])
        assert timings == [(scene["start"], scene["end"]) for scene in prepared["timeline_images"]]
        assert len(timings) > 1
        print(f"ACTUAL_SRT_TIMELINE_OK scenes={len(timings)} duration={prepared['voice_duration']:.3f}")
        fresh = ROOT / "data/outputs/one_click/79b37bab1db641adb3e20cbc69528122"
        if (fresh / "03-scenes.json").is_file():
            from app.services.video_remixer import parse_srt_subtitles, get_media_duration_seconds
            scenes = json.loads((fresh / "03-scenes.json").read_text(encoding="utf-8"))
            speech = (fresh / "02-narration.txt").read_text(encoding="utf-8")
            cues = parse_srt_subtitles((fresh / "02-subtitles.srt").read_text(encoding="utf-8"))
            duration = get_media_duration_seconds(str(fresh / "02-voice.mp3"))
            assert "".join(scene["spoken_text"] for scene in scenes) == speech
            assert len(flow.align_scenes_to_srt(scenes, cues, duration)) == len(scenes)
            print(f"FRESH_REAL_SCENES_SRT_OK scenes={len(scenes)} cues={len(cues)} duration={duration:.3f}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
