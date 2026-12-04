import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import AppSetting
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN
from app.services.voice_studio import get_default_video_voice, save_default_video_voice
from app.services.video_editor_service import render_custom_edited_video
from app.services.video_remixer import generate_srt_subtitles, parse_srt_subtitles


class TestVideoEditorTimeline(unittest.TestCase):
    def test_saved_video_voice_persists_in_app_settings(self):
        engine = create_engine("sqlite://")
        AppSetting.__table__.create(engine)
        try:
            with Session(engine) as db:
                label = save_default_video_voice(db, "edge:vi-VN-NamMinhNeural")
                self.assertTrue(label)
                db.expire_all()
                self.assertEqual(get_default_video_voice(db), "edge:vi-VN-NamMinhNeural")
        finally:
            engine.dispose()

    def test_srt_cues_keep_scene_times(self):
        with tempfile.TemporaryDirectory(prefix="inew-srt-") as temp_dir:
            srt_path = Path(temp_dir) / "captions.srt"
            generate_srt_subtitles("Tin mới cập nhật. Các lực lượng đang xử lý hiện trường.", 3.0, srt_path)
            cues = parse_srt_subtitles(srt_path.read_text(encoding="utf-8"))

        self.assertGreater(len(cues), 1)
        self.assertEqual(cues[0]["start"], 0.0)
        self.assertGreater(cues[0]["end"], cues[0]["start"])
        self.assertEqual(" ".join(cue["text"] for cue in cues), "Tin mới cập nhật. Các lực lượng đang xử lý hiện trường.")
        self.assertAlmostEqual(cues[-1]["end"], 3.0, places=3)

    def test_real_ffmpeg_renders_scene_and_layer_time_ranges_with_audio(self):
        with tempfile.TemporaryDirectory(prefix="inew-studio-render-") as temp_dir:
            root = Path(temp_dir)
            first = root / "scene_red.png"
            second = root / "scene_blue.png"
            Image.new("RGB", (128, 128), (220, 20, 30)).save(first)
            Image.new("RGB", (128, 128), (20, 30, 220)).save(second)

            audio = root / "voice.mp3"
            subprocess.run(
                [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "sine=frequency=660:duration=3", "-c:a", "libmp3lame", str(audio)],
                check=True, capture_output=True, text=True,
            )

            timed_layer = root / "timed_layer.png"
            overlay = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
            ImageDraw.Draw(overlay).rectangle((0, 0, 47, 47), fill=(20, 220, 60, 255))
            overlay.save(timed_layer)
            output = root / "timeline.mp4"
            rendered = render_custom_edited_video({
                "post_id": 123,
                "aspect_ratio": "1:1",
                "output_path": output,
                "voiceover_audio": str(audio),
                "voice_volume": 1.0,
                "original_volume": 0.0,
                "scene_timeline": [
                    {"path": str(first), "start": 0, "end": 1.5},
                    {"path": str(second), "start": 1.5, "end": 3.0},
                ],
                "layers": [{"png": str(timed_layer), "x": 0, "y": 0, "start": 1.5, "end": 3.0}],
            })
            self.assertTrue(rendered.is_file())
            self.assertGreater(rendered.stat().st_size, 10_000)

            probe = subprocess.run(
                [FFPROBE_BIN, "-v", "error", "-show_entries",
                 "format=duration:stream=codec_type,codec_name,width,height", "-of", "json", str(rendered)],
                check=True, capture_output=True, text=True,
            )
            info = json.loads(probe.stdout)
            streams = info["streams"]
            video = next(stream for stream in streams if stream["codec_type"] == "video")
            sound = next(stream for stream in streams if stream["codec_type"] == "audio")
            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual((video["width"], video["height"]), (1080, 1080))
            self.assertEqual(sound["codec_name"], "aac")
            self.assertAlmostEqual(float(info["format"]["duration"]), 3.0, delta=0.2)

            frames = []
            for stamp, name in ((0.5, "first.png"), (2.0, "second.png")):
                frame = root / name
                subprocess.run(
                    [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-ss", str(stamp),
                     "-i", str(rendered), "-frames:v", "1", "-y", str(frame)],
                    check=True, capture_output=True, text=True,
                )
                frames.append(Image.open(frame).convert("RGB"))
            first_pixel = frames[0].getpixel((540, 540))
            second_pixel = frames[1].getpixel((540, 540))
            timed_pixel = frames[1].getpixel((12, 12))
            self.assertGreater(first_pixel[0], first_pixel[2] * 2)
            self.assertGreater(second_pixel[2], second_pixel[0] * 2)
            self.assertGreater(timed_pixel[1], timed_pixel[0] + 30)


if __name__ == "__main__":
    unittest.main()
