"""Exercise real recovery operations, files and FFmpeg; no provider substitutes."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def isolated_run_store(folder):
    from app.config import settings
    from app.services.one_click_video import RunStore
    with patch.object(settings, "DATA_ROOT_PATH", Path(folder) / "data"):
        yield RunStore(Path(folder) / "runs")


class RecoveryContracts(unittest.TestCase):
    def test_sqlite_failure_reason_is_not_hidden_by_empty_exception_detail(self):
        from sqlalchemy.exc import OperationalError
        from app.services.one_click_recovery import safe_error
        error = OperationalError("INSERT INTO generated_videos", {}, Exception("attempt to write a readonly database"))
        self.assertIn("readonly database", safe_error(error))

    def test_source_script_keeps_facts_and_refuses_an_unverified_translation(self):
        from app.services.one_click_recovery import source_script
        from app.services.voice_studio import clean_voiceover_script
        source = "Hà Nội công bố tuyến đường mới vào ngày 5 tháng 12. Người dân được mời góp ý về phương án triển khai."
        result = source_script(source, "Giao thông Hà Nội", {"language": "vi", "script_length": "shorts_60s"})
        self.assertEqual(clean_voiceover_script(result).strip(), source)
        with self.assertRaises(ValueError):
            source_script(source, "Giao thông", {"language": "ja", "script_length": "shorts_60s"})

    def test_srt_scene_fallback_covers_every_spoken_character_and_actual_times(self):
        from app.services.one_click_recovery import scenes_from_cues
        from app.services.one_click_video import align_scenes_to_srt
        cues = [{"start": 0, "end": 3, "text": "Hà Nội công bố tuyến mới."},
                {"start": 3, "end": 8, "text": "Người dân góp ý."},
                {"start": 8, "end": 12, "text": "Phương án tiếp tục được hoàn thiện."}]
        scenes = scenes_from_cues(cues, 12, "9:16", target_seconds=6)
        self.assertEqual([s["spoken_text"] for s in scenes],
                         ["Hà Nội công bố tuyến mới. Người dân góp ý.", "Phương án tiếp tục được hoàn thiện."])
        self.assertEqual(align_scenes_to_srt(scenes, cues, 12), [(0, 8), (8, 12)])
        self.assertTrue(all(s["ai_prompt"] for s in scenes))

    def test_recovery_voice_order_preserves_selected_then_uses_same_language_only(self):
        from app.services.one_click_recovery import voice_candidates
        voices = [{"key": "edge:vi-VN-NamMinhNeural", "lang": "vi", "engine": "edge"},
                  {"key": "edge:en-US-AvaNeural", "lang": "en", "engine": "edge"},
                  {"key": "edge:vi-VN-HoaiMyNeural", "lang": "vi", "engine": "edge"}]
        self.assertEqual(voice_candidates("edge:vi-VN-NamMinhNeural", "vi", voices),
                         ["edge:vi-VN-NamMinhNeural", "edge:vi-VN-HoaiMyNeural"])
        self.assertEqual(voice_candidates("missing:voice", "en", voices), ["edge:en-US-AvaNeural"])

    def test_voice_fallback_does_not_spend_all_slots_on_one_broken_engine(self):
        from app.services.one_click_recovery import voice_candidates
        voices = [{"key": "edge:vi-VN-NamMinhNeural", "lang": "vi", "engine": "edge"},
                  {"key": "vieneu:nu_mien_bac", "lang": "vi", "engine": "vieneu"},
                  {"key": "vieneu:nam_mien_bac", "lang": "vi", "engine": "vieneu"},
                  {"key": "profile:1", "lang": "vi", "engine": "clone"},
                  {"key": "edge:vi-VN-HoaiMyNeural", "lang": "vi", "engine": "edge"}]
        self.assertEqual(voice_candidates("edge:vi-VN-NamMinhNeural", "vi", voices),
                         ["edge:vi-VN-NamMinhNeural", "vieneu:nu_mien_bac", "edge:vi-VN-HoaiMyNeural"])

    def test_real_invalid_image_is_retried_and_logged_without_losing_artifacts(self):
        from app.services.one_click_recovery import attempt, valid_image
        from app.services.one_click_video import RunStore
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                script = store.artifact(run, "script.md", "Nội dung nguồn được giữ lại")
                store.stage(run, "script", "done", {"script": script})
                image = Path(folder) / "invalid.png"
                image.write_text("Đây là văn bản, không phải ảnh", encoding="utf-8")
                async def decode_real_file():
                    return valid_image(image)
                with self.assertRaises(ValueError):
                    asyncio.run(attempt(store, run, "images", "Giải mã ảnh", decode_real_file, delay=0))
                reloaded = store.read(run["id"], 1)
                self.assertEqual(len(reloaded["stages"][3]["attempts"]), 2)
                self.assertTrue(all(a["status"] == "failed" for a in reloaded["stages"][3]["attempts"]))
                self.assertEqual(Path(reloaded["stages"][0]["outputs"]["script"]).read_text(encoding="utf-8"),
                                 "Nội dung nguồn được giữ lại")

    def test_news_card_is_a_valid_full_size_image_from_actual_text(self):
        from PIL import Image
        from app.services.one_click_recovery import create_news_card, valid_image
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "card.png"
            create_news_card("Hà Nội công bố tuyến đường mới", "Người dân được mời góp ý.", path, "9:16")
            self.assertTrue(valid_image(path))
            with Image.open(path) as image:
                self.assertEqual(image.size, (1080, 1920))
                self.assertGreater(len(image.getcolors(maxcolors=1_000_000)), 20)

    def test_provider_timeout_does_not_start_overlapping_retries(self):
        from app.services.one_click_recovery import attempt, valid_image
        from app.services.one_click_video import RunStore
        source = Path(__file__).resolve().parents[1] / "app/web/static/img/icon-256.png"
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                async def decode_real_file():
                    return await asyncio.to_thread(valid_image, source)
                with self.assertRaises(ValueError):
                    asyncio.run(attempt(store, run, "images", "Đọc ảnh", decode_real_file, timeout=1e-12, delay=0))
                self.assertEqual(len(store.read(run["id"], 1)["stages"][3]["attempts"]), 1)

    def test_recovery_render_rejects_missing_real_narration(self):
        from app.services.one_click_recovery import render_simple_video
        with tempfile.TemporaryDirectory() as folder, self.assertRaises((ValueError, FileNotFoundError)):
            render_simple_video({"voice_audio_path": str(Path(folder) / "missing.mp3"),
                                 "voice_duration": 4, "timeline_images": [], "subtitle_cues": []},
                                Path(folder) / "out.mp4")


if __name__ == "__main__":
    unittest.main()
