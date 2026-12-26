import asyncio
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models import VoiceJob
from app.services import voice_studio
from tests.test_harness import IsolatedDatabaseHarness


class TestVoiceJobCancelCleanup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.voice_dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        self.harness.teardown()
        shutil.rmtree(self.voice_dir, ignore_errors=True)

    async def test_cancelled_job_does_not_leave_audio_written_by_worker(self):
        loop = asyncio.get_running_loop()
        worker_started = asyncio.Event()
        worker_finished = asyncio.Event()
        release_worker = threading.Event()
        db = self.harness.get_session()

        def blocking_synth(_text, _preset, _ref_audio, output_path, _speed, _temperature):
            loop.call_soon_threadsafe(worker_started.set)
            if not release_worker.wait(timeout=5):
                raise TimeoutError("Test did not release the synthesis worker")
            Path(output_path).write_bytes(b"late worker output")
            loop.call_soon_threadsafe(worker_finished.set)
            return True

        try:
            with patch("app.services.voice_studio._voices_dir", return_value=self.voice_dir), \
                    patch("app.services.voice_studio.resolve_voice", return_value={"type": "vieneu", "preset_name": "test"}), \
                    patch("app.services.voice_studio.vieneu_installed", return_value=True), \
                    patch("app.services.voice_studio._synthesize_vieneu_blocking", side_effect=blocking_synth), \
                    patch("app.services.voice_studio._verify_audio_file", return_value=(True, 1.0, "")):
                job = voice_studio.start_job(db, user_id=2, text="Tin thử nghiệm", voice_key="edge:test")
                output_path = self.voice_dir / f"voice_job_{job.id}.mp3"
                task = voice_studio._job_tasks[job.id]

                await asyncio.wait_for(worker_started.wait(), timeout=5)
                self.assertTrue(voice_studio.cancel_job(db, job.id))
                release_worker.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                await asyncio.wait_for(worker_finished.wait(), timeout=5)

            db.expire_all()
            persisted_job = db.query(VoiceJob).filter_by(id=job.id).one()
            self.assertEqual(persisted_job.status, "cancelled")
            self.assertFalse(
                output_path.exists(),
                "A cancelled job must remove audio written after its coroutine was cancelled",
            )
        finally:
            release_worker.set()
            db.close()

    async def test_shared_vieneu_engine_inference_is_serialized(self):
        active_calls = 0
        max_active_calls = 0
        guard = threading.Lock()

        def inference(*_args):
            nonlocal active_calls, max_active_calls
            with guard:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            time.sleep(0.05)
            with guard:
                active_calls -= 1
            return True

        with patch("app.services.voice_studio._synthesize_vieneu_blocking_locked", side_effect=inference):
            await asyncio.gather(
                asyncio.to_thread(voice_studio._synthesize_vieneu_blocking, "first", "voice", None, self.voice_dir / "a.mp3", 1.0),
                asyncio.to_thread(voice_studio._synthesize_vieneu_blocking, "second", "voice", None, self.voice_dir / "b.mp3", 1.0),
            )

        self.assertEqual(max_active_calls, 1, "VieNeu must serialize inference against its shared engine")


if __name__ == "__main__":
    unittest.main()
