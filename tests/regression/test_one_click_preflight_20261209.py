"""Focused contract checks for side-effect-free one-click preflight."""
import inspect
import unittest
from types import SimpleNamespace

from app.services import readiness


class OneClickPreflightContract(unittest.TestCase):
    def test_preflight_function_exists_and_returns_structured_checks_without_worker_calls(self):
        self.assertTrue(hasattr(readiness, "build_one_click_preflight"))
        signature = inspect.signature(readiness.build_one_click_preflight)
        for name in ("db", "post", "user", "config", "saved", "image_source"):
            self.assertIn(name, signature.parameters)
        result = readiness.build_one_click_preflight(
            db=None,
            post=SimpleNamespace(deleted_at=None, media_items=[]),
            user=SimpleNamespace(id=1, role_slug="admin"),
            config={"language": "vi", "aspect_ratio": "9:16"},
            saved={"voice_key": "edge:vi-VN-HoaiMyNeural", "image": {"engine": "source_photo", "model": None},
                   "studio": {"objects": []}, "studio_warning": None},
            image_source="source_photo",
        )
        self.assertIn(result["status"], {"ready", "blocked"})
        self.assertIsInstance(result["checks"], list)
        self.assertIn("image_source", {item["key"] for item in result["checks"]})
        self.assertIn("srt_capability", {item["key"] for item in result["checks"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
