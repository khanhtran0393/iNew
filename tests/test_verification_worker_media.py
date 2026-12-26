import os
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from app.config import resolve_media_path
from app.database import SessionLocal
from app.models import LipsyncJob
from app.services.proc import probe_media
from app.services import verification_worker


class TestVerificationWorkerMedia(unittest.TestCase):
    def test_completed_lipsync_output_is_probed_as_real_media(self):
        with SessionLocal() as db:
            jobs = db.query(LipsyncJob).filter_by(status="completed").order_by(LipsyncJob.id.desc()).all()
            expected = next(
                (
                    resolve_media_path(job.output_path or "", media_only=True)
                    for job in jobs
                    if job.output_path
                    and Path(job.output_path).suffix.lower() in {".mp4", ".mp3", ".wav", ".m4a"}
                    and resolve_media_path(job.output_path, media_only=True) is not None
                ),
                None,
            )
            if expected is None:
                self.skipTest("Requires an existing completed LipsyncJob with a readable media output")

            collect_assets = getattr(verification_worker, "_collect_real_media_assets", None)
            self.assertTrue(
                callable(collect_assets),
                "verification must consider completed LipsyncJob outputs",
            )
            assets = collect_assets(db, resolve_media_path)

        self.assertIn(expected, assets)
        self.assertTrue(probe_media(expected).get("streams"))


if __name__ == "__main__":
    unittest.main()
