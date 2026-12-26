import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class OneClickOptimizationContracts(unittest.TestCase):
    def test_voice_readiness_blocks_when_downloaded_local_engine_reports_error(self):
        from app.services import readiness

        with tempfile.TemporaryDirectory() as folder, \
             patch.object(readiness, "settings", SimpleNamespace(outputs_dir=Path(folder))), \
             patch.object(readiness, "_tool_ready", return_value=True), \
             patch.object(readiness, "SessionLocal") as sessions, \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[{"provider": "local"}]), \
             patch("app.services.voice_studio.get_default_video_voice", return_value="vieneu:Hải Đăng"), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "vieneu"}), \
             patch("app.services.voice_studio.engine_status", return_value={
                 "installed": True, "downloaded": True, "loaded": False,
                 "error": "ONNX inference failed",
             }):
            sessions.return_value.__enter__.return_value.execute = MagicMock()
            result = readiness.build_readiness("voice")

        check = next(item for item in result["checks"] if item["key"] == "saved_voice")
        self.assertEqual(check["status"], "blocked")

    def test_one_click_srt_preflight_blocks_when_downloaded_local_engine_reports_error(self):
        from app.services import readiness

        with tempfile.TemporaryDirectory() as folder, \
             patch.object(readiness, "settings", SimpleNamespace(outputs_dir=Path(folder))), \
             patch.object(readiness, "_tool_ready", return_value=True), \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[{"provider": "local"}]), \
             patch("app.services.one_click_recovery.voice_candidates", return_value=[]), \
             patch("app.services.one_click_recovery.configured_images", return_value=[{"engine": "flow", "model": "m"}]), \
             patch("app.services.voice_studio.list_voices", return_value=[]), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "vieneu"}), \
             patch("app.services.voice_studio.engine_status", return_value={
                 "installed": True, "downloaded": True, "loaded": False,
                 "error": "ONNX inference failed",
             }):
            result = readiness.build_one_click_preflight(
                db=None,
                post=SimpleNamespace(id=41, deleted_at=None, media_items=[]),
                user=SimpleNamespace(id=1, role_slug="admin"),
                config={"language": "vi", "aspect_ratio": "9:16"},
                saved={"voice_key": "vieneu:Hải Đăng", "image": {"engine": "flow", "model": "m"},
                       "studio": {"objects": []}, "studio_warning": None},
                image_source="saved",
            )

        check = next(item for item in result["checks"] if item["key"] == "srt_capability")
        self.assertEqual(check["status"], "blocked")

    def test_preflight_checks_include_actionable_fix_metadata(self):
        from app.services import readiness

        with patch.object(readiness, "_tool_ready", return_value=True), \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[{"provider": "local"}]), \
             patch("app.services.voice_studio.list_voices", return_value=[{
                 "key": "edge:vi-VN-HoaiMyNeural", "lang": "vi", "engine": "edge"
             }]), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "edge"}), \
             patch("app.services.one_click_recovery.configured_images", return_value=[{"engine": "flow", "model": "m"}]):
            result = readiness.build_one_click_preflight(
                db=None,
                post=SimpleNamespace(deleted_at=None, media_items=[]),
                user=SimpleNamespace(id=1, role_slug="admin"),
                config={"language": "vi", "aspect_ratio": "9:16"},
                saved={"voice_key": "edge:vi-VN-HoaiMyNeural", "image": {"engine": "flow", "model": "m"},
                       "studio": {"objects": []}, "studio_warning": None},
                image_source="saved",
            )
        for check in result["checks"]:
            self.assertIn("action", check)
            self.assertIn("action_label", check)

    def test_missing_srt_lists_three_non_silent_recovery_choices(self):
        from app.services import readiness

        with patch.object(readiness, "_tool_ready", return_value=True), \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[{"provider": "local"}]), \
             patch("app.services.voice_studio.list_voices", return_value=[{
                 "key": "profile:8", "lang": "vi", "engine": "clone"
             }]), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "unknown"}), \
             patch("app.services.one_click_recovery.configured_images", return_value=[{"engine": "flow", "model": "m"}]):
            result = readiness.build_one_click_preflight(
                db=None,
                post=SimpleNamespace(id=41, deleted_at=None, media_items=[]),
                user=SimpleNamespace(id=1, role_slug="admin"),
                config={"language": "vi", "aspect_ratio": "9:16"},
                saved={"voice_key": "profile:8", "image": {"engine": "flow", "model": "m"},
                       "studio": {"objects": []}, "studio_warning": None},
                image_source="saved",
            )
        check = next(item for item in result["checks"] if item["key"] == "srt_capability")
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(len(check["alternatives"]), 3)
        self.assertIn("không tự đổi giọng", check["message"])


    def test_anonymous_pollinations_fallback_counts_as_text_ai_for_readiness(self):
        from app.services import readiness

        candidate = {"provider": "pollinations", "api_key": "", "model": "openai"}
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(readiness, "settings", SimpleNamespace(outputs_dir=Path(folder))), \
             patch.object(readiness, "_tool_ready", return_value=True), \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[candidate]), \
             patch("app.services.voice_studio.get_default_video_voice", return_value="edge:vi-VN-HoaiMyNeural"), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "edge"}), \
             patch("app.services.readiness.SessionLocal") as sessions:
            sessions.return_value.__enter__.return_value.execute = MagicMock()
            result = readiness.build_readiness("one_click")
        check = next(item for item in result["checks"] if item["key"] == "ai_config")
        self.assertEqual(check["status"], "passed")

    def test_anonymous_pollinations_fallback_counts_as_text_ai_for_one_click_preflight(self):
        from app.services import readiness

        with patch.object(readiness, "_tool_ready", return_value=True), \
             patch("app.services.ai_key_router.resolve_candidates", return_value=[
                 {"provider": "pollinations", "api_key": "", "model": "openai"}
             ]), \
             patch("app.services.one_click_recovery.voice_candidates", return_value=[{"provider": "edge"}]), \
             patch("app.services.one_click_recovery.configured_images", return_value=[{"engine": "flow", "model": "m"}]), \
             patch("app.services.voice_studio.list_voices", return_value=[{"key": "edge:vi-VN-HoaiMyNeural", "lang": "vi", "engine": "edge"}]), \
             patch("app.services.voice_studio.resolve_voice", return_value={"type": "edge"}):
            result = readiness.build_one_click_preflight(
                db=None,
                post=SimpleNamespace(id=41, deleted_at=None, media_items=[]),
                user=SimpleNamespace(id=1, role_slug="admin"),
                config={"language": "vi", "aspect_ratio": "9:16"},
                saved={"voice_key": "edge:vi-VN-HoaiMyNeural", "image": {"engine": "flow", "model": "m"},
                       "studio": {"objects": []}, "studio_warning": None},
                image_source="saved",
            )
        check = next(item for item in result["checks"] if item["key"] == "ai_config")
        self.assertEqual(check["status"], "passed")

    def test_stage_can_update_in_memory_without_manifest_write(self):
        from app.services.one_click_video import RunStore

        with tempfile.TemporaryDirectory() as folder, patch("app.services.job_registry.register"), \
             patch("app.services.job_registry.observe"):
            store = RunStore(Path(folder) / "runs")
            run = {"id": "a" * 32, "user_id": 1, "post_id": 2, "status": "running",
                   "stages": [{"key": "images", "status": "pending", "outputs": {}}]}
            store.save(run)
            before = (store.folder(run["id"]) / "manifest.json").read_text(encoding="utf-8")
            store.stage(run, "images", "running", message="Cảnh 1", persist=False)
            after = (store.folder(run["id"]) / "manifest.json").read_text(encoding="utf-8")
            self.assertEqual(before, after)
            self.assertEqual(run["stages"][0]["message"], "Cảnh 1")

    def test_scene_attempts_defer_redundant_saves_but_keep_recovery_notices(self):
        from app.services.one_click_video import _DeferredAttemptStore
        store = SimpleNamespace(save=lambda run: self.fail("attempt progress should be coalesced"),
                                notice=lambda run, key, message: (run, key, message))
        deferred = _DeferredAttemptStore(store)
        run = {"id": "a" * 32}
        self.assertIsNone(deferred.save(run))
        self.assertEqual(deferred.notice(run, "images", "fallback"), (run, "images", "fallback"))

    def test_retry_admission_rejection_restores_manifest_to_retryable_state(self):
        import asyncio
        from fastapi import HTTPException
        from app.web.routes import one_click

        run = {
            "id": "f" * 32,
            "post_id": 7,
            "user_id": 3,
            "status": "failed",
            "error": "previous provider error",
            "settings": {"allow_fallbacks": True, "voice_key": "saved-voice"},
            "stages": [{"key": "script", "status": "failed", "outputs": {}}],
        }
        state = {"status": "failed", "resume_count": 0}
        saved = {"allow_fallbacks": True, "voice_key": "newly-read-voice"}
        persisted = []

        def reject_before_start(coro, **kwargs):
            coro.close()
            raise RuntimeError("Hàng đợi tác vụ nền đã đầy")

        async def exercise():
            with patch.object(one_click, "owned_run", return_value=run), \
                 patch.object(one_click.job_registry, "register"), \
                 patch.object(one_click.job_registry, "get", return_value=state), \
                 patch.object(one_click.job_registry, "claim"), \
                 patch.object(one_click.job_registry, "rollback_claim") as rollback_claim, \
                 patch.object(one_click, "saved_run_settings", return_value=saved), \
                 patch.object(one_click.flow, "RunStore") as store, \
                 patch.object(one_click.flow, "TASKS", {}), \
                 patch.object(one_click, "spawn", side_effect=reject_before_start):
                store.return_value.save.side_effect = lambda value: persisted.append(
                    (value["status"], value.get("error"), value.get("settings"))
                )
                with self.assertRaises(HTTPException) as caught:
                    await one_click.retry(
                        run["id"],
                        SimpleNamespace(id=3),
                        db=object(),
                        req=None,
                    )
                self.assertEqual(caught.exception.status_code, 503)
                rollback_claim.assert_called_once_with(
                    one_click.job_registry.job_key("one_click", run["id"]), state
                )

        asyncio.run(exercise())
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error"], "previous provider error")
        self.assertEqual(run["settings"], {"allow_fallbacks": True, "voice_key": "saved-voice"})
        self.assertEqual(persisted[-1], ("failed", "previous provider error", run["settings"]))

    def test_image_worker_count_is_bounded_by_configured_limit(self):
        import asyncio
        from app.services.one_click_video import IMAGE_CONCURRENCY, gather_bounded
        self.assertEqual(IMAGE_CONCURRENCY, 2)

        async def check():
            active = 0
            high_water = 0

            async def work(value):
                nonlocal active, high_water
                active += 1
                high_water = max(high_water, active)
                await asyncio.sleep(0.01)
                active -= 1
                return value

            results = await gather_bounded((lambda value=value: work(value) for value in range(6)), IMAGE_CONCURRENCY)
            self.assertEqual(results, list(range(6)))
            self.assertLessEqual(high_water, IMAGE_CONCURRENCY)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
