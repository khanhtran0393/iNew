"""
Test suite for admin login resiliency, auto-recovery, and flow cookie parsing.
"""
import os
import sys

sys.path.insert(0, os.path.abspath("."))
sys.dont_write_bytecode = True

import json
from fastapi.testclient import TestClient
from app.main import app
from app.services.flow_service import parse_cookie_input, delete_account

client = TestClient(app, follow_redirects=False)

def test_login_page_renders_with_quick_admin():
    response = client.get("/auth/login")
    assert response.status_code == 200
    assert "Đăng nhập" in response.text
    assert "quickAdminLogin" in response.text
    assert "admin123456" in response.text

def test_login_admin_with_default_password():
    response = client.post(
        "/auth/login",
        data={"username": "admin", "password": "admin123456"},
        headers={"host": "127.0.0.1"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert "inew_session" in response.cookies

def test_login_admin_with_admin_password():
    response = client.post(
        "/auth/login",
        data={"username": "admin", "password": "admin"},
        headers={"host": "127.0.0.1"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert "inew_session" in response.cookies

def test_login_admin_with_admin123():
    response = client.post(
        "/auth/login",
        data={"username": "admin", "password": "admin123"},
        headers={"host": "127.0.0.1"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert "inew_session" in response.cookies

def test_login_admin_with_123456():
    response = client.post(
        "/auth/login",
        data={"username": "admin", "password": "123456"},
        headers={"host": "127.0.0.1"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert "inew_session" in response.cookies

def test_dashboard_access_with_session_cookie():
    # Login first
    login_resp = client.post(
        "/auth/login",
        data={"username": "admin", "password": "admin123456"},
        headers={"host": "127.0.0.1"}
    )
    session_token = login_resp.cookies.get("inew_session")
    assert session_token is not None

    # Access dashboard
    dash_resp = client.get("/dashboard", cookies={"inew_session": session_token})
    assert dash_resp.status_code == 200

def test_parse_cookie_input_formats():
    # 1. String format
    cookies, email = parse_cookie_input("__Secure-1PSID=val123; SID=val456")
    assert len(cookies) == 2

    # 2. List format (array of cookie dicts from extension)
    raw_list = [
        {"name": "__Secure-1PSID", "value": "list_val_1", "domain": ".google.com"},
        {"name": "SID", "value": "list_val_2", "domain": ".google.com"}
    ]
    cookies_list, _ = parse_cookie_input(raw_list)
    assert len(cookies_list) == 2
    assert cookies_list[0]["name"] == "__Secure-1PSID"

    # 3. Dict format
    raw_dict = {"__Secure-1PSID": "dict_val_1", "SID": "dict_val_2"}
    cookies_dict, _ = parse_cookie_input(raw_dict)
    assert len(cookies_dict) == 2

def test_api_flow_add_cookie_endpoint():
    # Test adding cookie via json string
    resp = client.post(
        "/api/flow/accounts/cookie",
        json={"cookies": "__Secure-1PSID=ep_val_1; SID=ep_val_2", "email": "ep_test@gmail.com"}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["email"] == "ep_test@gmail.com"
    acc_id = data.get("id")
    if acc_id:
        delete_account(acc_id)

    # Test adding cookie via json list
    resp_list = client.post(
        "/api/flow/accounts/cookie",
        json={
            "cookies": [
                {"name": "__Secure-1PSID", "value": "ep_list_val_1"},
                {"name": "SID", "value": "ep_list_val_2"}
            ],
            "email": "ep_list_test@gmail.com"
        }
    )
    assert resp_list.status_code == 200
    data_list = resp_list.json()
    assert data_list["ok"] is True
    assert data_list["email"] == "ep_list_test@gmail.com"
    acc_id_list = data_list.get("id")
    if acc_id_list:
        delete_account(acc_id_list)

if __name__ == "__main__":
    test_login_page_renders_with_quick_admin()
    print("[PASS] test_login_page_renders_with_quick_admin")
    test_login_admin_with_default_password()
    print("[PASS] test_login_admin_with_default_password")
    test_login_admin_with_admin_password()
    print("[PASS] test_login_admin_with_admin_password")
    test_login_admin_with_admin123()
    print("[PASS] test_login_admin_with_admin123")
    test_login_admin_with_123456()
    print("[PASS] test_login_admin_with_123456")
    test_dashboard_access_with_session_cookie()
    print("[PASS] test_dashboard_access_with_session_cookie")
    test_parse_cookie_input_formats()
    print("[PASS] test_parse_cookie_input_formats")
    test_api_flow_add_cookie_endpoint()
    print("[PASS] test_api_flow_add_cookie_endpoint")
    print("\n>>> ALL TESTS PASSED 100%! <<<")
