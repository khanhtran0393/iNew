"""Real HTTP/SQLite account deletion checks; no authentication overrides or API mocks."""
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx


ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


class UserDeletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = ROOT / ".tmp_test" / ("user-deletion-" + uuid4().hex)
        cls.work.mkdir(parents=True)
        cls.database = cls.work / "accounts.db"
        source = sqlite3.connect((ROOT / "data" / "ak_news.db").as_uri() + "?mode=ro", uri=True)
        with closing(sqlite3.connect(cls.database)) as destination:
            source.backup(destination)
        source.close()
        cls.username = "delete_admin_" + uuid4().hex[:10]
        cls.password = uuid4().hex
        cls.env = os.environ.copy()
        cls.env.update({"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                        "PYTHONUTF8": "1", "DATABASE_URL": "sqlite:///" + cls.database.as_posix(),
                        "DATA_ROOT_PATH": str(cls.work / "data"), "APP_ENV": "test",
                        "SECRET_KEY": uuid4().hex + uuid4().hex, "COOKIE_SECURE": "false"})
        cls.run_python("from app.init_db import init_db, hash_password; init_db(); "
                       "from app.database import SessionLocal; from app.models import User, Role; "
                       "db=SessionLocal(); role=db.query(Role).filter_by(slug='admin').one(); "
                       f"u=User(username={cls.username!r}, full_name='Account deletion QA', "
                       f"password_hash=hash_password({cls.password!r}), role_id=role.id, is_active=True); "
                       "db.add(u); db.commit(); print(u.id); db.close()")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.log = (cls.work / "server.log").open("w", encoding="utf-8")
        # Use the real application and routes, with no background publishing/collection.
        cls.process = subprocess.Popen(
            [str(PYTHON), "-B", "-c",
             "from sqlalchemy import event; from app.database import engine; "
             "event.listen(engine, 'connect', lambda conn, record: conn.execute('PRAGMA foreign_keys=ON').close()); "
             "from app.main import app; import uvicorn; "
             f"uvicorn.run(app, host='127.0.0.1', port={cls.port}, lifespan='off')"], cwd=cls.work, env=cls.env,
            stdout=cls.log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        cls.addClassCleanup(cls.stop_server)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                # This focused test server deliberately disables lifespan so
                # production collectors and schedulers cannot run against its
                # copied database. Readiness correctly remains false until
                # lifespan startup; liveness is the startup probe for this
                # no-lifespan test process.
                if httpx.get(cls.base_url + "/health/live", timeout=1, trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if cls.process.poll() is not None:
                raise AssertionError((cls.work / "server.log").read_text(encoding="utf-8"))
            time.sleep(0.2)
        else:
            raise AssertionError("Real application did not become ready")
        cls.admin = cls.login(cls.username, cls.password)
        cls.addClassCleanup(cls.admin.close)
        cls.admin_id = cls.rows("SELECT id FROM users WHERE username=?", (cls.username,))[0][0]
        print("REAL_USER_DELETION_SERVER=" + cls.base_url, flush=True)

    @classmethod
    def stop_server(cls):
        cls.process.terminate()
        cls.process.wait(timeout=15)
        cls.log.close()

    @classmethod
    def run_python(cls, code):
        result = subprocess.run([str(PYTHON), "-B", "-c", code], cwd=cls.work, env=cls.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=45)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        return result.stdout.strip()

    @classmethod
    def rows(cls, query, params=()):
        with closing(sqlite3.connect(cls.database)) as db:
            return db.execute(query, params).fetchall()

    @classmethod
    def login(cls, username, password):
        client = httpx.Client(base_url=cls.base_url, trust_env=False, timeout=30)
        response = client.post("/auth/login", data={"username": username, "password": password})
        if response.status_code != 303 or "inew_session" not in client.cookies:
            client.close()
            raise AssertionError("Login failed: " + response.text[:250])
        return client

    def new_account(self, role="editor", username=None):
        username = username or "delete_target_" + uuid4().hex[:12]
        response = self.admin.post("/users/create", data={"username": username,
            "password": self.password, "full_name": "Account deletion test", "role_slug": role})
        self.assertEqual(response.status_code, 303, response.text[:250])
        user_id = self.rows("SELECT id FROM users WHERE username=?", (username,))[0][0]
        return user_id, username

    def delete_account(self, user_id, username, client=None, **kwargs):
        return (client or self.admin).post(f"/users/{user_id}/delete",
                                          data={"confirm_username": username}, **kwargs)

    def assert_notice(self, response, kind):
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertIn(kind, parse_qs(urlsplit(response.headers["location"]).query))

    def test_admin_can_delete_and_reuse_username_without_reviving_old_session(self):
        user_id, username = self.new_account()
        with closing(self.login(username, self.password)) as old_session:
            self.assertEqual(old_session.get("/users/me/password").status_code, 200)
            self.assert_notice(self.delete_account(user_id, username), "notice")
            self.assertEqual(self.rows("SELECT id FROM users WHERE id=?", (user_id,)), [])
            self.assertNotIn("@" + username, self.admin.get("/users").text)
            new_id, _ = self.new_account(role="admin", username=username)
            self.assertGreater(new_id, user_id)
            self.assertEqual(old_session.get("/users", headers={"Accept": "application/json"}).status_code, 401)
        audit = self.rows("SELECT user_id, details FROM action_logs WHERE action='delete_user' AND entity_id=?", (user_id,))
        self.assertEqual(audit[0][0], self.admin_id)
        self.assertIn(username, audit[0][1])

    def test_delete_button_exists_and_current_admin_has_no_delete_button(self):
        user_id, _ = self.new_account()
        html = self.admin.get("/users").text
        self.assertTrue(f'action="/users/{user_id}/delete"' in html, "Delete form missing from actual rendered user page")
        self.assertFalse(f'action="/users/{self.admin_id}/delete"' in html, "Current admin must not have a delete form")

    def test_current_account_cannot_be_deleted(self):
        self.assert_notice(self.delete_account(self.admin_id, self.username), "error")
        self.assertTrue(self.rows("SELECT id FROM users WHERE id=?", (self.admin_id,)))

    def test_missing_account_returns_visible_error(self):
        self.assert_notice(self.delete_account(2147483647, "missing"), "error")

    def test_confirmation_must_match_account(self):
        user_id, _ = self.new_account()
        self.assert_notice(self.delete_account(user_id, "wrong-account"), "error")
        self.assertTrue(self.rows("SELECT id FROM users WHERE id=?", (user_id,)))

    def test_non_admin_roles_and_anonymous_cannot_delete(self):
        target_id, target_name = self.new_account()
        for role in ("lead", "editor", "monitor", "viewer"):
            _, username = self.new_account(role)
            with closing(self.login(username, self.password)) as client:
                response = self.delete_account(target_id, target_name, client,
                                                headers={"Accept": "application/json"})
                self.assertEqual(response.status_code, 403, role)
        with httpx.Client(base_url=self.base_url, trust_env=False) as anonymous:
            self.assertEqual(self.delete_account(target_id, target_name, anonymous,
                headers={"Accept": "application/json"}).status_code, 401)
        self.assertTrue(self.rows("SELECT id FROM users WHERE id=?", (target_id,)))

    def test_foreign_origin_cannot_delete(self):
        user_id, username = self.new_account()
        response = self.delete_account(user_id, username,
            headers={"Origin": "https://unrelated.example", "Accept": "application/json"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.rows("SELECT id FROM users WHERE id=?", (user_id,)))

    def test_retains_related_content_and_legacy_history(self):
        user_id, username = self.new_account()
        output = self.run_python(
            "import json; from app.database import SessionLocal; "
            "from app.models import RawPost, RawPostEditHistory, WorkflowAuditLog, AiUsageLog, ActionLog, VoiceProfile, VoiceJob, LipsyncJob; "
            f"db=SessionLocal(); uid={user_id}; "
            "post=RawPost(title='Account deletion retention test',original_text='Keep this editorial content',assigned_to=uid); "
            "db.add(post); db.flush(); records=[RawPostEditHistory(raw_post_id=post.id,user_id=uid,new_text='Retain revision'), "
            "WorkflowAuditLog(raw_post_id=post.id,user_id=uid,action='claim'), "
            "AiUsageLog(user_id=uid,provider='local',model='retention-test',task='retention-test',action='retention-test'), "
            "ActionLog(user_id=uid,action='retention-test'), "
            "VoiceProfile(name='Retention test',reference_path='retained.wav',created_by_id=uid), "
            "VoiceJob(user_id=uid,voice_key='test',text='Retain job'), "
            "LipsyncJob(user_id=uid,source_media_path='retained.mp4')]; "
            "db.add_all(records); db.commit(); print(json.dumps({'post':post.id,'records':[r.id for r in records]})); db.close()")
        retained = json.loads(output.splitlines()[-1])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS deletion_legacy_history (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), content TEXT)")
            db.execute("INSERT INTO deletion_legacy_history(user_id, content) VALUES (?, 'retain legacy row')", (user_id,))
        before = self.rows("PRAGMA foreign_key_check")
        self.assert_notice(self.delete_account(user_id, username), "notice")
        self.assertEqual(self.rows("SELECT original_text, assigned_to, assigned_user_id FROM raw_posts WHERE id=?", (retained["post"],)),
                         [("Keep this editorial content", None, None)])
        for (table, column), record_id in zip([
            ("raw_post_edit_history", "user_id"), ("workflow_audit_logs", "user_id"),
            ("ai_usage_logs", "user_id"), ("action_logs", "user_id"),
            ("voice_profiles", "created_by_id"), ("voice_jobs", "user_id"),
            ("lipsync_jobs", "user_id")], retained["records"]):
            self.assertEqual(self.rows(f'SELECT "{column}" FROM "{table}" WHERE id=?', (record_id,)), [(None,)], table)
        self.assertEqual(self.rows("SELECT user_id, content FROM deletion_legacy_history"), [(None, "retain legacy row")])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), before)

    def test_failed_delete_rolls_back_detachment(self):
        user_id, username = self.new_account()
        self.run_python("from app.database import SessionLocal; from app.models import ActionLog; "
                        f"db=SessionLocal(); db.add(ActionLog(user_id={user_id},action='rollback-test',details='keep reference')); db.commit(); db.close()")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"CREATE TRIGGER reject_account_delete BEFORE DELETE ON users WHEN OLD.id={user_id} BEGIN SELECT RAISE(ABORT, 'real constraint failure'); END")
        try:
            self.assert_notice(self.delete_account(user_id, username), "error")
            self.assertTrue(self.rows("SELECT id FROM users WHERE id=?", (user_id,)))
            self.assertEqual(self.rows("SELECT user_id FROM action_logs WHERE action='rollback-test'"), [(user_id,)])
        finally:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DROP TRIGGER reject_account_delete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
