import asyncio
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from app.services import lipsync_service
from app.services.proc import FFMPEG_BIN
from tests.test_harness import IsolatedDatabaseHarness


class LipsyncAudioValidationTests(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.assets = Path(tempfile.mkdtemp(prefix="inew_lipsync_audio_test_"))
        self.avatar = self.assets / "avatar.png"
        Image.new("RGB", (64, 64), (32, 96, 160)).save(self.avatar)

    def tearDown(self):
        self.harness.teardown()
        shutil.rmtree(self.assets, ignore_errors=True)

    def test_silent_audio_cannot_be_saved_as_a_completed_lipsync_job(self):
        async def write_real_silent_audio(_text, _voice, output_path, speed=1.0):
            result = subprocess.run(
                [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "anullsrc=r=24000:cl=mono:d=4", "-c:a", "libmp3lame", str(output_path)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreater(Path(output_path).stat().st_size, 0)
            return True

        render_original = lipsync_service.render_talking_photo_clip

        async def render_small_test_video(photo, audio, output, width=64, height=64):
            return await render_original(photo, audio, output, width=width, height=height)

        with patch("app.services.voice_studio.synthesize_to_file", side_effect=write_real_silent_audio), \
             patch("app.services.tasks.spawn", side_effect=lambda coro, **_kwargs: asyncio.run(coro)), \
             patch.object(lipsync_service, "render_talking_photo_clip", side_effect=render_small_test_video) as render:
            job = lipsync_service.dispatch_lipsync_job(
                mode=lipsync_service.MODE_TALKING_PHOTO,
                avatar_path=str(self.avatar),
                source_media_path=str(self.avatar),
                text="Voice output must contain audible speech.",
                user_id=1,
            )

        db = self.harness.get_session()
        try:
            from app.models import LipsyncJob
            persisted = db.query(LipsyncJob).filter_by(id=job.id).one()
            self.assertEqual(persisted.status, "failed")
            self.assertIn("silent", (persisted.error_message or "").lower())
            self.assertIsNone(persisted.output_path)
            render.assert_not_awaited()
        finally:
            db.close()

    def test_integrity_report_flags_silent_lipsync_audio_and_preserves_signal_rows(self):
        from app.models import LipsyncJob
        from app.services.data_integrity import build_integrity_report

        media_dir = self.harness.data_root / "lipsync"
        media_dir.mkdir(parents=True, exist_ok=True)
        avatar = self.harness.data_root / "avatars" / "integrity_avatar.png"
        avatar.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.avatar, avatar)
        silent = media_dir / "silent.mp3"
        voiced = media_dir / "voiced.mp3"
        for destination, source in ((silent, "anullsrc=r=24000:cl=mono:d=1"),
                                    (voiced, "sine=frequency=440:duration=1")):
            result = subprocess.run(
                [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", source, "-c:a", "libmp3lame", str(destination)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

        db = self.harness.get_session()
        try:
            silent_job = LipsyncJob(source_media_path=str(avatar), audio_path=str(silent),
                                    mode="talking_photo", status="completed")
            voiced_job = LipsyncJob(source_media_path=str(avatar), audio_path=str(voiced),
                                    mode="talking_photo", status="completed")
            db.add_all((silent_job, voiced_job))
            db.commit()
            silent_id, voiced_id = silent_job.id, voiced_job.id
        finally:
            db.close()

        report = build_integrity_report(self.harness.db_path, root=self.harness.data_root,
                                        inspect_audio=True)
        checks = {row["lipsync_job_id"]: row for row in report["audio"]
                  if row.get("lipsync_job_id") is not None}
        self.assertEqual(checks[silent_id]["status"], "needs_audio_review")
        self.assertEqual(checks[voiced_id]["status"], "signal_detected")
        self.assertEqual(report["status"], "needs_review")

    def test_integrity_report_ignores_planned_audio_for_failed_lipsync(self):
        from app.models import LipsyncJob
        from app.services.data_integrity import build_integrity_report

        db = self.harness.get_session()
        try:
            failed = LipsyncJob(source_media_path=str(self.avatar),
                                audio_path=str(self.harness.data_root / "lipsync" / "never-created.mp3"),
                                status="failed")
            completed = LipsyncJob(source_media_path=str(self.avatar),
                                   audio_path=str(self.harness.data_root / "lipsync" / "completed-missing.mp3"),
                                   status="completed")
            db.add_all((failed, completed))
            db.commit()
            failed_id, completed_id = failed.id, completed.id
        finally:
            db.close()

        report = build_integrity_report(self.harness.db_path, root=self.harness.data_root)
        missing = {(item["table"], item["rowid"], item["column"])
                   for item in report["missing_references"]}
        self.assertNotIn(("lipsync_jobs", failed_id, "audio_path"), missing)
        self.assertIn(("lipsync_jobs", completed_id, "audio_path"), missing)


if __name__ == "__main__":
    unittest.main()
