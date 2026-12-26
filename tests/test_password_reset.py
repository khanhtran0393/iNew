"""Password regression checks against the real HTTP app and a SQLite backup.

The shared fixture creates its own server on an unused loopback port.  No
production account, authentication override, API mock, or fake database is used.
"""
from contextlib import closing, contextmanager
import html
from pathlib import Path
import sqlite3
import sys
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx


sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_user_deletion as deletion_fixture


class PasswordResetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the module, rather than its TestCase class, so unittest does
        # not discover and rerun the nine unrelated deletion tests here.
        cls.fixture = deletion_fixture.UserDeletionTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()
        for name in ("database", "base_url", "admin", "username", "password", "admin_id", "work"):
            setattr(cls, name, getattr(cls.fixture, name))
        print("REAL_PASSWORD_RESET_SERVER=" + cls.base_url, flush=True)
        print("PASSWORD_RESET_SQLITE_BACKUP=" + str(cls.database), flush=True)

    @classmethod
    def rows(cls, query, params=()):
        return cls.fixture.rows(query, params)

    @classmethod
    def login(cls, username, password):
        return cls.fixture.login(username, password)

    def new_account(self, role="editor"):
        username = "password_target_" + uuid4().hex[:12]
        response = self.admin.post("/users/create", data={
            "username": username, "password": self.password,
            "full_name": "Password regression check", "role_slug": role,
        })
        self.assertEqual(response.status_code, 303, response.text[:300])
        result = self.rows("SELECT id FROM users WHERE username=?", (username,))
        self.assertEqual(len(result), 1)
        return result[0][0], username

    def password_hash(self, user_id):
        return self.rows("SELECT password_hash FROM users WHERE id=?", (user_id,))[0][0]

    def legacy_session(self, user_id):
        # The compatibility API deliberately omits a password fingerprint.
        # Signing uses the same real application configuration as the server.
        token = self.fixture.run_python(
            "from app.web.auth import create_session_token; "
            f"print(create_session_token({int(user_id)}))").splitlines()[-1]
        client = httpx.Client(base_url=self.base_url, trust_env=False, timeout=30)
        client.cookies.set("inew_session", token)
        return client

    def reset(self, user_id, password, client=None, legacy=False, **kwargs):
        path = f"/users/reset_password/{user_id}" if legacy else f"/users/{user_id}/reset-password"
        return (client or self.admin).post(path, data={"new_password": password}, **kwargs)

    def change(self, client, current, new, confirmation=None, legacy_fields=False, **kwargs):
        data = {"new_password": new}
        data["old_password" if legacy_fields else "current_password"] = current
        data["new_password_confirm" if legacy_fields else "confirm_password"] = new if confirmation is None else confirmation
        return client.post("/users/me/password", data=data, **kwargs)

    def assert_feedback(self, response, key, client=None):
        self.assertEqual(response.status_code, 303, response.text[:300])
        location = response.headers.get("location", "")
        message = parse_qs(urlsplit(location).query).get(key, [""])[0]
        self.assertTrue(message.strip(), f"Missing visible {key} feedback: {location}")
        rendered = (client or self.admin).get(location)
        self.assertEqual(rendered.status_code, 200, rendered.text[:300])
        self.assertIn(message, html.unescape(rendered.text),
                        "Redirect feedback is not present in the actual rendered page")

    def assert_login_rejected(self, username, password):
        with httpx.Client(base_url=self.base_url, trust_env=False, timeout=30) as client:
            response = client.post("/auth/login", data={"username": username, "password": password})
            self.assertNotEqual(response.status_code, 500, response.text[:300])
            self.assertNotIn("inew_session", client.cookies, "Incorrect password received an authenticated cookie")
            self.assertEqual(client.get("/users/me/password", headers={"Accept": "application/json"}).status_code, 401)

    def assert_session_denied(self, client):
        response = client.get("/users/me/password", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 401, "A session issued before the password update remains authenticated")

    @contextmanager
    def reject_password_update(self, user_id):
        # Exercise an actual SQLite constraint failure, not an exception mock.
        trigger = "reject_password_update_" + uuid4().hex
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"CREATE TRIGGER {trigger} BEFORE UPDATE OF password_hash ON users "
                       f"WHEN OLD.id={int(user_id)} BEGIN SELECT RAISE(ABORT, 'real password constraint failure'); END")
        try:
            yield
        finally:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(f"DROP TRIGGER {trigger}")

    def test_admin_reset_allows_new_login_and_rejects_old_password(self):
        user_id, username = self.new_account()
        replacement = "Replacement-" + uuid4().hex
        response = self.reset(user_id, replacement)
        self.assert_feedback(response, "notice")
        with closing(self.login(username, replacement)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, self.password)

    def test_legacy_reset_alias_has_visible_success_and_changes_password(self):
        user_id, username = self.new_account()
        replacement = "Legacy-" + uuid4().hex
        self.assert_feedback(self.reset(user_id, replacement, legacy=True), "notice")
        with closing(self.login(username, replacement)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, self.password)

    def test_password_with_edge_spaces_is_preserved_exactly(self):
        user_id, username = self.new_account()
        replacement = " Password-" + uuid4().hex + " "
        response = self.reset(user_id, replacement)
        self.assertEqual(response.status_code, 303)
        with closing(self.login(username, replacement)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, replacement.strip())

    def test_login_does_not_trim_a_different_password_into_a_valid_one(self):
        _, username = self.new_account()
        self.assert_login_rejected(username, " " + self.password + " ")

    def test_reset_rejects_passwords_shorter_than_eight_on_server(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        for replacement in ("x", "1234567", ""):
            with self.subTest(length=len(replacement)):
                self.assert_feedback(self.reset(user_id, replacement), "error")
                self.assertEqual(self.password_hash(user_id), before)
        with closing(self.login(username, self.password)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)

    def test_reset_rejects_all_whitespace_without_changing_password(self):
        user_id, _ = self.new_account()
        before = self.password_hash(user_id)
        for replacement in ("        ", "\t \t \t \t "):
            with self.subTest(password=repr(replacement)):
                self.assert_feedback(self.reset(user_id, replacement), "error")
                self.assertEqual(self.password_hash(user_id), before)

    def test_reset_accepts_exactly_eight_characters(self):
        user_id, username = self.new_account()
        self.assert_feedback(self.reset(user_id, "Eight123"), "notice")
        with closing(self.login(username, "Eight123")) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)

    def test_reset_revokes_existing_sessions(self):
        user_id, username = self.new_account()
        with closing(self.login(username, self.password)) as session_one, closing(self.login(username, self.password)) as session_two:
            self.assertEqual(self.reset(user_id, "Revoked-" + uuid4().hex).status_code, 303)
            self.assert_session_denied(session_one)
            self.assert_session_denied(session_two)

    def test_reset_to_same_password_still_revokes_existing_session(self):
        user_id, username = self.new_account()
        with closing(self.login(username, self.password)) as old_session:
            self.assertEqual(self.reset(user_id, self.password).status_code, 303)
            self.assert_session_denied(old_session)
        with closing(self.login(username, self.password)) as fresh_session:
            self.assertEqual(fresh_session.get("/users/me/password").status_code, 200)

    def test_legacy_session_revoked_for_changed_user_only(self):
        changed_id, changed_name = self.new_account()
        other_id, other_name = self.new_account()
        with closing(self.legacy_session(changed_id)) as changed, closing(self.legacy_session(other_id)) as untouched:
            self.assertEqual(changed.get("/users/me/password").status_code, 200)
            self.assertEqual(untouched.get("/users/me/password").status_code, 200)
            self.assertEqual(self.reset(changed_id, "Legacy-revoke-" + uuid4().hex).status_code, 303)
            self.assert_session_denied(changed)
            self.assertEqual(untouched.get("/users/me/password").status_code, 200,
                             "Resetting one account must not revoke another account's legacy session")
        with closing(self.login(other_name, self.password)) as fresh:
            self.assertEqual(fresh.get("/users/me/password").status_code, 200)

    def test_self_change_revokes_legacy_session_and_preserves_other_users(self):
        changed_id, changed_name = self.new_account()
        other_id, _ = self.new_account()
        with closing(self.login(changed_name, self.password)) as current, closing(self.legacy_session(changed_id)) as legacy, closing(self.legacy_session(other_id)) as untouched:
            self.assertEqual(legacy.get("/users/me/password").status_code, 200)
            self.assertEqual(untouched.get("/users/me/password").status_code, 200)
            self.assert_feedback(self.change(current, self.password, "Self-legacy-" + uuid4().hex), "ok", client=current)
            self.assert_session_denied(legacy)
            self.assertEqual(untouched.get("/users/me/password").status_code, 200)

    def test_admin_resetting_own_password_refreshes_cookie_or_redirects_to_login(self):
        user_id, username = self.new_account("admin")
        replacement = "Admin-self-" + uuid4().hex
        with closing(self.login(username, self.password)) as current, closing(self.login(username, self.password)) as other:
            before_cookie = current.cookies.get("inew_session")
            response = self.reset(user_id, replacement, client=current)
            self.assertEqual(response.status_code, 303, response.text[:300])
            self.assert_session_denied(other)
            location = urlsplit(response.headers.get("location", "")).path
            if location in ("/auth/login", "/login"):
                self.assert_session_denied(current)
            else:
                self.assertNotEqual(current.cookies.get("inew_session"), before_cookie,
                                    "Self reset must replace the now-revoked session cookie")
                self.assert_feedback(response, "notice", client=current)
                self.assertEqual(current.get("/users").status_code, 200)
        with closing(self.login(username, replacement)) as fresh:
            self.assertEqual(fresh.get("/users").status_code, 200)

    def test_missing_target_returns_rendered_error(self):
        self.assert_feedback(self.reset(2147483647, "Missing123"), "error")

    def test_non_admin_roles_and_anonymous_cannot_reset(self):
        target_id, _ = self.new_account()
        before = self.password_hash(target_id)
        for role in ("lead", "editor", "monitor", "viewer"):
            _, username = self.new_account(role)
            with self.subTest(role=role), closing(self.login(username, self.password)) as client:
                response = self.reset(target_id, "Forbidden123", client=client, headers={"Accept": "application/json"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.password_hash(target_id), before)
        with httpx.Client(base_url=self.base_url, trust_env=False, timeout=30) as anonymous:
            self.assertEqual(self.reset(target_id, "Forbidden123", client=anonymous,
                                        headers={"Accept": "application/json"}).status_code, 401)
        self.assertEqual(self.password_hash(target_id), before)

    def test_foreign_origin_cannot_reset_or_change_password(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        for origin in ("https://unrelated.example", "http://127.0.0.1:9", "null", "http://["):
            with self.subTest(origin=origin):
                headers = {"Origin": origin, "Accept": "application/json"}
                response = self.reset(user_id, "Foreign123", headers=headers)
                self.assertEqual(response.status_code, 403)
                with closing(self.login(username, self.password)) as client:
                    response = self.change(client, self.password, "Foreign456", headers=headers)
                    self.assertEqual(response.status_code, 403)
                self.assertEqual(self.password_hash(user_id), before)

    def test_same_origin_reset_remains_usable(self):
        user_id, username = self.new_account()
        replacement = "Same-origin-" + uuid4().hex
        self.assert_feedback(self.reset(user_id, replacement, headers={"Origin": self.base_url}), "notice")
        with closing(self.login(username, replacement)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)

    def test_reset_database_failure_is_visible_and_rolls_back(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        marker_before = self.rows("SELECT value FROM app_settings WHERE key=?", (f"users.password_changed.{user_id}",))
        with closing(self.login(username, self.password)) as old_session:
            with self.reject_password_update(user_id):
                self.assert_feedback(self.reset(user_id, "MustRollback123"), "error")
                self.assertEqual(self.password_hash(user_id), before)
                self.assertEqual(self.rows("SELECT value FROM app_settings WHERE key=?", (f"users.password_changed.{user_id}",)), marker_before)
            self.assertEqual(old_session.get("/users/me/password").status_code, 200,
                             "Failed reset must not revoke the unchanged account session")
        with closing(self.login(username, self.password)) as client:
            self.assertEqual(client.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, "MustRollback123")

    def test_self_change_refreshes_current_cookie_and_revokes_other_session(self):
        _, username = self.new_account()
        replacement = "Self-change-" + uuid4().hex
        with closing(self.login(username, self.password)) as current, closing(self.login(username, self.password)) as other:
            old_cookie = current.cookies.get("inew_session")
            response = self.change(current, self.password, replacement)
            self.assertNotEqual(current.cookies.get("inew_session"), old_cookie,
                                "Own-password update must issue a new authenticated cookie")
            self.assert_feedback(response, "ok", client=current)
            self.assert_session_denied(other)
            self.assertEqual(current.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, self.password)
        with closing(self.login(username, replacement)) as fresh:
            self.assertEqual(fresh.get("/users/me/password").status_code, 200)

    def test_self_change_preserves_edge_spaces_and_supports_legacy_field_names(self):
        _, username = self.new_account()
        replacement = " Self-change-" + uuid4().hex + " "
        with closing(self.login(username, self.password)) as current:
            self.assert_feedback(self.change(current, self.password, replacement, legacy_fields=True), "ok", client=current)
        with closing(self.login(username, replacement)) as fresh:
            self.assertEqual(fresh.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, replacement.strip())

    def test_self_change_rejects_short_empty_and_all_whitespace_passwords(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        with closing(self.login(username, self.password)) as current:
            for replacement in ("x", "1234567", "", "        "):
                with self.subTest(password=repr(replacement)):
                    self.assert_feedback(self.change(current, self.password, replacement), "err", client=current)
                    self.assertEqual(self.password_hash(user_id), before)

    def test_self_change_rejects_wrong_current_password_and_mismatched_confirmation(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        with closing(self.login(username, self.password)) as current:
            self.assert_feedback(self.change(current, "Wrong-current123", "New-password123"), "err", client=current)
            self.assertEqual(self.password_hash(user_id), before)
            self.assert_feedback(self.change(current, self.password, "New-password123", "Mismatch123"), "err", client=current)
            self.assertEqual(self.password_hash(user_id), before)
            self.assertEqual(current.get("/users/me/password").status_code, 200)

    def test_self_change_database_failure_is_visible_and_rolls_back(self):
        user_id, username = self.new_account()
        before = self.password_hash(user_id)
        marker_before = self.rows("SELECT value FROM app_settings WHERE key=?", (f"users.password_changed.{user_id}",))
        with closing(self.login(username, self.password)) as current:
            with self.reject_password_update(user_id):
                self.assert_feedback(self.change(current, self.password, "MustRollback123"), "err", client=current)
                self.assertEqual(self.password_hash(user_id), before)
                self.assertEqual(self.rows("SELECT value FROM app_settings WHERE key=?", (f"users.password_changed.{user_id}",)), marker_before)
            self.assertEqual(current.get("/users/me/password").status_code, 200)
        with closing(self.login(username, self.password)) as fresh:
            self.assertEqual(fresh.get("/users/me/password").status_code, 200)
        self.assert_login_rejected(username, "MustRollback123")

    def test_session_marker_failure_rolls_back_password_and_keeps_sessions(self):
        for own_change in (False, True):
            with self.subTest(own_change=own_change):
                user_id, username = self.new_account()
                before = self.password_hash(user_id)
                marker = f"users.password_changed.{user_id}"
                trigger = "reject_password_marker_" + uuid4().hex
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute(f"CREATE TRIGGER {trigger} BEFORE INSERT ON app_settings "
                               f"WHEN NEW.key='{marker}' BEGIN SELECT RAISE(ABORT, 'real marker constraint failure'); END")
                try:
                    with closing(self.login(username, self.password)) as current, closing(self.legacy_session(user_id)) as legacy:
                        response = self.change(current, self.password, "MarkerRollback123") if own_change else self.reset(user_id, "MarkerRollback123")
                        self.assert_feedback(response, "err" if own_change else "error", client=current if own_change else None)
                        self.assertEqual(self.password_hash(user_id), before)
                        self.assertEqual(self.rows("SELECT value FROM app_settings WHERE key=?", (marker,)), [])
                        self.assertEqual(current.get("/users/me/password").status_code, 200)
                        self.assertEqual(legacy.get("/users/me/password").status_code, 200)
                    self.assert_login_rejected(username, "MarkerRollback123")
                finally:
                    with closing(sqlite3.connect(self.database)) as db, db:
                        db.execute(f"DROP TRIGGER {trigger}")

    def test_unicode_and_internal_spaces_remain_valid_password_characters(self):
        user_id, username = self.new_account()
        replacement = "MậtKhẩu thử123"
        self.assert_feedback(self.reset(user_id, replacement), "notice")
        with closing(self.login(username, replacement)) as current:
            self.assertEqual(current.get("/users/me/password").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
