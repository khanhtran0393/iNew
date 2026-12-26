import asyncio
import json
import subprocess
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


class OneClickContracts(unittest.TestCase):
    def test_completed_export_reports_missing_file_and_can_rerender_from_prepared_project(self):
        from app.services.one_click_video import RunStore, export_availability
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                prepared = store.artifact(run, "05-studio.json", "{}")
                run.update({"status": "done", "prepared_path": prepared,
                            "result": {"file_path": str(Path(folder) / "removed.mp4")}})
                self.assertEqual(export_availability(run), {
                    "available": False,
                    "can_rerender": True,
                    "note": "Đầu ra đã lưu trong lịch sử nhưng tệp video hiện không còn trên máy.",
                })

    def test_completed_export_with_existing_file_is_available(self):
        from app.services.one_click_video import export_availability
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            path.write_bytes(b"video")
            run = {"status": "done", "prepared_path": str(Path(folder) / "05-studio.json"),
                   "result": {"file_path": str(path)}}
            state = export_availability(run)
            self.assertTrue(state["available"])
            self.assertFalse(state["can_rerender"])
            self.assertIsNone(state["note"])
    def test_start_reuses_prepared_or_rendering_run_for_same_owner_and_post(self):
        from app.services.one_click_video import RunStore
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                for status in ("prepared", "rendering"):
                    run["status"] = status
                    store.save(run)
                    self.assertEqual(store.find_active(6874, 1)["id"], run["id"])
                    self.assertIsNone(store.find_active(6874, 2))
                    self.assertIsNone(store.find_active(6875, 1))
                run["status"] = "done"
                store.save(run)
                self.assertIsNone(store.find_active(6874, 1))

    def test_chinese_word_boundary_spaces_do_not_change_narration(self):
        from app.services.one_click_video import align_scenes_to_srt
        self.assertEqual(align_scenes_to_srt(
            [{"spoken_text": "今天北京发布新闻。"}, {"spoken_text": "明天继续。"}],
            [{"start": 0, "end": 3, "text": "今天 北京 发布 新闻。"},
             {"start": 3, "end": 5, "text": "明天 继续。"}], 5), [(0, 3), (3, 5)])

    def test_saved_aspect_kept_until_studio_remaps_original_coordinates(self):
        from app.services.one_click_video import merge_auto_project
        data = {"aspect_ratio": "9:16", "language": "vi", "voice_key": "edge:vi-VN-NamMinhNeural",
                "voice_speed": 1, "voiceover": "Lời bình", "voice_audio_path": "voice.mp3",
                "voice_duration": 8, "timeline_images": [], "subtitle_cues": [],
                "subtitles_srt": "", "headline": "Tiêu đề"}
        saved = {"aspect": "16:9", "objects": [{"left": 1800, "top": 900}]}
        result = merge_auto_project(saved, data)
        self.assertEqual(result["aspect"], "16:9")
        self.assertEqual(result["objects"], saved["objects"])

    def test_studio_scene_layers_keep_saved_background_color(self):
        from PIL import Image
        from app.services.video_editor_service import render_custom_edited_video
        from app.services.proc import FFMPEG_BIN
        source = Path(__file__).resolve().parents[1] / "app/web/static/img/icon-256.png"
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "saved-background.mp4"
            render_custom_edited_video({"output_path": out, "aspect_ratio": "9:16", "studio_canvas": True,
                "background_source": "color", "background_color": "#ff0000",
                "layers": [{"png": str(source), "x": 420, "y": 600, "start": 0, "end": .4}],
                "scene_timeline": [{"path": str(source), "start": 0, "end": .4}]})
            frame = Path(folder) / "frame.png"
            subprocess.run([FFMPEG_BIN, "-v", "error", "-y", "-i", str(out), "-frames:v", "1", str(frame)],
                           check=True, capture_output=True)
            with Image.open(frame) as image:
                red, green, blue = image.convert("RGB").getpixel((20, 20))
            self.assertGreater(red, 245)
            self.assertLess(green + blue, 10)

    def test_scene_alignment_rejects_invalid_srt_ranges(self):
        from app.services.one_click_video import align_scenes_to_srt
        for cues in ([{"start": -1, "end": 2, "text": "Một"}],
                     [{"start": 0, "end": 6, "text": "Một"}],
                     [{"start": 0, "end": float("nan"), "text": "Một"}],
                     [{"start": 0, "end": 0, "text": "Một"}]):
            with self.subTest(cues=cues), self.assertRaises(ValueError):
                align_scenes_to_srt([{"spoken_text": "Một"}], cues, 5)

    def test_retry_clears_stale_error_message_in_running_stage(self):
        from app.services.one_click_video import RunStore
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                store.stage(run, "voice", "running")
                store.fail(run, "TTS thất bại")
                store.stage(run, "voice", "running")
                voice_stage = store.read(run["id"], 1)["stages"][1]
                self.assertNotIn("message", voice_stage)

    def test_scene_alignment_rejects_paraphrases_and_omitted_narration(self):
        from app.services.one_click_video import align_scenes_to_srt
        with self.assertRaisesRegex(ValueError, "giữ nguyên"):
            align_scenes_to_srt([{"spoken_text": "Nội dung đã viết lại"}],
                                [{"start": 0, "end": 4, "text": "Lời đọc thực tế khác hoàn toàn"}], 4)

    def test_retry_reuses_only_completed_existing_artifacts(self):
        from app.services.one_click_video import RunStore
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                artifact = store.artifact(run, "script.md", "Kịch bản đã lưu từ bước trước")
                store.stage(run, "script", "done", {"script": artifact})
                self.assertEqual(store.completed_artifact(run, "script", "script"), Path(artifact))
                store.stage(run, "script", "running")
                self.assertIsNone(store.completed_artifact(run, "script", "script"))

    def test_studio_export_does_not_add_an_unsaved_newsroom_banner(self):
        from PIL import Image
        from app.services.video_editor_service import render_custom_edited_video
        from app.services.proc import FFMPEG_BIN
        source = Path(__file__).resolve().parents[1] / "app/web/static/img/icon-256.png"
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "frame.mp4"
            render_custom_edited_video({"output_path": out, "aspect_ratio": "1:1", "layers": [],
                "scene_timeline": [{"path": str(source), "start": 0, "end": 0.4}]})
            frame = Path(folder) / "frame.png"
            subprocess.run([FFMPEG_BIN, "-v", "error", "-y", "-i", str(out), "-frames:v", "1", str(frame)],
                           check=True, capture_output=True)
            with Image.open(frame) as image, Image.open(source) as original:
                got = image.convert("RGB").getpixel((540, 80))
                wanted = original.convert("RGB").resize((1080, 1080)).getpixel((540, 80))
            self.assertLess(sum(abs(a-b) for a, b in zip(got, wanted)), 55,
                            "Studio export added a default banner that is absent from the saved canvas")

    def test_studio_bootstrap_has_configuration_required_by_actual_editor(self):
        from app.services.one_click_video import studio_config
        from app.models import RawPost
        cfg = studio_config(RawPost(id=6874, title="Bản tin", original_text="Nội dung"), "vi", {})
        self.assertEqual(cfg["post_id"], 6874)
        self.assertEqual(cfg["frame_sizes"]["9:16"], (1080, 1920))
        self.assertEqual(cfg["languages"][0]["labels"]["source"], "Nguồn")
        self.assertEqual(cfg["post_photos"], [])
        self.assertEqual(cfg["texts"]["headline"], "Bản tin")

    def test_invalid_preferences_are_rejected_instead_of_silently_using_defaults(self):
        from app.services.one_click_video import normalize_preferences
        for values in ({"custom_minutes": float("nan")}, {"aspect_ratio": "invalid"},
                       {"language": "unknown"}, {"headline_style": "unknown"}):
            with self.assertRaises(ValueError):
                normalize_preferences(values)

    def test_local_voice_synthesis_contract_accepts_subtitle_path(self):
        """Strict one-click must be able to request SRT from the local voice engine."""
        import inspect
        from app.services import voice_studio

        self.assertIn("subtitle_path", inspect.signature(
            voice_studio._synthesize_vieneu_blocking_locked
        ).parameters)
        self.assertIn("subtitle_path", inspect.signature(
            voice_studio._synthesize_vieneu_blocking
        ).parameters)

    def test_vieneu_subtitles_use_cumulative_measured_audio_samples(self):
        """SRT cue times must follow real chunk sample counts after synthesis."""
        from app.services.video_remixer import parse_srt_subtitles
        from app.services.voice_studio import _write_measured_segment_srt

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "voice.srt"
            _write_measured_segment_srt(
                ["Câu thứ nhất giữ nguyên.", "Câu thứ hai cũng giữ nguyên."],
                [48_000, 96_000],
                48_000,
                output,
            )
            cues = parse_srt_subtitles(output.read_text(encoding="utf-8"))

        self.assertEqual(cues, [
            {"start": 0.0, "end": 1.0, "text": "Câu thứ nhất giữ nguyên."},
            {"start": 1.0, "end": 3.0, "text": "Câu thứ hai cũng giữ nguyên."},
        ])

    def test_one_click_error_detail_is_serialized_for_the_browser(self):
        """Structured readiness errors must not become JavaScript [object Object]."""
        for relative in ("app/web/static/js/one_click.js", "source/app/web/static/js/one_click.js"):
            script = (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")
            self.assertIn("const detail = data.error ?? data.detail;", script)
            self.assertIn("JSON.stringify(detail)", script)

    def test_source_photo_recovery_is_available_for_any_saved_image_engine(self):
        """The recovery action is gated by backend capability, not a provider name."""
        for relative in ("app/web/static/js/one_click.js", "source/app/web/static/js/one_click.js"):
            script = (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")
            self.assertIn("run.capabilities?.source_photo_retry === true", script)
            self.assertNotIn("run.settings?.image?.engine === 'flow' && run.capabilities?.source_photo_retry === true", script)

    def test_one_click_start_uses_per_run_image_source_preflight(self):
        """The source choice must be checked for this post before Start can run."""
        root = Path(__file__).resolve().parents[1]
        for relative in ("app/web/templates/post_detail.html", "source/app/web/templates/post_detail.html"):
            template = (root / relative).read_text(encoding="utf-8")
            self.assertIn('id="one-click-image-source"', template)
            self.assertIn('value="saved"', template)
            self.assertIn('value="source_photo"', template)
            self.assertIn('id="one-click-preflight-results"', template)
            self.assertIn('id="btn-full-auto"', template)
        for relative in ("app/web/static/js/one_click.js", "source/app/web/static/js/one_click.js"):
            script = (root / relative).read_text(encoding="utf-8")
            self.assertIn("/api/one-click/preflight", script)
            self.assertIn("const imageSource = selectedImageSource();", script)
            self.assertIn("image_source: imageSource", script)
            self.assertIn("image_source: preflight.requestImageSource", script)
            self.assertIn("button.disabled = !result.ok", script)


    def test_images_change_at_srt_boundaries_not_estimated_seconds(self):
        from app.services.one_click_video import align_scenes_to_srt
        scenes = [
            {"spoken_text": "Hà Nội công bố tuyến metro mới."},
            {"spoken_text": "Người dân tham vấn phương án tuyến."},
        ]
        cues = [
            {"start": 0.0, "end": 1.3, "text": "Hà Nội công bố"},
            {"start": 1.3, "end": 4.7, "text": "tuyến metro mới."},
            {"start": 4.7, "end": 6.2, "text": "Người dân tham vấn"},
            {"start": 6.2, "end": 9.0, "text": "phương án tuyến."},
        ]
        result = align_scenes_to_srt(scenes, cues, 9.0)
        self.assertEqual(result, [(0.0, 4.7), (4.7, 9.0)])

    def test_cannot_silently_drop_a_scene_when_not_enough_subtitle_cues(self):
        from app.services.one_click_video import align_scenes_to_srt
        with self.assertRaises(ValueError):
            align_scenes_to_srt([{"spoken_text": "Một"}, {"spoken_text": "Hai"}],
                                [{"start": 0, "end": 3, "text": "Một Hai"}], 3)

    def test_scene_cuts_follow_exact_srt_word_offsets(self):
        from app.services.one_click_video import align_scenes_to_srt
        scenes = [{"spoken_text": "Một hai."}, {"spoken_text": "Ba bốn."}]
        cues = [{"start": 0, "end": 1, "text": "Một"}, {"start": 1, "end": 3, "text": "hai."},
                {"start": 3, "end": 7, "text": "Ba"}, {"start": 7, "end": 9, "text": "bốn."}]
        self.assertEqual(align_scenes_to_srt(scenes, cues, 9), [(0.0, 3.0), (3.0, 9.0)])

    def test_auto_project_retains_saved_design_and_volumes(self):
        from app.services.one_click_video import merge_auto_project
        original = {"aspect": "16:9", "objects": [{"text": "Tòa soạn", "inewRole": "header"}],
                    "bg": {"fit": "contain", "scale": 1.4},
                    "voice": {"speed": 1.2, "voice_volume": 0.7, "original_volume": 0.0}}
        snapshot = json.dumps(original)
        result = merge_auto_project(original, {"aspect_ratio": "16:9", "language": "vi",
            "voice_key": "edge:vi-VN-NamMinhNeural", "voice_speed": 1.2, "voiceover": "Lời mới",
            "voice_audio_path": "voice.mp3", "voice_duration": 8, "timeline_images": [],
            "subtitle_cues": [], "subtitles_srt": "SRT", "headline": "Tít mới"})
        self.assertEqual(result["objects"], original["objects"])
        self.assertEqual(result["bg"], original["bg"])
        self.assertEqual(result["voice"]["voice_volume"], 0.7)
        self.assertEqual(result["voice"]["voice_key"], "edge:vi-VN-NamMinhNeural")
        self.assertEqual(json.dumps(original), snapshot)

    def test_failure_keeps_previous_stage_artifacts_and_blocks_later_steps(self):
        from app.services.one_click_video import RunStore
        with tempfile.TemporaryDirectory() as folder:
            with isolated_run_store(folder) as store:
                run = store.create(6874, 1, {})
                store.stage(run, "script", "done", outputs={"script": "script.md"})
                store.stage(run, "voice", "running")
                store.fail(run, "Giọng đã lưu không còn khả dụng")
                reloaded = store.read(run["id"], 1)
                self.assertEqual(reloaded["status"], "failed")
                self.assertEqual(reloaded["stages"][0]["outputs"]["script"], "script.md")
                self.assertEqual(reloaded["stages"][1]["status"], "failed")
                self.assertEqual(reloaded["stages"][2]["status"], "pending")
                with self.assertRaises(PermissionError):
                    store.read(run["id"], 2)

    def test_start_reuses_winner_after_concurrent_reservation_conflict(self):
        """A reservation race should reopen the winner in Studio, not return 409."""
        from types import SimpleNamespace
        from app.services import job_registry
        from app.web.routes import one_click

        config = {"language": "vi", "aspect_ratio": "9:16"}
        saved = {"voice_key": "edge:vi-VN-NamMinhNeural", "image": {"engine": "flow", "model": "m"},
                 "studio": {}, "studio_warning": None, "allow_fallbacks": False}
        active = {"id": "a" * 32, "post_id": 6874, "user_id": 5, "config": config,
                  "settings": {"voice_key": saved["voice_key"], "image": saved["image"],
                               "studio": saved["studio"], "allow_fallbacks": False}, "status": "running"}

        class RacingStore:
            def __init__(self):
                self.find_calls = 0
                self.create_calls = 0

            def find_active(self, post_id, user_id):
                self.find_calls += 1
                return None if self.find_calls == 1 else active

            def create(self, post_id, user_id, options):
                self.create_calls += 1
                job_registry.reserve_one_click("b" * 32, user_id, post_id)

        store = RacingStore()
        user = SimpleNamespace(id=5, role_slug="admin")
        request = one_click.StartRequest(post_id=6874, options={})
        with patch.object(one_click, "_one_click_inputs",
                          return_value=(SimpleNamespace(id=6874), config, saved, "saved")), \
             patch.object(one_click, "validate_preparation_settings"), \
             patch.object(one_click.flow, "RunStore", return_value=store), \
             patch("app.services.readiness.build_readiness", return_value={"ok": True}), \
             patch.object(job_registry, "reserve_one_click", side_effect=job_registry.JobConflict("winner exists")) as reserve, \
             patch.object(one_click, "spawn") as spawn:
            result = asyncio.run(one_click.start(request, user, db=None))

        self.assertTrue(result["success"])
        self.assertEqual(result["run_id"], active["id"])
        self.assertEqual(result["studio_url"], f"/editor/video?post_id=6874&run={active['id']}")
        self.assertEqual(store.find_calls, 2)
        self.assertEqual(store.create_calls, 1)
        self.assertEqual(reserve.call_count, 1)
        spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
