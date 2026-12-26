"""Real SQLite regression coverage for publication completion decisions."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AppSetting, PublishLog, PublishTarget, RawPost
from app.services import auto_publish_service as publisher


class TestAutoPublishOutcomes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="inew_publish_outcomes_")
        path = Path(self.temp_dir.name) / "publication.db"
        self.engine = create_engine(f"sqlite:///{path.as_posix()}")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.now = datetime(2026, 12, 6, 12, 0, 0)
        self.post = RawPost(title="Publication completion regression", original_text="Internal regression")
        self.target = PublishTarget(name="Configured publication target", platform="youtube", target_id="", updated_at=self.now)
        self.db.add_all([self.post, self.target])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def add_log(self, status, *, seconds=0):
        self.db.add(PublishLog(raw_post_id=self.post.id, publish_target_id=self.target.id,
                               status=status, created_at=self.now + timedelta(seconds=seconds)))
        self.db.commit()

    def completed(self):
        return publisher._completed_log_exists(self.db, self.post.id, self.target.id)

    def test_published_log_prevents_duplicate_after_configuration_changes(self):
        self.add_log("success", seconds=-60)
        self.assertTrue(self.completed())

    def test_old_manual_package_does_not_block_updated_channel(self):
        self.add_log("manual_ready", seconds=-1)
        self.assertFalse(self.completed())

    def test_manual_package_for_current_configuration_is_not_repeated(self):
        self.add_log("manual_ready")
        self.assertTrue(self.completed())

    def test_newest_manual_package_is_compared_with_channel_update(self):
        self.add_log("manual_ready", seconds=-30)
        self.add_log("manual_ready", seconds=1)
        self.assertTrue(self.completed())

    def test_processing_log_prevents_duplicate_even_after_configuration_update(self):
        self.add_log("processing", seconds=-60)
        self.assertTrue(self.completed())

    def test_checking_log_prevents_duplicate_even_after_configuration_update(self):
        self.add_log("checking", seconds=-60)
        self.assertTrue(self.completed())

    def test_failed_log_allows_bounded_retry(self):
        self.add_log("failed", seconds=-60)
        self.assertFalse(self.completed())

    def test_indeterminate_marker_still_blocks_when_manual_package_is_old(self):
        self.add_log("manual_ready", seconds=-60)
        self.db.add(AppSetting(key=f"{publisher._DISPATCH_MARKER_PREFIX}{self.post.id}:{self.target.id}",
                               value='{"state":"indeterminate"}'))
        self.db.commit()
        self.assertTrue(self.completed())

    def test_aware_configuration_timestamp_matches_naive_utc_log(self):
        self.add_log("manual_ready", seconds=-1)
        self.target.updated_at = self.now.replace(tzinfo=timezone.utc)
        self.assertFalse(self.completed())

    def test_incomplete_or_unknown_results_are_never_classified_as_published(self):
        cases = [None, {}, {"ok": True}, {"ok": True, "status": "pending"},
                 {"ok": True, "status": "uploading"}, {"ok": True, "status": "unknown"},
                 {"ok": False, "status": "success"}]
        for result in cases:
            with self.subTest(result=result):
                self.assertNotEqual(publisher._publication_result_status(result), "success")

    def test_explicit_completed_result_can_be_counted_as_published(self):
        self.assertEqual(publisher._publication_result_status({"ok": True, "status": "success"}), "success")

    def test_processing_and_checking_have_separate_processing_outcome(self):
        for status in ("processing", "checking", "pending", "uploading"):
            with self.subTest(status=status):
                self.assertEqual(publisher._publication_result_status({"ok": True, "status": status}), "processing")

    def test_manual_preparation_is_classified_separately_even_with_ok_false(self):
        self.assertEqual(publisher._publication_result_status({"ok": False, "status": "manual_ready"}), "manual_ready")


if __name__ == "__main__":
    unittest.main(verbosity=2)
