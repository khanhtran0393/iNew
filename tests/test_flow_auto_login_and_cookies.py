import os
import sys
sys.dont_write_bytecode = True
import json
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from starlette.testclient import TestClient

from app.main import app
from app.services.flow_service import (
    FLOW_LOGIN_MANAGER,
    get_flow_accounts,
    save_flow_accounts,
    clean_profile_locks,
    wipe_sessions,
    mark_clean_exit,
    profile_has_google_account,
    extract_email_from_profile,
    _find_chrome_executable,
)
from app.services.flow_browser import (
    STEALTH_FLAGS,
    FlowBrowser,
)


class TestFlowAutoLoginAndCookies(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_stealth_flags_and_no_focus_stealing(self):
        """Verify that Chrome flags disable background throttling and DO NOT steal tab focus."""
        required_background_flags = [
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--mute-audio",
            "--no-restore-session-state",
            "--disable-blink-features=AutomationControlled",
        ]
        for flag in required_background_flags:
            self.assertIn(flag, STEALTH_FLAGS, f"Flag {flag} must be in STEALTH_FLAGS")

        # Verify that _focus_page in flow_browser does NOT call Page.bringToFront
        import inspect
        focus_page_src = inspect.getsource(FlowBrowser._focus_page)
        self.assertNotIn("Page.bringToFront", focus_page_src, "FlowBrowser._focus_page must NOT call Page.bringToFront")
        self.assertIn("Emulation.setFocusEmulationEnabled", focus_page_src)
        self.assertIn("Page.setWebLifecycleState", focus_page_src)

    def test_profile_helpers(self):
        """Test clean_profile_locks, wipe_sessions, mark_clean_exit on a temp directory."""
        import tempfile, shutil
        tdir = Path(tempfile.mkdtemp())
        try:
            (tdir / "SingletonLock").write_text("lock", encoding="utf-8")
            (tdir / "DevToolsActivePort").write_text("1234", encoding="utf-8")
            clean_profile_locks(tdir)
            self.assertFalse((tdir / "SingletonLock").exists())
            self.assertFalse((tdir / "DevToolsActivePort").exists())

            # Test wipe_sessions
            (tdir / "Default").mkdir(parents=True, exist_ok=True)
            (tdir / "Default" / "Current Session").write_text("session", encoding="utf-8")
            wipe_sessions(tdir)
            self.assertFalse((tdir / "Default" / "Current Session").exists())

            # Test mark_clean_exit
            pref_file = tdir / "Default" / "Preferences"
            pref_file.write_text(json.dumps({"profile": {"exited_cleanly": False}}), encoding="utf-8")
            mark_clean_exit(tdir)
            pref_data = json.loads(pref_file.read_text(encoding="utf-8"))
            self.assertTrue(pref_data["profile"]["exited_cleanly"])
            self.assertEqual(pref_data["profile"]["exit_type"], "Normal")
        finally:
            shutil.rmtree(tdir, ignore_errors=True)

    def test_sync_from_existing_profiles(self):
        """Test scanning and harvesting cookies from existing profiles (AI Video Studio / Chrome)."""
        res = FLOW_LOGIN_MANAGER.sync_from_existing_profiles()
        self.assertTrue(res.get("ok"))
        accounts = get_flow_accounts()
        self.assertTrue(len(accounts) > 0, "Accounts list should not be empty")
        
        # Verify that khanhtran0393@gmail.com has harvested cookies from AI Video Studio
        acc = next((a for a in accounts if "khanhtran" in str(a.get("email", ""))), None)
        if acc:
            cookies = acc.get("cookies")
            self.assertIsInstance(cookies, list, "Account cookies must be a list")
            self.assertTrue(len(cookies) > 0, "Account should contain harvested cookies")
            google_cookie_names = [c.get("name") for c in cookies if isinstance(c, dict)]
            self.assertTrue(any(k in google_cookie_names for k in ("SID", "__Secure-1PSID", "__Secure-3PSID")),
                            "Must contain Google auth cookies")

        # Verify that Chrome executable priority prefers user system Chrome
        chrome_exe = _find_chrome_executable()
        self.assertIsNotNone(chrome_exe)
        self.assertTrue(chrome_exe.exists())
        if Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe").exists():
            self.assertEqual(str(chrome_exe).lower(), r"c:\program files\google\chrome\application\chrome.exe".lower())

    def test_auto_login_lifecycle_endpoints(self):
        """Test API endpoints for auto login, status polling, and cancel."""
        # 1. Start auto login
        res = self.client.post("/api/flow/login-auto")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data.get("ok"))
        session_id = data.get("sessionId")
        self.assertIsNotNone(session_id)

        # 2. Check status endpoint
        res_status = self.client.get(f"/api/flow/login-auto/status?session_id={session_id}")
        self.assertEqual(res_status.status_code, 200)
        s_data = res_status.json()
        self.assertIn(s_data.get("status"), ("waiting", "harvesting", "done"))

        # 3. Cancel auto login
        res_cancel = self.client.post("/api/flow/login-auto/cancel", json={"sessionId": session_id})
        self.assertEqual(res_cancel.status_code, 200)
        c_data = res_cancel.json()
        self.assertTrue(c_data.get("ok"))

        # 4. Status should now be cancelled or none
        res_after = self.client.get(f"/api/flow/login-auto/status?session_id={session_id}")
        self.assertIn(res_after.json().get("status"), ("cancelled", "none", "error"))

    def test_sync_existing_api_endpoint(self):
        """Test POST /api/flow/accounts/sync-existing."""
        res = self.client.post("/api/flow/accounts/sync-existing")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data.get("ok"))
        self.assertIn("accounts", data)


if __name__ == "__main__":
    unittest.main()
