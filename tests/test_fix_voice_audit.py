import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import settings
from app.services import voice_studio
from app.services.proc import FFMPEG_BIN
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


def _make_non_silent_audio(path: Path) -> bytes:
    """Create a real, decodable, non-silent WAV fixture through the bundled FFmpeg."""
    result = subprocess.run(
        [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=4", "-c:a", "pcm_s16le", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0 or not path.is_file() or path.stat().st_size == 0:
        raise AssertionError(f"Could not create real WAV test fixture: {result.stderr}")
    return path.read_bytes()


class TestVoiceAuditFixes(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.voice_dir = Path(tempfile.mkdtemp())
        self.audio_bytes = _make_non_silent_audio(self.voice_dir / "sample.wav")

    def tearDown(self):
        from app.main import app
        app.dependency_overrides.clear()
        self.harness.teardown()
        import shutil
        shutil.rmtree(self.voice_dir, ignore_errors=True)

    def _upload(self, client, **overrides):
        data = {
            "name": "Newsroom Voice",
            "speaker_name": "Speaker Name",
            "gender": "female",
            "consent_note": "Speaker explicitly agreed to the newsroom voice clone.",
            "consent_confirmed": "true",
            "is_shared": "false",
        }
        data.update(overrides)
        with patch("app.services.voice_studio._voices_dir", return_value=self.voice_dir):
            return client.post(
                "/api/voice/profiles",
                data=data,
                files={"audio": ("sample.wav", self.audio_bytes, "audio/wav")},
            )

    def test_profile_display_name_is_saved_separately_from_speaker_name(self):
        editor = create_test_client(self.harness, as_user_id=2)
        response = self._upload(editor)

        self.assertEqual(response.status_code, 200, response.text)
        profile = response.json()["profile"]
        self.assertEqual(profile["name"], "Newsroom Voice")
        self.assertEqual(profile["speaker_name"], "Speaker Name")

    def test_clone_creation_requires_server_side_consent_confirmation(self):
        editor = create_test_client(self.harness, as_user_id=2)
        response = self._upload(editor, consent_confirmed="false", consent_note="")

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("xác nhận đồng ý", response.text.lower())

    def test_editor_cannot_create_or_update_a_shared_clone(self):
        editor = create_test_client(self.harness, as_user_id=2)
        create_response = self._upload(editor, is_shared="true")
        self.assertEqual(create_response.status_code, 403, create_response.text)

        private_response = self._upload(editor)
        self.assertEqual(private_response.status_code, 200, private_response.text)
        profile_id = private_response.json()["profile"]["id"]
        update_response = editor.post(
            f"/api/voice/profiles/{profile_id}/update",
            json={"name": "Newsroom Voice", "is_shared": True},
        )
        self.assertEqual(update_response.status_code, 403, update_response.text)
        self.assertFalse(update_response.json().get("ok", True))

    def test_private_clone_cannot_be_selected_as_system_video_default(self):
        from app.models import VoiceProfile
        profile = VoiceProfile(
            name="Private Clone",
            speaker_name="Private Speaker",
            gender="female",
            reference_path=str(self.voice_dir / "sample.wav"),
            reference_seconds=4,
            is_shared=False,
            created_by_id=2,
        )
        db = self.harness.get_session()
        try:
            db.add(profile)
            db.commit()
            profile_id = profile.id
        finally:
            db.close()

        admin = create_test_client(self.harness, as_user_id=1)
        response = admin.post("/api/voice/default", json={"voice_key": f"profile:{profile_id}"})

        self.assertEqual(response.status_code, 422, response.text)

    def test_invalid_or_out_of_range_reference_duration_is_rejected(self):
        for duration in (0.0, float(settings.VOICE_REF_MAX_SECONDS) + 1):
            editor = create_test_client(self.harness, as_user_id=2)
            with self.subTest(duration=duration), \
                    patch("app.services.voice_studio._voices_dir", return_value=self.voice_dir), \
                    patch("app.services.voice_studio._probe_audio_duration", return_value=duration):
                response = editor.post(
                    "/api/voice/profiles",
                    data={
                        "name": "Bad Sample",
                        "speaker_name": "Speaker",
                        "consent_note": "Speaker agreed to the newsroom voice clone.",
                        "consent_confirmed": "true",
                    },
                    files={"audio": ("sample.wav", self.audio_bytes, "audio/wav")},
                )
            self.assertEqual(response.status_code, 400, response.text)

    def test_reference_upload_size_limit_is_enforced_by_route(self):
        editor = create_test_client(self.harness, as_user_id=2)
        with patch.object(settings, "VOICE_REF_MAX_UPLOAD_MB", 0):
            response = editor.post(
                "/api/voice/profiles",
                data={
                    "name": "Oversized Sample",
                    "speaker_name": "Speaker",
                    "consent_note": "Speaker agreed to the newsroom voice clone.",
                    "consent_confirmed": "true",
                },
                files={"audio": ("sample.wav", self.audio_bytes, "audio/wav")},
            )

        self.assertEqual(response.status_code, 413, response.text)

    def test_voice_job_endpoint_rejects_text_over_the_server_limit(self):
        editor = create_test_client(self.harness, as_user_id=2)
        with patch.object(settings, "VOICE_MAX_TEXT_CHARS", 10), \
                patch("app.services.voice_studio.start_job") as start_job:
            response = editor.post(
                "/api/voice/jobs",
                json={"text": "x" * 11, "voice_key": "edge:vi-VN-HoaiMyNeural"},
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("10 ký tự", response.text)
        start_job.assert_not_called()

    def test_default_video_voice_dropdown_hides_private_clones(self):
        from app.models import VoiceProfile
        profile = VoiceProfile(
            name="Private Clone Hidden From Default",
            speaker_name="Private Speaker",
            gender="female",
            reference_path=str(self.voice_dir / "sample.wav"),
            reference_seconds=4,
            is_shared=False,
            created_by_id=2,
        )
        db = self.harness.get_session()
        try:
            db.add(profile)
            db.commit()
            profile_id = profile.id
        finally:
            db.close()

        admin = create_test_client(self.harness, as_user_id=1)
        page = admin.get("/voice?tab=studio")

        self.assertEqual(page.status_code, 200)
        start = page.text.index('id="default-voice"')
        end = page.text.index("</select>", start)
        self.assertNotIn(f"profile:{profile_id}", page.text[start:end])

    def test_voice_status_keeps_private_clones_out_of_default_voice_choices(self):
        from app.models import VoiceProfile

        profile = VoiceProfile(
            name="Private Clone Excluded From Refreshed Default",
            speaker_name="Private Speaker",
            gender="female",
            reference_path=str(self.voice_dir / "sample.wav"),
            reference_seconds=4,
            is_shared=False,
            created_by_id=2,
        )
        db = self.harness.get_session()
        try:
            db.add(profile)
            db.commit()
            profile_id = profile.id
        finally:
            db.close()

        admin = create_test_client(self.harness, as_user_id=1)
        response = admin.get("/api/voice/status")

        self.assertEqual(response.status_code, 200, response.text[:500])
        payload = response.json()
        self.assertIn(f"profile:{profile_id}", {voice["key"] for voice in payload["voices"]})
        self.assertNotIn(
            f"profile:{profile_id}",
            {voice["key"] for voice in payload["default_video_voices"]},
        )


class TestVoicePreviewCache(unittest.IsolatedAsyncioTestCase):
    async def test_preview_cache_key_includes_speed_and_expressiveness(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            async def synthesize(_text, _voice, output_path, **_kwargs):
                output_path.write_bytes(b"preview")
                return True

            with patch("app.services.voice_studio._voices_dir", return_value=output_dir), \
                    patch("app.services.voice_studio.synthesize_to_file", new_callable=AsyncMock, side_effect=synthesize) as mocked:
                first = await voice_studio.render_preview("edge:test", "Same preview text", speed=1.0, expressiveness=0.5)
                second = await voice_studio.render_preview("edge:test", "Same preview text", speed=1.4, expressiveness=0.9)

        self.assertNotEqual(first, second)
        self.assertEqual(mocked.await_count, 2)

    async def test_preview_synthesizes_only_the_advertised_first_240_characters(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            text = "A" * 9000

            async def synthesize(_text, _voice, output_path, **_kwargs):
                output_path.write_bytes(b"preview")
                return True

            with patch("app.services.voice_studio._voices_dir", return_value=output_dir), \
                    patch("app.services.voice_studio.synthesize_to_file", new_callable=AsyncMock, side_effect=synthesize) as mocked:
                await voice_studio.render_preview("edge:test", text)

        self.assertEqual(mocked.await_args.args[0], text[:240])

    def test_voice_output_retention_removes_expired_audio_and_preview_cache_only(self):
        import os
        import shutil
        from datetime import datetime, timedelta, timezone
        from app.models import VoiceJob
        from app.services.maintenance_service import prune_old_voice_outputs

        harness = IsolatedDatabaseHarness()
        # Cleanup is deliberately limited to files owned by the configured data
        # root, so keep this isolated fixture below that root.
        voice_dir = Path(tempfile.mkdtemp(prefix="voice-retention-", dir=settings.data_dir))
        db = harness.get_session()
        now = datetime.now(timezone.utc)
        old_job_path = voice_dir / "voice_job_9001.mp3"
        fresh_job_path = voice_dir / "voice_job_9002.mp3"
        protected_job_path = voice_dir / "voice_job_9003.mp3"
        old_preview = voice_dir / "preview_old.mp3"
        fresh_preview = voice_dir / "preview_fresh.mp3"
        protected_reference = voice_dir / "profile_sample.wav"
        for path in (old_job_path, fresh_job_path, protected_job_path, old_preview, fresh_preview, protected_reference):
            path.write_bytes(b"audio")
        old_time = (now - timedelta(days=31)).timestamp()
        os.utime(old_job_path, (old_time, old_time))
        os.utime(old_preview, (old_time, old_time))
        old_job = VoiceJob(
            id=9001,
            user_id=2,
            voice_key="edge:test",
            text="Old output",
            status="done",
            output_path=str(old_job_path),
            finished_at=now - timedelta(days=31),
        )
        fresh_job = VoiceJob(
            id=9002,
            user_id=2,
            voice_key="edge:test",
            text="Recent output",
            status="done",
            output_path=str(fresh_job_path),
            finished_at=now - timedelta(days=2),
        )
        malformed_relative_job = VoiceJob(
            id=9003,
            user_id=2,
            voice_key="edge:test",
            text="Keep unrelated file",
            status="done",
            output_path="other-folder/voice_job_9003.mp3",
            finished_at=now - timedelta(days=31),
        )
        db.add_all([old_job, fresh_job, malformed_relative_job])
        db.commit()

        try:
            result = prune_old_voice_outputs(db, keep_days=30, now=now, voice_dir=voice_dir)
            db.expire_all()
            self.assertFalse(old_job_path.exists())
            self.assertFalse(old_preview.exists())
            self.assertTrue(fresh_job_path.exists())
            self.assertTrue(protected_job_path.exists())
            self.assertTrue(fresh_preview.exists())
            self.assertTrue(protected_reference.exists())
            self.assertIsNone(db.query(VoiceJob).filter_by(id=9001).one().output_path)
            self.assertEqual(db.query(VoiceJob).filter_by(id=9002).one().output_path, str(fresh_job_path))
            self.assertEqual(
                db.query(VoiceJob).filter_by(id=9003).one().output_path,
                "other-folder/voice_job_9003.mp3",
            )
            self.assertEqual(result["voice_jobs_removed"], 1)
            self.assertEqual(result["previews_removed"], 1)
        finally:
            db.close()
            harness.teardown()
            shutil.rmtree(voice_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
