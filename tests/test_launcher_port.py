import unittest
from unittest.mock import patch
import os
from pathlib import Path

import start_app
from start_app import configured_port
from app.services.desktop import get_server_port


class LauncherPortTests(unittest.TestCase):
    def test_default_port_matches_backend_default(self):
        self.assertEqual(configured_port({}), 8000)

    def test_inew_port_takes_precedence_over_generic_port(self):
        self.assertEqual(configured_port({"INEW_PORT": "18437", "PORT": "9000"}), 18437)

    def test_generic_port_is_used_when_inew_port_is_absent(self):
        self.assertEqual(configured_port({"PORT": "9000"}), 9000)

    def test_invalid_port_falls_back_to_backend_default(self):
        self.assertEqual(configured_port({"INEW_PORT": "70000", "PORT": "bad"}), 8000)

    def test_invalid_primary_port_falls_back_to_valid_generic_port(self):
        self.assertEqual(configured_port({"INEW_PORT": "70000", "PORT": "9000"}), 9000)

    def test_launcher_health_requires_the_expected_build_identity(self):
        healthy = {"app": "iNew", "status": "ok", "build_id": "build-a"}
        health_check = getattr(start_app, "is_expected_health", None)
        self.assertTrue(callable(health_check), "launcher must expose its exact build health predicate")
        self.assertTrue(health_check(200, healthy, "build-a"))
        self.assertFalse(health_check(200, {**healthy, "build_id": "build-b"}, "build-a"))
        self.assertFalse(health_check(200, {**healthy, "app": "other"}, "build-a"))
        self.assertFalse(health_check(404, healthy, "build-a"))

    def test_source_launcher_matches_root_launcher(self):
        root_launcher = Path(__file__).resolve().parents[1] / "start_app.py"
        source_launcher = root_launcher.parent / "source" / "start_app.py"
        self.assertEqual(root_launcher.read_bytes(), source_launcher.read_bytes())

    def test_backend_uses_valid_generic_port_when_primary_environment_port_is_invalid(self):
        with patch.dict(os.environ, {"INEW_PORT": "bad", "PORT": "9000"}, clear=True), \
                patch("app.services.desktop.read_desktop_config", return_value={"port": 8100}):
            self.assertEqual(get_server_port(), 9000)


if __name__ == "__main__":
    unittest.main()
