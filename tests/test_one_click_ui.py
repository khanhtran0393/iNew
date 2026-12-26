from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

class OneClickUiContracts(unittest.TestCase):
    def test_structured_http_details_have_a_human_readable_message(self):
        script = (ROOT / "app/web/static/js/one_click.js").read_text(encoding="utf-8")
        self.assertIn("typeof detail === 'object'", script)
        self.assertIn("detail.message || detail.error || JSON.stringify(detail)", script)

    def test_source_photo_recovery_uses_backend_capability_without_engine_gate(self):
        script = (ROOT / "app/web/static/js/one_click.js").read_text(encoding="utf-8")
        self.assertIn("run.capabilities?.source_photo_retry === true", script)
        self.assertNotIn("run.settings?.image?.engine === 'flow'", script)

    def test_app_and_packaged_source_scripts_are_identical(self):
        self.assertEqual(
            (ROOT / "app/web/static/js/one_click.js").read_bytes(),
            (ROOT / "source/app/web/static/js/one_click.js").read_bytes(),
        )

if __name__ == "__main__":
    unittest.main()
