import sys
sys.dont_write_bytecode = True

import inspect
import json
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.services import flow_service
from app.services.flow_service import (
    FLOW_LOGIN_MANAGER,
    clean_profile_locks,
    extract_email_from_profile,
    get_flow_accounts,
    mark_clean_exit,
    profile_has_google_account,
    wipe_sessions,
    _find_chrome_executable,
)
from app.services.flow_browser import STEALTH_FLAGS, FlowBrowser
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class TestFlowAutoLoginAndCookies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()
        cls.client = create_test_client(cls.harness)
        cls._temporary_data = tempfile.TemporaryDirectory(prefix="inew_flow_isolation_")
        cls.fixture_root = Path(cls._temporary_data.name)
        cls.data_dir = cls.fixture_root / "data"
        cls.flow_profiles = cls.data_dir / "flow_browser_profile"
        cls.ai_studio_dir = cls.fixture_root / "ai_video_studio"
        cls.ai_studio_profiles = cls.ai_studio_dir / "chrome-accounts"
        cls.system_chrome_data = cls.fixture_root / "system_chrome_user_data"
        cls.flow_accounts_file = cls.data_dir / "flow_accounts.json"
        cls.data_dir.mkdir(parents=True, exist_ok=True)
        cls.flow_accounts_file.write_text(json.dumps({"accounts": []}), encoding="utf-8")

        cls._service_path_patches = ExitStack()
        for name, value in {
            "DATA_DIR": cls.data_dir,
            "FLOW_CONFIG_FILE": cls.data_dir / "flow_config.json",
            "FLOW_ACCOUNTS_FILE": cls.flow_accounts_file,
            "ROOT_DATA_DIR": cls.data_dir,
            "FLOW_PROFILES_DIR": cls.flow_profiles,
            "AI_STUDIO_DIR": cls.ai_studio_dir,
            "AI_STUDIO_CHROME_ACC": cls.ai_studio_profiles / "chrome-accounts.json",
            "AI_STUDIO_FLOW_ACC": cls.ai_studio_dir / "flow-accounts.json",
            "AI_STUDIO_CHROME_PROFILES": cls.ai_studio_profiles,
            "CFT_EXE_PATH": cls.ai_studio_dir / "cft" / "chrome-win64" / "chrome.exe",
        }.items():
            cls._service_path_patches.enter_context(patch.object(flow_service, name, value))

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls._service_path_patches.close()
        cls.harness.teardown()
        cls._temporary_data.cleanup()

    def test_stealth_flags_and_no_focus_stealing(self):
        """Verify Chrome flags keep background tabs active without stealing focus."""
        required_background_flags = [
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--mute-audio",
            "--no-restore-session-state",
            "--disable-blink-features=AutomationControlled",
        ]
        for flag in required_background_flags:
            self.assertIn(flag, STEALTH_FLAGS)

        focus_page_src = inspect.getsource(FlowBrowser._focus_page)
        self.assertNotIn("Page.bringToFront", focus_page_src)
        self.assertIn("Emulation.setFocusEmulationEnabled", focus_page_src)
        self.assertIn("Page.setWebLifecycleState", focus_page_src)

    def test_profile_helpers(self):
        """Test profile maintenance helpers against an isolated temporary profile."""
        profile = self.fixture_root / "profile_helpers"
        (profile / "Default" / "Sessions").mkdir(parents=True, exist_ok=True)
        for name in ("SingletonLock", "DevToolsActivePort"):
            (profile / name).write_text("fixture", encoding="utf-8")
        clean_profile_locks(profile)
        self.assertFalse((profile / "SingletonLock").exists())
        self.assertFalse((profile / "DevToolsActivePort").exists())

        for name in ("Current Session", "Current Tabs"):
            (profile / "Default" / name).write_text("fixture", encoding="utf-8")
        (profile / "Default" / "Sessions" / "session_fixture").write_text("fixture", encoding="utf-8")
        wipe_sessions(profile)
        self.assertFalse((profile / "Default" / "Current Session").exists())
        self.assertFalse((profile / "Default" / "Current Tabs").exists())
        self.assertFalse((profile / "Default" / "Sessions").exists())

        pref_file = profile / "Default" / "Preferences"
        pref_file.write_text(json.dumps({"profile": {"exited_cleanly": False}}), encoding="utf-8")
        mark_clean_exit(profile)
        pref_data = json.loads(pref_file.read_text(encoding="utf-8"))
        self.assertTrue(pref_data["profile"]["exited_cleanly"])
        self.assertEqual(pref_data["profile"]["exit_type"], "Normal")

    def test_sync_from_existing_profiles(self):
        """Sync fixture profiles without reading real browser data or launching Chrome."""
        studio_profile = self.ai_studio_profiles / "acc-42"
        studio_profile.mkdir(parents=True)
        self.ai_studio_profiles.mkdir(parents=True, exist_ok=True)
        (self.ai_studio_profiles / "chrome-accounts.json").write_text(
            json.dumps({"accounts": [{"id": 42, "email": "studio@example.test"}]}),
            encoding="utf-8",
        )

        local_profile = self.flow_profiles / "acc-7"
        preferences = local_profile / "Default" / "Preferences"
        preferences.parent.mkdir(parents=True)
        preferences.write_text(
            json.dumps({"account_info": [{"email": "local@example.test"}]}),
            encoding="utf-8",
        )
        self.assertTrue(profile_has_google_account(local_profile))
        self.assertEqual(extract_email_from_profile(local_profile), "local@example.test")

        self.system_chrome_data.mkdir(parents=True, exist_ok=True)
        self.flow_accounts_file.write_text(json.dumps({"accounts": []}), encoding="utf-8")

        def fixture_harvest(profile_dir, *_args, **_kwargs):
            email = "studio@example.test" if Path(profile_dir) == studio_profile else "local@example.test"
            return {
                "email": email,
                "cookies": [{"name": "SID", "value": f"{email}-fixture-cookie", "domain": ".google.com", "path": "/"}],
                "tier": "PAYGATE_TIER_ONE",
            }

        with patch("app.services.flow_service.harvest_account_data_cdp", side_effect=fixture_harvest), \
                patch("app.services.flow_service.os.path.expandvars", return_value=str(self.system_chrome_data)):
            result = FLOW_LOGIN_MANAGER.sync_from_existing_profiles()

        self.assertTrue(result.get("ok"))
        self.assertEqual(set(result["synced"]), {"studio@example.test", "local@example.test"})
        accounts = get_flow_accounts()
        self.assertEqual({account["email"] for account in accounts}, {"studio@example.test", "local@example.test"})
        self.assertTrue(all(account["cookies"][0]["value"] == f"{account['email']}-fixture-cookie" for account in accounts))

        chrome_exe = self.fixture_root / "chrome.exe"
        chrome_exe.write_bytes(b"temporary executable path fixture")
        with patch("app.services.flow_service._find_system_chrome", return_value=chrome_exe):
            self.assertEqual(_find_chrome_executable(), chrome_exe)

    def test_auto_login_lifecycle_endpoints(self):
        """Exercise authenticated route lifecycle without starting a real browser."""
        session_id = "flow_login_fixture_123"
        with patch.object(FLOW_LOGIN_MANAGER, "start_auto_login", return_value={
            "ok": True, "sessionId": session_id, "status": "waiting"
        }) as start_login, patch.object(FLOW_LOGIN_MANAGER, "get_status", side_effect=[
            {"sessionId": session_id, "status": "waiting"},
            {"sessionId": session_id, "status": "cancelled"},
        ]) as get_status, patch.object(FLOW_LOGIN_MANAGER, "cancel_login", return_value={"ok": True}) as cancel_login:
            start = self.client.post("/api/flow/login-auto")
            self.assertEqual(start.status_code, 200, start.text)
            data = start.json()
            self.assertTrue(data.get("ok"))
            self.assertEqual(data.get("sessionId"), session_id)

            status = self.client.get(f"/api/flow/login-auto/status?session_id={session_id}")
            self.assertEqual(status.status_code, 200, status.text)
            self.assertEqual(status.json().get("status"), "waiting")

            cancel = self.client.post("/api/flow/login-auto/cancel", json={"sessionId": session_id})
            self.assertEqual(cancel.status_code, 200, cancel.text)
            self.assertTrue(cancel.json().get("ok"))

            after = self.client.get(f"/api/flow/login-auto/status?session_id={session_id}")
            self.assertEqual(after.json().get("status"), "cancelled")

        start_login.assert_called_once_with()
        get_status.assert_any_call(session_id)
        cancel_login.assert_called_once_with(session_id)

    def test_sync_existing_api_endpoint(self):
        """Test authenticated sync endpoint against empty isolated profile fixtures."""
        shutil.rmtree(self.flow_profiles, ignore_errors=True)
        shutil.rmtree(self.ai_studio_profiles, ignore_errors=True)
        self.flow_accounts_file.write_text(json.dumps({"accounts": []}), encoding="utf-8")
        self.system_chrome_data.mkdir(parents=True, exist_ok=True)
        with patch("app.services.flow_service.os.path.expandvars", return_value=str(self.system_chrome_data)):
            response = self.client.post("/api/flow/accounts/sync-existing")

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("count"), 0)
        self.assertEqual(data.get("accounts"), [])


if __name__ == "__main__":
    unittest.main()
