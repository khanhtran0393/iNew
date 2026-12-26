import sys
import unittest

sys.dont_write_bytecode = True

from tests.test_harness import IsolatedDatabaseHarness, create_test_client
from app.services.auto_video_service import get_auto_video_config
from app.models import AppSetting


class TestDashboardAutomationToggles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def setUp(self):
        self.db = self.harness.get_session()
        self.client = create_test_client(self.harness, as_user_id=1)

    def _auto_publish_enabled(self):
        row = self.db.query(AppSetting).filter_by(key="auto_publish_enabled").first()
        return bool(row and row.value.lower() == "true")

    def tearDown(self):
        self.db.close()
        from app.main import app
        app.dependency_overrides.clear()

    def test_admin_can_toggle_video_without_changing_saved_preferences(self):
        self.db.add_all([
            AppSetting(key="auto_video_only_with_media", value="false"),
            AppSetting(key="auto_video_max_per_hour", value="7"),
        ])
        self.db.commit()

        response = self.client.post("/dashboard/automation/auto-video", json={"enabled": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["enabled"])
        self.db.expire_all()
        config = get_auto_video_config(self.db)
        self.assertEqual(config["only_with_media"], False)
        self.assertEqual(config["max_per_hour"], 7)
        self.assertTrue(config["enabled"])

    def test_automatic_publication_defaults_off_and_admin_toggle_persists_both_directions(self):
        self.assertFalse(self._auto_publish_enabled())

        enabled = self.client.post("/dashboard/automation/auto-publish", json={"enabled": True})
        disabled = self.client.post("/dashboard/automation/auto-publish", json={"enabled": False})

        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["enabled"])
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["enabled"])
        self.db.expire_all()
        self.assertFalse(self._auto_publish_enabled())

    def test_non_admin_cannot_change_automation_state(self):
        from app.main import app
        viewer_client = create_test_client(self.harness, as_user_id=2)

        response = viewer_client.post("/dashboard/automation/auto-publish", json={"enabled": True})

        self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse(self._auto_publish_enabled())

    def test_dashboard_renders_two_stateful_switches_and_disables_them_for_editors(self):
        admin_page = self.client.get("/dashboard")
        self.assertEqual(admin_page.status_code, 200, admin_page.text[:1000])
        self.assertEqual(admin_page.text.count('role="switch"'), 2)
        self.assertIn('data-automation-feature="auto-video"', admin_page.text)
        self.assertIn('data-automation-feature="auto-publish"', admin_page.text)

        viewer_page = create_test_client(self.harness, as_user_id=2).get("/dashboard")
        self.assertEqual(viewer_page.status_code, 200, viewer_page.text[:1000])
        for feature in ("auto-video", "auto-publish"):
            switch_start = viewer_page.text.index(f'data-automation-feature="{feature}"')
            switch_end = viewer_page.text.index(">", switch_start)
            switch_markup = viewer_page.text[switch_start:switch_end]
            self.assertIn("disabled", switch_markup)


if __name__ == "__main__":
    unittest.main()
