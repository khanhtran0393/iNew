"""Audit actual password endpoints on a SQLite backup; never mutate the live app."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_user_deletion import UserDeletionTests

OUTPUT = ROOT / "output" / "password-reset-audit"
OUTPUT.mkdir(parents=True, exist_ok=True)
checks = []


def credentials():
    with closing(sqlite3.connect((ROOT / "data" / "ak_news.db").as_uri() + "?mode=ro", uri=True)) as db:
        return dict(db.execute("SELECT id,password_hash FROM users"))


def check(name, passed, **observed):
    result = {"name": name, "passed": bool(passed), "observed": observed}
    checks.append(result)
    print(("PASS " if passed else "FAIL ") + name + " " + json.dumps(observed, ensure_ascii=False), flush=True)


before = credentials()
backend = UserDeletionTests
fixture = backend("test_current_account_cannot_be_deleted")
try:
    backend.setUpClass()
    assert urlsplit(backend.base_url).port != 8000
    print("REAL_PASSWORD_RESET_SERVER=" + backend.base_url, flush=True)

    def account(role="editor"):
        return fixture.new_account(role=role, username="reset_audit_" + uuid4().hex[:12])

    def reset(uid, password, client=None, path=None, **kwargs):
        return (client or backend.admin).post(path or f"/users/{uid}/reset-password",
                                               data={"new_password": password}, **kwargs)

    def login_status(username, password):
        with httpx.Client(base_url=backend.base_url, trust_env=False, timeout=15) as client:
            response = client.post("/auth/login", data={"username": username, "password": password})
            return {"status": response.status_code,
                    "authenticated": "inew_session" in client.cookies,
                    "location": response.headers.get("location", "")}

    uid, username = account()
    old_session = backend.login(username, backend.password)
    try:
        replacement = uuid4().hex
        response = reset(uid, replacement)
        new_login = login_status(username, replacement)
        old_login = login_status(username, backend.password)
        check("admin_normal_reset", response.status_code == 303 and new_login["authenticated"]
              and not old_login["authenticated"], reset_status=response.status_code,
              new_password_login=new_login["authenticated"], old_password_login=old_login["authenticated"])
        previous_cookie_status = old_session.get("/users/me/password", headers={"Accept": "application/json"}).status_code
        check("reset_revokes_previous_session", previous_cookie_status == 401,
              previous_session_status=previous_cookie_status, expected=401)
        page = backend.admin.get(response.headers["location"])
        check("reset_success_feedback", 'role="status"' in page.text,
              redirect=response.headers["location"], status_message_present='role="status"' in page.text)
    finally:
        old_session.close()

    uid, username = account()
    replacement = uuid4().hex
    response = reset(uid, replacement, path=f"/users/reset_password/{uid}")
    check("legacy_reset_route", response.status_code == 303 and login_status(username, replacement)["authenticated"],
          reset_status=response.status_code)

    for label, replacement in (("leading_trailing_spaces", " " + uuid4().hex + " "),
                               ("all_spaces", "        "), ("unicode_and_internal_space", "MậtKhẩu thử123")):
        uid, username = account()
        response = reset(uid, replacement)
        exact = login_status(username, replacement)
        trimmed = login_status(username, replacement.strip()) if replacement.strip() else {"authenticated": False}
        original = login_status(username, backend.password)
        rejected = response.status_code >= 400 or "error" in parse_qs(urlsplit(response.headers.get("location", "")).query)
        passed = exact["authenticated"] or (rejected and original["authenticated"])
        check("reset_" + label + "_remains_usable", passed, reset_status=response.status_code,
              exact_password_login=exact["authenticated"], trimmed_password_login=trimmed["authenticated"],
              previous_password_login=original["authenticated"])

    uid, username = account()
    response = reset(uid, "x")
    check("server_rejects_password_below_8_characters", not login_status(username, "x")["authenticated"]
          and login_status(username, backend.password)["authenticated"], reset_status=response.status_code,
          one_character_password_works=login_status(username, "x")["authenticated"])

    uid, username = account()
    response = reset(uid, "")
    check("empty_password_rejected", response.status_code == 422
          and login_status(username, backend.password)["authenticated"], status=response.status_code)
    response = backend.admin.post(f"/users/{uid}/reset-password", data={})
    check("missing_password_rejected", response.status_code == 422, status=response.status_code)

    uid, username = account()
    statuses = {}
    for role in ("lead", "editor", "monitor", "viewer"):
        _, actor = account(role)
        with closing(backend.login(actor, backend.password)) as client:
            statuses[role] = reset(uid, uuid4().hex, client,
                                   headers={"Accept": "application/json"}).status_code
    with httpx.Client(base_url=backend.base_url, trust_env=False) as anonymous:
        statuses["anonymous"] = reset(uid, uuid4().hex, anonymous,
                                      headers={"Accept": "application/json"}).status_code
    check("only_admin_can_reset", all(statuses[r] == 403 for r in ("lead", "editor", "monitor", "viewer"))
          and statuses["anonymous"] == 401 and login_status(username, backend.password)["authenticated"], **statuses)

    response = reset(2147483647, uuid4().hex)
    page = backend.admin.get(response.headers["location"])
    check("missing_account_reports_error", 'role="alert"' in page.text,
          status=response.status_code, redirect=response.headers["location"], error_present='role="alert"' in page.text)

    uid, username = account()
    replacement = uuid4().hex
    response = reset(uid, replacement, headers={"Origin": "http://127.0.0.1:1", "Accept": "application/json"})
    check("foreign_origin_authenticated_request_rejected", response.status_code == 403
          and login_status(username, backend.password)["authenticated"], status=response.status_code,
          replacement_password_works=login_status(username, replacement)["authenticated"],
          scope="HTTP request with valid admin cookie; browser SameSite behavior not implied")

    uid, username = account()
    with closing(backend.login(username, backend.password)) as client, closing(backend.login(username, backend.password)) as other_session:
        replacement = uuid4().hex
        wrong = client.post("/users/me/password", data={"current_password": "incorrect",
            "new_password": replacement, "confirm_password": replacement})
        mismatch = client.post("/users/me/password", data={"current_password": backend.password,
            "new_password": replacement, "confirm_password": "mismatch"})
        check("own_change_requires_current_password_and_confirmation",
              "err" in parse_qs(urlsplit(wrong.headers["location"]).query)
              and "err" in parse_qs(urlsplit(mismatch.headers["location"]).query)
              and login_status(username, backend.password)["authenticated"],
              incorrect_old_rejected="err" in parse_qs(urlsplit(wrong.headers["location"]).query),
              mismatch_rejected="err" in parse_qs(urlsplit(mismatch.headers["location"]).query))
        response = client.post("/users/me/password", data={"current_password": backend.password,
            "new_password": replacement, "confirm_password": replacement})
        check("own_change_normal", response.status_code == 303
              and login_status(username, replacement)["authenticated"], status=response.status_code)
        status = other_session.get("/users/me/password", headers={"Accept": "application/json"}).status_code
        check("own_change_revokes_other_old_session", status == 401, previous_session_status=status)

    uid, username = account()
    with closing(backend.login(username, backend.password)) as client:
        replacement = " " + uuid4().hex + " "
        response = client.post("/users/me/password", data={"current_password": backend.password,
            "new_password": replacement, "confirm_password": replacement})
        usable = login_status(username, replacement)["authenticated"]
        rejected = "err" in parse_qs(urlsplit(response.headers.get("location", "")).query)
        check("own_change_spaces_remains_usable", usable or (rejected and login_status(username, backend.password)["authenticated"]),
              response_status=response.status_code, new_password_login=usable, rejection_reported=rejected)

    uid, username = account()
    with closing(backend.login(username, backend.password)) as client:
        response = client.post("/users/me/password", data={"current_password": backend.password,
            "new_password": "x", "confirm_password": "x"})
        check("own_change_server_rejects_short_password", not login_status(username, "x")["authenticated"],
              status=response.status_code, one_character_password_works=login_status(username, "x")["authenticated"])

    uid, username = account()
    old_hash = backend.rows("SELECT password_hash FROM users WHERE id=?", (uid,))[0][0]
    with closing(sqlite3.connect(backend.database)) as db, db:
        db.execute(f"CREATE TRIGGER audit_password_write_failure BEFORE UPDATE OF password_hash ON users WHEN OLD.id={uid} BEGIN SELECT RAISE(ABORT, 'audit forced database write failure'); END")
    try:
        response = reset(uid, uuid4().hex)
        unchanged = backend.rows("SELECT password_hash FROM users WHERE id=?", (uid,))[0][0] == old_hash
        check("database_failure_preserves_password", unchanged and login_status(username, backend.password)["authenticated"],
              status=response.status_code, original_password_preserved=unchanged)
        check("database_failure_reports_actionable_error", response.status_code != 500,
              status=response.status_code, body=response.text[:80])
    finally:
        with closing(sqlite3.connect(backend.database)) as db, db:
            db.execute("DROP TRIGGER audit_password_write_failure")

    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node executable unavailable for actual browser verification")
    browser_env = backend.env.copy()
    browser_env.update({"INEW_TEST_BASE_URL": backend.base_url, "INEW_TEST_USERNAME": backend.username,
                        "INEW_TEST_PASSWORD": backend.password, "INEW_TEST_OUTPUT": str(OUTPUT)})
    browser = subprocess.run([node, str(ROOT / "scripts_reconstruct" / "audit_password_reset.cjs")],
                             cwd=ROOT, env=browser_env, capture_output=True, text=True, encoding="utf-8", timeout=100)
    print(browser.stdout, end="", flush=True)
    if browser.returncode:
        print(browser.stderr, flush=True)
        raise RuntimeError("Browser audit did not complete")
    browser_report = json.loads((OUTPUT / "browser-audit.json").read_text(encoding="utf-8"))
    check("browser_normal_reset_flow", browser_report["normal_login_works"]
          and not browser_report["old_password_works"], **browser_report)
finally:
    backend.doClassCleanups()
    after = credentials()
    changed = [uid for uid, value in before.items() if after.get(uid) != value]
    check("live_account_credentials_unchanged", not changed,
          original_accounts_checked=len(before), original_credentials_changed=len(changed))
    report = {"verified_at": datetime.now(timezone.utc).isoformat(),
              "application_source_modified": False, "checks": checks,
              "passed": sum(c["passed"] for c in checks), "failed": sum(not c["passed"] for c in checks),
              "server_url": getattr(backend, "base_url", None),
              "isolated_database": str(getattr(backend, "database", ""))}
    (OUTPUT / "audit-results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"AUDIT_RESULT passed={report['passed']} failed={report['failed']} total={len(checks)}", flush=True)

sys.exit(1 if any(not c["passed"] for c in checks) else 0)
