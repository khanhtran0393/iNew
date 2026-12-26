"""Real HTTP checks for identifiers used to refresh one channel's result."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_publish_channels as publishing
from bs4 import BeautifulSoup


class PublishStatusFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = publishing.PublishChannelTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()

    def test_status_responses_identify_the_existing_channel_and_log(self):
        checks = self.fixture()
        target_id, _ = checks.create_accepted("youtube", target_id="")
        post_id, video_id, _, _ = checks.existing_video_for_post()
        payload = checks.reviewed_publication_payload(post_id, video_id, [target_id])
        response = checks.admin.post("/api/publish-video", json=payload)
        self.assertEqual(response.status_code, 200, response.text[:250])
        result = response.json()["results"][0]
        log_id = result["log_id"]
        # These are database preconditions for local feedback; they do not
        # represent an external provider response or a successful upload.
        for status in ("manual_ready", "checking", "pending", "uploading"):
            with self.subTest(status=status):
                with closing(sqlite3.connect(checks.database)) as db, db:
                    db.execute("UPDATE publish_logs SET status=? WHERE id=?", (status, log_id))
                response = checks.admin.post(f"/api/publish-logs/{log_id}/status", json={})
                self.assertEqual(response.status_code, 200, response.text[:250])
                refreshed = response.json()["result"]
                self.assertEqual(refreshed.get("log_id"), log_id,
                                 "Refreshing must identify which existing result to update")
                self.assertEqual(refreshed.get("target_id"), target_id)
                self.assertEqual(refreshed["status"], status)
                self.assertFalse(refreshed["success"])
                self.assertFalse(refreshed["url"])

    def test_actual_post_page_javascript_parses_after_status_feedback_changes(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("JavaScript runtime is required for syntax verification")
        checks = self.fixture()
        post_id, video_id, _, _ = checks.existing_video_for_post()
        response = checks.admin.get(f"/posts/{post_id}", params={"video_id": video_id})
        self.assertEqual(response.status_code, 200, response.text[:250])
        scripts = [script.get_text() for script in BeautifulSoup(response.text, "html.parser").find_all("script")
                   if not script.get("src") and script.get("type", "") not in ("application/json", "application/ld+json")]
        self.assertTrue(any("latestPublishResults" in script for script in scripts))
        for index, script in enumerate(scripts):
            with self.subTest(inline_script=index):
                checked = subprocess.run([node, "--check"], input=script, text=True, encoding="utf-8",
                                         capture_output=True, timeout=15)
                self.assertEqual(checked.returncode, 0, checked.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
