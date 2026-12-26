import shutil
import subprocess
import unittest
from bs4 import BeautifulSoup
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_publish_channels as publishing


class PostDetailActionableFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = publishing.PublishChannelTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()

    def test_post_page_has_contextual_actions_and_nonblocking_errors(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("JavaScript runtime is required for syntax verification")
        checks = self.fixture()
        post_id, video_id, _, _ = checks.existing_video_for_post()
        response = checks.admin.get(f"/posts/{post_id}", params={"video_id": video_id})
        self.assertEqual(response.status_code, 200, response.text[:250])
        soup = BeautifulSoup(response.text, "html.parser")
        self.assertIsNotNone(soup.select_one("#post-action-guide"))
        self.assertIsNotNone(soup.select_one("#post-action-error[role='status']"))
        inline = [script.get_text() for script in soup.find_all("script")
                  if not script.get("src") and script.get("type", "") not in ("application/json", "application/ld+json")]
        self.assertTrue(any("window.inewNotice" in script for script in inline))
        self.assertFalse(any("alert(" in script for script in inline), "Post actions must not use blocking browser alerts")
        for index, script in enumerate(inline):
            with self.subTest(inline_script=index):
                checked = subprocess.run([node, "--check"], input=script, text=True, encoding="utf-8",
                                         capture_output=True, timeout=15)
                self.assertEqual(checked.returncode, 0, checked.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
