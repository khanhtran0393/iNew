"""
Test suite for admin login resiliency, strict verification, and flow cookie parsing.
"""
import os
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath("."))
sys.dont_write_bytecode = True

from fastapi.testclient import TestClient
from app.main import app
from app.database import SessionLocal
from app.models import User, Role
from app.init_db import hash_password, verify_password
from app.services.flow_service import parse_cookie_input, delete_account
from app.services import flow_service
from app.web.auth import get_db
from tests.test_harness import IsolatedDatabaseHarness

STRONG_TEST_PW = "StrongAdminSecret!2026"
WEAK_BACKDOOR_PASSWORDS = [
    "123456",
    "admin123456",
    "admin",
    "12345678",
    "admin@123",
    "password",
    "wrong_password_xyz",
]


class TestAdminLoginAndCookieFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()
        app.dependency_overrides.clear()

        def override_get_db():
            db = cls.harness.get_session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db

    @classmethod
    def tearDownClass(cls):
        app.dependency_overrides.clear()
        cls.harness.teardown()

    def setUp(self):
        self.client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()

    def _with_strong_admin_password(self, fn):
        db = SessionLocal()
        admin = db.query(User).filter_by(username="admin").first()
        created = False
        if not admin:
            admin_role = db.query(Role).filter_by(slug="admin").first()
            if not admin_role:
                admin_role = Role(name="Admin", slug="admin", permissions_json='["*"]')
                db.add(admin_role)
                db.commit()
                db.refresh(admin_role)
            admin = User(
                username="admin",
                password_hash=hash_password(STRONG_TEST_PW),
                full_name="Admin",
                role_id=admin_role.id,
                is_active=True,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
            created = True

        original_hash = admin.password_hash
        original_active = admin.is_active
        admin.password_hash = hash_password(STRONG_TEST_PW)
        admin.is_active = True
        db.commit()
        db.refresh(admin)
        expected_hash = admin.password_hash
        try:
            return fn(db, admin, expected_hash)
        finally:
            db.expire_all()
            target = db.query(User).filter_by(username="admin").first()
            if target:
                if created:
                    db.delete(target)
                else:
                    target.password_hash = original_hash
                    target.is_active = original_active
                db.commit()
            db.close()

    def test_login_page_renders_commercial_form(self):
        response = self.client.get("/auth/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Đăng nhập", response.text)
        self.assertIn("password", response.text)
        self.assertNotIn("quickAdminLogin", response.text)

    def test_login_admin_with_valid_password(self):
        def _run(db, admin, expected_hash):
            response = self.client.post(
                "/auth/login",
                data={"username": "admin", "password": STRONG_TEST_PW},
                headers={"host": "127.0.0.1"},
            )
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/dashboard")
            self.assertIn("inew_session", response.cookies)

        self._with_strong_admin_password(_run)

    def test_login_admin_with_weak_backdoor_passwords_rejected(self):
        def _run(db, admin, expected_hash):
            for uname in ("admin", "administrator", "root", "admin@example.com"):
                for pw in WEAK_BACKDOOR_PASSWORDS:
                    response = self.client.post(
                        "/auth/login",
                        data={"username": uname, "password": pw},
                        headers={"host": "127.0.0.1"},
                    )
                    self.assertEqual(
                        response.status_code,
                        200,
                        f"Weak/backdoor login unexpectedly redirected for {uname!r} / {pw!r}",
                    )
                    self.assertIn("không chính xác", response.text)
                    self.assertNotIn("inew_session", response.cookies)

            db.expire_all()
            refreshed = db.query(User).filter_by(username="admin").first()
            self.assertEqual(refreshed.password_hash, expected_hash)
            self.assertTrue(verify_password(refreshed.password_hash, STRONG_TEST_PW))

        self._with_strong_admin_password(_run)

    def test_dashboard_access_with_session_cookie(self):
        def _run(db, admin, expected_hash):
            login_resp = self.client.post(
                "/auth/login",
                data={"username": "admin", "password": STRONG_TEST_PW},
                headers={"host": "127.0.0.1"},
            )
            session_token = login_resp.cookies.get("inew_session")
            self.assertIsNotNone(session_token)

            self.client.cookies.set("inew_session", session_token)
            dash_resp = self.client.get("/dashboard")
            self.assertEqual(dash_resp.status_code, 200)

        self._with_strong_admin_password(_run)

    def test_change_own_password_endpoint(self):
        def _run(db, admin, expected_hash):
            login_resp = self.client.post(
                "/auth/login",
                data={"username": "admin", "password": STRONG_TEST_PW},
                headers={"host": "127.0.0.1"},
            )
            session_token = login_resp.cookies.get("inew_session")
            self.assertIsNotNone(session_token)

            # Wrong old password must fail
            self.client.cookies.set("inew_session", session_token)
            bad_resp = self.client.post(
                "/users/me/password",
                data={
                    "old_password": "wrong_old_password",
                    "new_password": "UpdatedAdminSecret!2026",
                    "new_password_confirm": "UpdatedAdminSecret!2026",
                },
            )
            self.assertEqual(bad_resp.status_code, 303)
            self.assertIn("err=", bad_resp.headers.get("location", ""))

            # Correct old password must succeed
            self.client.cookies.set("inew_session", session_token)
            change_resp = self.client.post(
                "/users/me/password",
                data={
                    "old_password": STRONG_TEST_PW,
                    "new_password": "UpdatedAdminSecret!2026",
                    "new_password_confirm": "UpdatedAdminSecret!2026",
                },
            )
            self.assertEqual(change_resp.status_code, 303)
            self.assertIn("ok=", change_resp.headers.get("location", ""))

            # Revert back
            session_token = change_resp.cookies["inew_session"]
            self.client.cookies.set("inew_session", session_token)
            revert_resp = self.client.post(
                "/users/me/password",
                data={
                    "old_password": "UpdatedAdminSecret!2026",
                    "new_password": STRONG_TEST_PW,
                    "new_password_confirm": STRONG_TEST_PW,
                },
            )
            self.assertEqual(revert_resp.status_code, 303)
            self.assertIn("ok=", revert_resp.headers.get("location", ""))

        self._with_strong_admin_password(_run)

    def test_parse_cookie_input_formats(self):
        cookies, _ = parse_cookie_input("__Secure-1PSID=val123; SID=val456")
        self.assertEqual(len(cookies), 2)

        raw_list = [
            {"name": "__Secure-1PSID", "value": "list_val_1", "domain": ".google.com"},
            {"name": "SID", "value": "list_val_2", "domain": ".google.com"},
        ]
        cookies_list, _ = parse_cookie_input(raw_list)
        self.assertEqual(len(cookies_list), 2)
        self.assertEqual(cookies_list[0]["name"], "__Secure-1PSID")

        raw_dict = {"__Secure-1PSID": "dict_val_1", "SID": "dict_val_2"}
        cookies_dict, _ = parse_cookie_input(raw_dict)
        self.assertEqual(len(cookies_dict), 2)

    def test_api_flow_add_cookie_endpoint(self):
        # The route is admin-only; verify the unauthenticated boundary and then
        # exercise the successful path with the real admin session flow.
        denied = self.client.post(
            "/api/flow/accounts/cookie",
            json={"cookies": "__Secure-1PSID=denied; SID=denied", "email": "denied@example.test"},
        )
        self.assertEqual(denied.status_code, 401, denied.text)

        def _run(_db, _admin, _expected_hash):
            login = self.client.post(
                "/auth/login",
                data={"username": "admin", "password": STRONG_TEST_PW},
                headers={"host": "127.0.0.1"},
            )
            self.assertEqual(login.status_code, 303, login.text)
            self.assertTrue(self.client.cookies.get("inew_session"))

            with tempfile.TemporaryDirectory() as data_dir:
                temp_root = Path(data_dir)
                accounts_file = temp_root / "flow_accounts.json"
                accounts_file.write_text(json.dumps({"accounts": []}), encoding="utf-8")
                with patch.object(flow_service, "DATA_DIR", temp_root), \
                        patch.object(flow_service, "FLOW_ACCOUNTS_FILE", accounts_file):
                    resp = self.client.post(
                        "/api/flow/accounts/cookie",
                        json={"cookies": "__Secure-1PSID=ep_val_1; SID=ep_val_2", "email": "ep_test@gmail.com"},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    data = resp.json()
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["email"], "ep_test@gmail.com")
                    self.assertEqual(data["account"]["cookies"][0]["name"], "__Secure-1PSID")
                    delete_account(data["id"])

                    resp_list = self.client.post(
                        "/api/flow/accounts/cookie",
                        json={
                            "cookies": [
                                {"name": "__Secure-1PSID", "value": "ep_list_val_1"},
                                {"name": "SID", "value": "ep_list_val_2"},
                            ],
                            "email": "ep_list_test@gmail.com",
                        },
                    )
                    self.assertEqual(resp_list.status_code, 200, resp_list.text)
                    data_list = resp_list.json()
                    self.assertTrue(data_list["ok"])
                    self.assertEqual(data_list["email"], "ep_list_test@gmail.com")
                    self.assertEqual(data_list["account"]["cookies"][0]["name"], "__Secure-1PSID")
                    delete_account(data_list["id"])

        self._with_strong_admin_password(_run)


if __name__ == "__main__":
    unittest.main()
