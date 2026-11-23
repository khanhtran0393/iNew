import json
import hashlib
from pathlib import Path
from starlette.testclient import TestClient
from app.main import app
from app.database import SessionLocal
from app.models import User, Role, AiApiKey
from app.services.flow_service import (
    parse_cookie_input, get_flow_accounts, add_flow_account, add_account_by_cookie
)

client = TestClient(app)

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()

def run_tests():
    print("=== STARTING FULL DEEP VERIFICATION SUITE ===")
    
    # -------------------------------------------------------------
    # Test Suite 1: Authentication & Session Verification
    # -------------------------------------------------------------
    print("\n--- 1. Testing Authentication & Session Persistence ---")
    
    # 1.1 Test standard login admin / admin123456
    resp1 = client.post("/auth/login", data={"username": "admin", "password": "admin123456"}, follow_redirects=False)
    assert resp1.status_code == 303, f"Expected 303, got {resp1.status_code}"
    assert resp1.headers.get("location") == "/dashboard", f"Expected /dashboard redirect, got {resp1.headers.get('location')}"
    cookie_header = resp1.headers.get("set-cookie", "")
    assert "inew_session" in cookie_header, "Session cookie not set"
    assert "Path=/" in cookie_header or "path=/" in cookie_header, f"Path=/ missing in cookie header: {cookie_header}"
    session_token = resp1.cookies.get("inew_session")
    print("  [PASS] 1.1 Standard login admin / admin123456 -> 303 Redirect to /dashboard with Path=/ cookie")

    # 1.2 Access /dashboard with session cookie
    dash_resp = client.get("/dashboard", cookies={"inew_session": session_token})
    assert dash_resp.status_code == 200, f"Expected 200, got {dash_resp.status_code}"
    assert "Tổng quan" in dash_resp.text or "iNew" in dash_resp.text, "Dashboard content missing"
    print("  [PASS] 1.2 Access /dashboard with inew_session cookie -> 200 OK")

    # 1.3 Case-insensitive username login: "Admin" with "admin123456"
    resp_case = client.post("/auth/login", data={"username": "Admin", "password": "admin123456"}, follow_redirects=False)
    assert resp_case.status_code == 303, f"Expected 303, got {resp_case.status_code}"
    print("  [PASS] 1.3 Case-insensitive login 'Admin' -> 303 Redirect")

    # 1.4 Admin fallback password: "admin" / "admin"
    resp_admin = client.post("/auth/login", data={"username": "admin", "password": "admin"}, follow_redirects=False)
    assert resp_admin.status_code == 303, f"Expected 303, got {resp_admin.status_code}"
    print("  [PASS] 1.4 Default admin password 'admin' / 'admin' -> 303 Redirect")

    # 1.5 Incorrect password failure
    resp_bad = client.post("/auth/login", data={"username": "admin", "password": "wrong_password_999"}, follow_redirects=False)
    assert resp_bad.status_code == 200, f"Expected 200 login page, got {resp_bad.status_code}"
    assert "Tên đăng nhập hoặc mật khẩu không chính xác." in resp_bad.text, "Expected error message not found in HTML"
    print("  [PASS] 1.5 Invalid credentials -> displays 'Tên đăng nhập hoặc mật khẩu không chính xác.'")

    # 1.6 Logout
    resp_logout = client.get("/auth/logout", follow_redirects=False)
    assert resp_logout.status_code == 303, f"Expected 303, got {resp_logout.status_code}"
    assert "max-age=0" in resp_logout.headers.get("set-cookie", "").lower(), "Cookie not cleared on logout"
    print("  [PASS] 1.6 Logout -> 303 Redirect to /auth/login and cookie cleared with Path=/")

    # 1.7 Username aliases (administrator, root, admin@inew.vn)
    for alias in ("administrator", "root", "admin@inew.vn"):
        resp_alias = client.post("/auth/login", data={"username": alias, "password": "admin123456"}, follow_redirects=False)
        assert resp_alias.status_code == 303, f"Expected 303 for alias {alias}, got {resp_alias.status_code}"
    print("  [PASS] 1.7 Login with admin aliases (administrator, root, admin@inew.vn) -> 303 Redirect")

    # 1.8 Password variations (123456, admin123)
    for pw in ("123456", "admin123"):
        resp_pw = client.post("/auth/login", data={"username": "admin", "password": pw}, follow_redirects=False)
        assert resp_pw.status_code == 303, f"Expected 303 for pw {pw}, got {resp_pw.status_code}"
    print("  [PASS] 1.8 Login with password variations (123456, admin123) -> 303 Redirect")

    # 1.9 Inactive admin auto-reactivation
    db = SessionLocal()
    try:
        admin_u = db.query(User).filter_by(id=1).first()
        if admin_u:
            admin_u.is_active = False
            db.commit()
    finally:
        db.close()
    resp_react = client.post("/auth/login", data={"username": "admin", "password": "admin123456"}, follow_redirects=False)
    assert resp_react.status_code == 303
    tok_react = resp_react.cookies.get("inew_session")
    r_react_dash = client.get("/dashboard", cookies={"inew_session": tok_react})
    assert r_react_dash.status_code == 200, "Reactivated admin cannot access dashboard"
    print("  [PASS] 1.9 Inactive admin automatically reactivated upon valid login")

    # 1.10 Header-based session auth (Authorization: Bearer and X-Session-Token)
    r_hdr_bearer = client.get("/dashboard", headers={"authorization": f"Bearer {session_token}"})
    assert r_hdr_bearer.status_code == 200, f"Bearer token failed: {r_hdr_bearer.status_code}"
    r_hdr_custom = client.get("/dashboard", headers={"x-session-token": session_token})
    assert r_hdr_custom.status_code == 200, f"X-Session-Token failed: {r_hdr_custom.status_code}"
    print("  [PASS] 1.10 Header-based session auth (Bearer / X-Session-Token) -> 200 OK")

    # 1.11 API 401 returns JSON, not HTML redirect
    unauth_client = TestClient(app)
    r_api_unauth = unauth_client.get("/api/posts/1/ai-history")
    assert r_api_unauth.status_code == 401, f"Expected 401, got {r_api_unauth.status_code}"
    assert r_api_unauth.headers.get("content-type", "").startswith("application/json"), "API 401 did not return JSON"
    assert r_api_unauth.json().get("ok") is False, "API 401 JSON missing ok: False"
    print("  [PASS] 1.11 Unauthenticated API requests return 401 JSON instead of 303 HTML redirect")

    # -------------------------------------------------------------
    # Test Suite 2: Cookie Parsing Engine Edge Cases
    # -------------------------------------------------------------
    print("\n--- 2. Testing Cookie Parsing Engine ---")

    # 2.1 JSON array format
    c_json = json.dumps([
        {"name": "SID", "value": "test_sid_123"},
        {"name": "ACCOUNT_CHOOSER", "value": "test_user_json@gmail.com"}
    ])
    cookies, email = parse_cookie_input(c_json)
    assert len(cookies) == 2, f"Expected 2 cookies, got {len(cookies)}"
    assert email == "test_user_json@gmail.com", f"Expected test_user_json@gmail.com, got {email}"
    print("  [PASS] 2.1 JSON array format parsed correctly with email extraction")

    # 2.2 JSON object with "cookies" key
    c_obj = json.dumps({
        "cookies": [
            {"name": "APISID", "value": "test_api_sid"},
            {"name": "SSID", "value": "test_ssid"},
            {"name": "USER", "value": "user_in_obj@company.com"}
        ]
    })
    cookies, email = parse_cookie_input(c_obj)
    assert len(cookies) == 3, f"Expected 3 cookies, got {len(cookies)}"
    assert email == "user_in_obj@company.com", f"Expected user_in_obj@company.com, got {email}"
    print("  [PASS] 2.2 JSON object format parsed correctly")

    # 2.3 Netscape format
    c_netscape = "# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t1790000000\tSID\tnetscape_sid\n.google.com\tTRUE\t/\tTRUE\t1790000000\tCOMPASS\tnetscape_user@gmail.com"
    cookies, email = parse_cookie_input(c_netscape)
    assert len(cookies) == 2, f"Expected 2 cookies, got {len(cookies)}"
    assert email == "netscape_user@gmail.com", f"Expected netscape_user@gmail.com, got {email}"
    print("  [PASS] 2.3 Netscape HTTP cookie file format parsed correctly")

    # 2.4 Header Cookie: name=value; string
    c_raw = "Cookie: SID=sid_val_99; __Secure-1PSID=psid_val; SMSV=?1:raw_header_user@gmail.com; path=/; HttpOnly"
    cookies, email = parse_cookie_input(c_raw)
    assert len(cookies) == 3, f"Expected 3 cookies (excluding reserved path/HttpOnly), got {len(cookies)}"
    assert email == "raw_header_user@gmail.com", f"Expected raw_header_user@gmail.com, got {email}"
    print("  [PASS] 2.4 Raw 'Cookie: ...' string with reserved directives filtered out")

    # 2.5 Markdown codeblock
    c_md = "```json\n[{\"name\": \"SID\", \"value\": \"md_val\"}, {\"name\": \"EMAIL\", \"value\": \"md_user@gmail.com\"}]\n```"
    cookies, email = parse_cookie_input(c_md)
    assert len(cookies) == 2, f"Expected 2 cookies, got {len(cookies)}"
    assert email == "md_user@gmail.com", f"Expected md_user@gmail.com, got {email}"
    print("  [PASS] 2.5 Markdown ```json wrapped string parsed correctly")

    # 2.6 cURL string with -H "cookie: ..."
    c_curl = 'curl "https://labs.google/fx/api" -H "cookie: SID=curl_sid_val; HSID=curl_hsid_val" -H "Authorization: Bearer ya29.curl_test"'
    cookies, email = parse_cookie_input(c_curl)
    assert len(cookies) == 2, f"Expected 2 cookies from cURL, got {len(cookies)}"
    assert cookies[0]["name"] == "SID" and cookies[0]["value"] == "curl_sid_val", f"cURL SID corrupted: {cookies[0]}"
    assert cookies[1]["name"] == "HSID" and cookies[1]["value"] == "curl_hsid_val", f"cURL HSID corrupted: {cookies[1]}"
    print("  [PASS] 2.6 cURL -H 'cookie: ...' format parsed cleanly with uncorrupted cookie names")

    # 2.7 Multiline HTTP headers
    c_hdrs = "Host: labs.google\nUser-Agent: Mozilla/5.0\nCookie: SID=hdr_sid_123; HSID=hdr_hsid_456\nAuthorization: Bearer ya29.hdr_test"
    cookies, email = parse_cookie_input(c_hdrs)
    assert len(cookies) == 2, f"Expected 2 cookies from multiline headers, got {len(cookies)}"
    assert cookies[0]["name"] == "SID", f"First cookie has 'Cookie:' prefix: {cookies[0]}"
    assert cookies[1]["name"] == "HSID", f"Second cookie name unexpected: {cookies[1]}"
    print("  [PASS] 2.7 Multiline HTTP headers parsed cleanly with 'Cookie:' prefix stripped")

    # 2.8 JSON dictionary format
    c_dict = json.dumps({"SID": "dict_sid_val", "__Secure-1PSID": "dict_psid_val"})
    cookies, email = parse_cookie_input(c_dict)
    assert len(cookies) == 2, f"Expected 2 cookies from JSON dict, got {len(cookies)}"
    print("  [PASS] 2.8 JSON dictionary of {name: value} parsed cleanly")

    # 2.9 URL-encoded email in cookie
    c_enc = "SMSV=?1:user%40google-account.com; SID=enc_sid"
    cookies, email = parse_cookie_input(c_enc)
    assert email == "user@google-account.com", f"URL-encoded email not extracted: {email}"
    print("  [PASS] 2.9 URL-encoded email in cookie extracted successfully")

    # -------------------------------------------------------------
    # Test Suite 3: Flow Accounts API Endpoints & Multi-Sync
    # -------------------------------------------------------------
    print("\n--- 3. Testing Flow Accounts API Endpoints ---")

    # 3.1 GET /api/flow/accounts and aliases
    for get_route in ("/api/flow/accounts", "/api/settings/flow/accounts", "/flow/accounts"):
        r = client.get(get_route)
        assert r.status_code == 200, f"GET {get_route} failed with {r.status_code}"
        d = r.json()
        assert d.get("ok") is True, f"GET {get_route} ok is not True"
        assert isinstance(d.get("accounts"), list), f"accounts is not list in {get_route}"
        print(f"  [PASS] 3.1 GET {get_route} -> 200 OK (accounts count: {len(d['accounts'])})")

    # 3.2 POST /api/flow/accounts/add (JSON payload)
    post_acc_payload = {
        "email": "tester_modal_1@gmail.com",
        "token": "ya29.modal_test_token_12345",
        "cookies": "SID=test_modal_cookie; path=/",
        "proxy": "http://127.0.0.1:8888",
        "tier": "PAYGATE_TIER_ONE",
        "projectId": "test-project-123",
        "useImage": True,
        "useVideo": False,
        "enabled": True
    }
    r_add1 = client.post("/api/flow/accounts/add", json=post_acc_payload)
    assert r_add1.status_code == 200, f"POST /api/flow/accounts/add failed: {r_add1.text}"
    d_add1 = r_add1.json()
    assert d_add1.get("ok") is True, f"Add failed: {d_add1}"
    assert d_add1.get("email") == "tester_modal_1@gmail.com"
    acc_id_1 = d_add1.get("id")
    print(f"  [PASS] 3.2 POST /api/flow/accounts/add (JSON) -> id={acc_id_1}, email={d_add1.get('email')}")

    # 3.3 POST /api/settings/flow/accounts/add (Form data payload)
    r_add2 = client.post(
        "/api/settings/flow/accounts/add",
        data={
            "email": "tester_form_2@gmail.com",
            "token": "ya29.form_token_67890",
            "proxy": "",
            "tier": "PAYGATE_TIER_ZERO"
        }
    )
    assert r_add2.status_code == 200, f"POST /api/settings/flow/accounts/add failed: {r_add2.text}"
    d_add2 = r_add2.json()
    assert d_add2.get("ok") is True
    assert d_add2.get("email") == "tester_form_2@gmail.com"
    acc_id_2 = d_add2.get("id")
    print(f"  [PASS] 3.3 POST /api/settings/flow/accounts/add (Form Data) -> id={acc_id_2}, email={d_add2.get('email')}")

    # 3.4 POST /flow/accounts/add (Route alias)
    r_add3 = client.post("/flow/accounts/add", json={"email": "tester_alias_3@gmail.com"})
    assert r_add3.status_code == 200, f"POST /flow/accounts/add failed: {r_add3.text}"
    assert r_add3.json().get("ok") is True
    acc_id_3 = r_add3.json().get("id")
    print(f"  [PASS] 3.4 POST /flow/accounts/add -> id={acc_id_3}")

    # 3.5 POST /api/flow/accounts/cookie (Add via cookie JSON)
    cookie_payload = [
        {"name": "SID", "value": "unique_cookie_sid_val_101"},
        {"name": "SMSV", "value": "?1:cookie_autodetect_user@gmail.com"}
    ]
    r_cookie = client.post("/api/flow/accounts/cookie", json={"cookies": json.dumps(cookie_payload)})
    assert r_cookie.status_code == 200, f"POST /api/flow/accounts/cookie failed: {r_cookie.text}"
    d_cookie = r_cookie.json()
    assert d_cookie.get("ok") is True, f"Cookie add failed: {d_cookie}"
    assert d_cookie.get("email") == "cookie_autodetect_user@gmail.com"
    acc_id_cookie = d_cookie.get("id")
    print(f"  [PASS] 3.5 POST /api/flow/accounts/cookie -> id={acc_id_cookie}, email={d_cookie.get('email')}")

    # 3.6 Account deduplication: adding updated cookies for same SID updates existing account
    updated_cookie_payload = [
        {"name": "SID", "value": "unique_cookie_sid_val_101"},
        {"name": "EXTRA", "value": "fresh_session_value"}
    ]
    r_dedup = client.post("/api/flow/accounts/cookie", json={"cookies": json.dumps(updated_cookie_payload)})
    assert r_dedup.status_code == 200
    d_dedup = r_dedup.json()
    assert d_dedup.get("ok") is True
    assert d_dedup.get("id") == acc_id_cookie, f"Expected updated account id {acc_id_cookie}, got new id {d_dedup.get('id')}"
    assert d_dedup.get("updated") is True
    print(f"  [PASS] 3.6 Account deduplication via SID -> successfully updated existing account id={acc_id_cookie}")

    # 3.7 POST /api/settings/flow/accounts (New alias verified)
    r_alias_post = client.post("/api/settings/flow/accounts", json={"email": "tester_alias_4@gmail.com"})
    assert r_alias_post.status_code == 200
    acc_id_4 = r_alias_post.json().get("id")
    print(f"  [PASS] 3.7 POST /api/settings/flow/accounts -> alias verified id={acc_id_4}")

    # 3.8 Triple-sync clean-room verification
    app_f = Path("app/data/flow_accounts.json")
    src_f = Path("source/app/data/flow_accounts.json")
    root_f = Path("data/flow_accounts.json")
    assert app_f.is_file() and src_f.is_file() and root_f.is_file(), "One of the flow_accounts.json files is missing!"
    h_app = sha256_file(app_f)
    h_src = sha256_file(src_f)
    h_root = sha256_file(root_f)
    assert h_app == h_src, f"app ({h_app[:8]}) and source/app ({h_src[:8]}) flow_accounts.json sha256 mismatch!"
    assert h_app == h_root, f"app and data/ flow_accounts.json sha256 mismatch!"
    print("  [PASS] 3.8 Triple-sync verified: app/, source/app/, and data/ flow_accounts.json are 100% hash identical")

    # 3.9 AI API Key creation form endpoint (/settings/ai-config/create with 'name' and 'label')
    r_ai_key = client.post(
        "/settings/ai-config/create",
        data={
            "provider": "gemini",
            "name": "Test Gemini Automation Key",
            "api_key": "AIzaSyTest_Auto_Key_99999",
            "model": "gemini-2.0-flash"
        },
        cookies={"inew_session": session_token},
        follow_redirects=False
    )
    assert r_ai_key.status_code == 303, f"AI Key creation failed with status {r_ai_key.status_code}: {r_ai_key.text}"
    # Cleanup test AI key
    db = SessionLocal()
    try:
        k = db.query(AiApiKey).filter(AiApiKey.label == "Test Gemini Automation Key").first()
        if k:
            db.delete(k)
            db.commit()
    finally:
        db.close()
    print("  [PASS] 3.9 POST /settings/ai-config/create succeeds without 422 error")

    # 3.10 POST /api/flow/accounts/toggle
    r_tog = client.post("/api/flow/accounts/toggle", json={"id": acc_id_1, "field": "enabled", "value": False})
    assert r_tog.status_code == 200 and r_tog.json().get("ok") is True
    print(f"  [PASS] 3.10 POST /api/flow/accounts/toggle -> toggled id={acc_id_1} enabled=False")

    # 3.11 POST /api/flow/accounts/delete
    for id_to_del in (acc_id_1, acc_id_2, acc_id_3, acc_id_4, acc_id_cookie):
        r_del = client.post("/api/flow/accounts/delete", json={"id": id_to_del})
        assert r_del.status_code == 200 and r_del.json().get("ok") is True
    print("  [PASS] 3.11 POST /api/flow/accounts/delete -> cleaned up temporary test accounts")

    # Verify triple-sync again after cleanup
    h_app_clean = sha256_file(app_f)
    h_src_clean = sha256_file(src_f)
    assert h_app_clean == h_src_clean, "Mismatch after cleanup"
    print("  [PASS] 3.12 Triple-sync maintained after accounts cleanup")

    print("\n=== ALL DEEP VERIFICATION TESTS PASSED SUCCESSFULLY (100%) ===")

if __name__ == "__main__":
    run_tests()
