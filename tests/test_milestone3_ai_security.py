#!/usr/bin/env python3
# tests/test_milestone3_ai_security.py
"""
Comprehensive Milestone 3 Test Suite:
F12: AI Specialized Tasks Resolution & Exception Fix
F13: OCR & Multimodal Task Implementation
F14: Session Security & Secret Hardening
F15: Admin Backdoor Elimination & RBAC Fix
F16: Universal Entitlement Thread Safety
"""

import os
import sys
sys.dont_write_bytecode = True

import asyncio
import shutil
import tempfile
import time
import json
import base64
import hmac
import hashlib
import unittest
import threading
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.config import settings
from app.database import SessionLocal, get_db
from app.models import User, Role, AiApiKey, AiTaskRoute, RawPost, RawPostMedia
from app.init_db import hash_password, verify_password
from app.services.llm_providers import complete, LLMError
from app.services.ai_key_router import resolve_candidates, IMAGE_CAPABLE_PROVIDERS, TEXT_CAPABLE_PROVIDERS, VISION_CAPABLE_PROVIDERS
from app.services.ai_copilot import _complete_with_fallback, run_ai_action, describe_media
from app.web.auth import create_session_token, verify_session_token, set_session_cookie, SESSION_TTL_SECONDS
from app.web.routes.setup_routes import setup_admin, setup_telegram_api, setup_bot, setup_finish
import app.services.licensing as licensing_module
from tests.test_harness import IsolatedDatabaseHarness, create_sample_png_bytes


class TestMilestone3AiSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._original_data_root = settings.DATA_ROOT_PATH
        cls._temporary_data_root_context = tempfile.TemporaryDirectory(prefix="inew_m3_data_")
        cls._temporary_data_root = Path(cls._temporary_data_root_context.name)
        settings.DATA_ROOT_PATH = cls._temporary_data_root
        cls.harness = IsolatedDatabaseHarness()
        cls.client = TestClient(app, raise_server_exceptions=False)
        cls.db = SessionLocal()
        # Ensure standard roles exist in test DB
        admin_role = cls.db.query(Role).filter_by(slug="admin").first()
        if not admin_role:
            admin_role = Role(name="Admin", slug="admin", permissions_json='["*"]')
            cls.db.add(admin_role)
        editor_role = cls.db.query(Role).filter_by(slug="editor").first()
        if not editor_role:
            editor_role = Role(name="Editor", slug="editor", permissions_json='["edit"]')
            cls.db.add(editor_role)
        cls.db.commit()

        # Create or update an admin user with a known strong password
        cls.admin_user = cls.db.query(User).filter_by(username="test_admin_m3").first()
        if not cls.admin_user:
            cls.admin_user = User(
                username="test_admin_m3",
                password_hash=hash_password("SuperSecretAdminPassword2026!"),
                full_name="M3 Admin Tester",
                role_id=admin_role.id,
                is_active=True
            )
            cls.db.add(cls.admin_user)
            cls.db.commit()
            cls.db.refresh(cls.admin_user)
        else:
            cls.admin_user.password_hash = hash_password("SuperSecretAdminPassword2026!")
            cls.db.commit()

        # Create an editor user
        cls.editor_user = cls.db.query(User).filter_by(username="test_editor_m3").first()
        if not cls.editor_user:
            cls.editor_user = User(
                username="test_editor_m3",
                password_hash=hash_password("EditorPass123!"),
                full_name="M3 Editor Tester",
                role_id=editor_role.id,
                is_active=True
            )
            cls.db.add(cls.editor_user)
            cls.db.commit()
            cls.db.refresh(cls.editor_user)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.db.close()
            cls.harness.teardown()
        finally:
            settings.DATA_ROOT_PATH = cls._original_data_root
            cls._temporary_data_root_context.cleanup()

    # =========================================================================
    # F12: AI Specialized Tasks Resolution & Exception Fix
    # =========================================================================

    def test_f12_complete_raises_llm_error_on_missing_api_key(self):
        """complete() must raise LLMError when API key is missing (instead of returning a string)."""
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            with self.assertRaises(LLMError) as ctx:
                loop.run_until_complete(
                    complete(provider="openai", api_key="", prompt="test prompt")
                )
            self.assertIn("Chưa cấu hình API Key", str(ctx.exception))

            with self.assertRaises(LLMError) as ctx2:
                loop.run_until_complete(
                    complete(provider="gemini", api_key="", prompt="test prompt")
                )
            self.assertIn("Chưa cấu hình API Key", str(ctx2.exception))
        finally:
            loop.close()

    def test_f12_complete_raises_llm_error_on_unsupported_provider(self):
        """complete() must raise LLMError on completely unknown provider."""
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            with self.assertRaises(LLMError) as ctx:
                loop.run_until_complete(
                    complete(provider="nonexistent_alien_provider", api_key="some_key", prompt="hi")
                )
            self.assertIn("Unsupported LLM provider", str(ctx.exception))
        finally:
            loop.close()

    def test_f12_complete_with_fallback_catches_error_and_engages_backup(self):
        """_complete_with_fallback must catch LLMError from candidate 1 and seamlessly fall back to candidate 2."""
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            candidates = [
                {"provider": "gemini", "api_key": "", "model": "gemini-1.5-flash"},  # Fails with LLMError
                {"provider": "openai", "api_key": "valid_key", "model": "gpt-4o-mini"}  # Backup candidate
            ]

            async def mock_complete(*args, **kwargs):
                prov = kwargs.get("provider")
                if prov == "gemini":
                    raise LLMError("Gemini Key Missing")
                elif prov == "openai":
                    return "Backup candidate OpenAI response succeeded!"
                raise LLMError("Unknown")

            with patch("app.services.ai_copilot.complete", side_effect=mock_complete):
                result = loop.run_until_complete(
                    _complete_with_fallback(candidates, "Hello fallback test")
                )
                self.assertEqual(result, "Backup candidate OpenAI response succeeded!")
        finally:
            loop.close()

    def test_f12_resolve_candidates_no_cross_domain_pollution(self):
        """resolve_candidates must avoid cross-domain pollution: image_gen gets only image providers, text gets text."""
        # 1. image_gen candidates
        img_cands = resolve_candidates("image_gen")
        for cand in img_cands:
            prov = (cand.get("provider") or "").lower().strip()
            self.assertIn(
                prov,
                IMAGE_CAPABLE_PROVIDERS,
                f"Cross-domain pollution detected! Non-image provider '{prov}' was routed for task 'image_gen'"
            )
            self.assertNotIn(
                prov,
                {"deepseek", "anthropic", "groq"},
                f"Text-only provider '{prov}' found in image_gen candidates!"
            )

        # 2. rewrite candidates
        rewrite_cands = resolve_candidates("rewrite")
        for cand in rewrite_cands:
            prov = (cand.get("provider") or "").lower().strip()
            self.assertNotIn(
                prov,
                {"flow", "kira", "xkiro"},
                f"Image-only provider '{prov}' found in text rewrite candidates!"
            )

        # 3. media_describe candidates
        media_cands = resolve_candidates("media_describe")
        for cand in media_cands:
            prov = (cand.get("provider") or "").lower().strip()
            self.assertNotIn(
                prov,
                {"flow", "kira", "xkiro"},
                f"Image-only provider '{prov}' found in media_describe candidates!"
            )

    # =========================================================================
    # F13: OCR & Multimodal Task Implementation
    # =========================================================================

    def test_f13_ai_copilot_specialized_prompts(self):
        """run_ai_action must use specialized prompts for verify and smart_crop."""
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            captured_prompts = []

            async def mock_fallback(candidates, prompt, **kwargs):
                captured_prompts.append(prompt)
                return "Mock AI Result"

            dummy_cands = [{"provider": "gemini", "api_key": "test_key", "model": "gemini-1.5-flash"}]

            with patch("app.services.ai_copilot._collect_ai_candidates", return_value=dummy_cands):
                with patch("app.services.ai_copilot._complete_with_fallback", side_effect=mock_fallback):
                    # 1. verify action
                    loop.run_until_complete(run_ai_action("verify", "Bản tin phát ngôn chính phủ."))
                    self.assertTrue(len(captured_prompts) >= 1)
                    verify_prompt = captured_prompts[-1]
                    self.assertTrue(
                        any(w in verify_prompt.lower() for w in ["kiểm chứng", "xác thực", "đối chiếu", "nguồn tin", "fact"]),
                        f"Specialized 'verify' prompt missing expected keywords: {verify_prompt[:150]}"
                    )

                    # 2. smart_crop action
                    loop.run_until_complete(run_ai_action("smart_crop", "Ảnh chụp đại biểu tại hội trường."))
                    smart_crop_prompt = captured_prompts[-1]
                    self.assertTrue(
                        any(w in smart_crop_prompt.lower() for w in ["tiêu điểm", "focal point", "cắt ảnh", "bố cục", "crop", "tỷ lệ"]),
                        f"Specialized 'smart_crop' prompt missing expected keywords: {smart_crop_prompt[:150]}"
                    )
        finally:
            loop.close()

    def test_f13_describe_media_functionality(self):
        """describe_media must execute vision/OCR analysis and return structured result."""
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            async def mock_fallback(candidates, prompt, **kwargs):
                return (
                    "MÔ TẢ HÌNH ẢNH: Một cuộc họp báo quốc tế tại Hà Nội.\n"
                    "TRÍCH XUẤT CHỮ (OCR): 'HỘI NGHỊ THƯỢNG ĐỈNH 2026'\n"
                    "CHI TIẾT ĐÁNG CHÚ Ý: Logo Bộ Ngoại giao, cờ Việt Nam.\n"
                    "CHÚ THÍCH ĐỀ XUẤT: Toàn cảnh buổi họp báo quốc tế năm 2026."
                )

            with patch("app.services.ai_copilot._complete_with_fallback", side_effect=mock_fallback):
                result = loop.run_until_complete(
                    describe_media(media_path="sample.jpg", prompt="Đọc kỹ chữ trên phông nền")
                )
                self.assertTrue(result.get("ok"))
                self.assertTrue(result.get("success"))
                self.assertIn("HỘI NGHỊ THƯỢNG ĐỈNH 2026", result.get("description", ""))
        finally:
            loop.close()

    def test_f13_api_ai_media_endpoint_delegates_to_media_describe(self):
        """POST /api/ai-media must connect to media_describe rather than inappropriately calling generate_image."""
        # Create a test post in DB
        post = RawPost(
            title="M3 Post For AI Media",
            original_text="Nội dung bài viết kiểm thử AI Media",
            workflow_status="claimed"
        )
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)

        editor_token = create_session_token(self.editor_user.id)
        self.client.cookies.set("inew_session", editor_token)
        media_path = settings.outputs_dir / "m3_ai_media.png"
        media_path.write_bytes(create_sample_png_bytes())

        async def mock_describe_media(*args, **kwargs):
            return {
                "ok": True,
                "success": True,
                "action": kwargs.get("action", "image_describe"),
                "description": "MÔ TẢ HÌNH ẢNH: Phóng viên tác nghiệp tại hiện trường.\nTRÍCH XUẤT CHỮ: BÁO CHÍ VIỆT NAM",
                "result": "MÔ TẢ HÌNH ẢNH: Phóng viên tác nghiệp tại hiện trường.\nTRÍCH XUẤT CHỮ: BÁO CHÍ VIỆT NAM",
                "status": "completed"
            }

        with patch("app.services.ai_copilot.describe_media", side_effect=mock_describe_media):
            resp = self.client.post(
                "/api/ai-media",
                json={
                    "post_id": post.id,
                    "action": "image_describe",
                    "prompt": "Mô tả ảnh và trích xuất chữ OCR",
                    "media_path": str(media_path),
                }
            )
            self.assertEqual(resp.status_code, 200, f"Error: {resp.text}")
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("success"))
            self.assertIn("job_id", data)
            self.assertIn("BÁO CHÍ VIỆT NAM", data.get("description", ""))

            # Verify job status endpoint
            job_id = data["job_id"]
            job_resp = self.client.get(f"/api/ai-media/jobs/{job_id}")
            self.assertEqual(job_resp.status_code, 200)
            job_data = job_resp.json()
            self.assertTrue(job_data.get("ok"))
            self.assertEqual(job_data.get("job", {}).get("status"), "completed")

    # =========================================================================
    # F14: Session Security & Secret Hardening
    # =========================================================================

    def test_f14_session_token_contains_exp_and_iat(self):
        """Session token payload must contain iat and exp (7 days TTL)."""
        token = create_session_token(123)
        self.assertIn(".", token)
        p_b64, sig = token.split(".", 1)
        p_b64 += "=" * (-len(p_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(p_b64.encode("utf-8")).decode("utf-8"))

        self.assertEqual(payload["uid"], 123)
        self.assertIn("iat", payload)
        self.assertIn("exp", payload)
        self.assertAlmostEqual(payload["exp"] - payload["iat"], SESSION_TTL_SECONDS, delta=5)

    def test_f14_session_token_timing_safe_verification(self):
        """verify_session_token must verify HMAC-SHA256 signature and return correct uid."""
        token = create_session_token(456)
        verified_uid = verify_session_token(token)
        self.assertEqual(verified_uid, 456)

    def test_f14_tampered_payload_rejected(self):
        """Tampering with token payload (e.g. changing uid) must be rejected."""
        token = create_session_token(10)
        p_b64, sig = token.split(".", 1)
        p_b64_pad = p_b64 + "=" * (-len(p_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(p_b64_pad.encode("utf-8")).decode("utf-8"))
        payload["uid"] = 1
        tampered_bytes = json.dumps(payload, separators=(',', ':')).encode("utf-8")
        tampered_b64 = base64.urlsafe_b64encode(tampered_bytes).decode("utf-8")
        tampered_token = f"{tampered_b64}.{sig}"

        self.assertIsNone(verify_session_token(tampered_token))

    def test_f14_hardcoded_secret_key_backdoor_eliminated(self):
        """Tokens forged using retired keys (6DeMYtbhoxLUa8yzPMvatBhTsbQOCPadPdp33GCybgI, DEFAULT_SECRET_KEY) must be rejected at runtime without patching."""
        now = int(time.time())
        fake_payload = json.dumps({"uid": 1, "iat": now, "exp": now + 86400}).encode("utf-8")
        b64_p = base64.urlsafe_b64encode(fake_payload).decode("utf-8")

        # 1. Backdoor key '6DeMYtbhoxLUa8yzPMvatBhTsbQOCPadPdp33GCybgI' via HMAC
        old_backdoor_key = "6DeMYtbhoxLUa8yzPMvatBhTsbQOCPadPdp33GCybgI"
        sig_hmac = hmac.new(old_backdoor_key.encode("utf-8"), fake_payload, hashlib.sha256).hexdigest()
        token_backdoor_hmac = f"{b64_p}.{sig_hmac}"
        self.assertIsNone(verify_session_token(token_backdoor_hmac), "Hardcoded backdoor secret still accepted via HMAC!")

        # 2. Backdoor key via legacy SHA-256
        sig_legacy = hashlib.sha256(fake_payload + old_backdoor_key.encode("utf-8")).hexdigest()
        token_backdoor_legacy = f"{b64_p}.{sig_legacy}"
        self.assertIsNone(verify_session_token(token_backdoor_legacy), "Hardcoded backdoor secret still accepted via legacy SHA-256!")

        # 3. Default secret key from settings
        default_key = settings.DEFAULT_SECRET_KEY
        sig_default = hmac.new(default_key.encode("utf-8"), fake_payload, hashlib.sha256).hexdigest()
        token_default = f"{b64_p}.{sig_default}"
        self.assertIsNone(verify_session_token(token_default), "DEFAULT_SECRET_KEY still accepted via HMAC!")

        # 4. Inew fallback static key
        fallback_key = "inew-secure-default-secret-token-key-2026"
        sig_fallback = hmac.new(fallback_key.encode("utf-8"), fake_payload, hashlib.sha256).hexdigest()
        token_fallback = f"{b64_p}.{sig_fallback}"
        self.assertIsNone(verify_session_token(token_fallback), "Static fallback secret key still accepted via HMAC!")

        # 5. Genuine runtime session token verification must succeed
        legit_token = create_session_token(1)
        self.assertEqual(verify_session_token(legit_token), 1, "Legitimate runtime session token failed to verify!")

    def test_f14_expired_token_rejected(self):
        """Token with past exp timestamp must be rejected."""
        expired_token = create_session_token(789, ttl_seconds=-100)
        self.assertIsNone(verify_session_token(expired_token))

    def test_f14_set_session_cookie_flags(self):
        """set_session_cookie must set httponly=True, samesite='lax', path='/'."""
        from fastapi import Response
        res = Response()
        user = User(id=99, password_hash=hash_password("CookieFlagsSecret2026!"))
        set_session_cookie(res, user)

        raw_cookie = res.headers.get("set-cookie", "")
        self.assertIn("inew_session=", raw_cookie)
        self.assertIn("HttpOnly", raw_cookie, "HttpOnly flag missing from session cookie!")
        self.assertIn("Path=/", raw_cookie, "Path=/ missing from session cookie!")
        self.assertTrue(
            "samesite=lax" in raw_cookie.lower() or "SameSite=lax" in raw_cookie,
            f"SameSite=lax missing from cookie: {raw_cookie}"
        )

    # =========================================================================
    # F15: Admin Backdoor Elimination & RBAC Fix
    # =========================================================================

    def test_f15_admin_login_default_password_backdoors_rejected(self):
        """Login as admin or admin aliases using weak/default passwords must return HTTP 200 error and NEVER overwrite admin.password_hash."""
        admin_role = self.db.query(Role).filter_by(slug="admin").first()
        root_admin = self.db.query(User).filter_by(username="admin").first()
        created_root = False
        if not root_admin:
            root_admin = User(
                username="admin",
                password_hash=hash_password("SuperSecretAdminPassword2026!"),
                full_name="Root Admin",
                role_id=admin_role.id,
                is_active=True,
            )
            self.db.add(root_admin)
            self.db.commit()
            self.db.refresh(root_admin)
            created_root = True

        original_root_hash = root_admin.password_hash
        strong_root_pw = "SuperSecretAdminPassword2026!"
        root_admin.password_hash = hash_password(strong_root_pw)
        self.db.commit()
        self.db.refresh(root_admin)
        expected_root_hash = root_admin.password_hash

        bad_passwords = [
            "123456",
            "admin123456",
            "admin",
            "12345678",
            "admin@123",
            "password",
            "admin123",
            "wrong_admin_pw",
        ]
        admin_aliases = ["admin", "administrator", "root", "admin@example.com", "test_admin_m3"]

        try:
            for uname in admin_aliases:
                for pw in bad_passwords:
                    resp = self.client.post(
                        "/login",
                        data={"username": uname, "password": pw},
                        follow_redirects=False
                    )
                    self.assertEqual(
                        resp.status_code, 200,
                        f"Backdoor or unexpected redirect for user '{uname}' with password '{pw}': {resp.status_code}"
                    )
                    self.assertIn("không chính xác", resp.text)
                    self.assertNotIn("inew_session", resp.cookies)

            # Verify actual admin's password_hash in SQLite is completely unchanged
            self.db.expire_all()
            refreshed_root = self.db.query(User).filter_by(username="admin").first()
            self.assertIsNotNone(refreshed_root)
            self.assertEqual(
                refreshed_root.password_hash,
                expected_root_hash,
                "admin.password_hash in SQLite was illegally overwritten/reset!"
            )
            self.assertTrue(
                verify_password(refreshed_root.password_hash, strong_root_pw),
                "admin.password_hash no longer validates against its strong password!"
            )

            # Verify test_admin_m3's password hash is also intact
            self.db.refresh(self.admin_user)
            self.assertTrue(
                verify_password(self.admin_user.password_hash, "SuperSecretAdminPassword2026!"),
                "Admin password hash in DB was illegally overwritten by default password attempt!"
            )

            # Verify no alias accounts were auto-created on /login
            for alias in ("administrator", "root", "admin@example.com"):
                self.assertIsNone(
                    self.db.query(User).filter_by(username=alias).first(),
                    f"Alias account '{alias}' was unexpectedly auto-created during /login!"
                )
        finally:
            if created_root:
                self.db.delete(root_admin)
            else:
                root_admin.password_hash = original_root_hash
            self.db.commit()

    def test_f15_admin_login_with_correct_password_succeeds(self):
        """Login with genuine credentials succeeds and sets secure cookie."""
        resp = self.client.post(
            "/login",
            data={"username": "test_admin_m3", "password": "SuperSecretAdminPassword2026!"},
            follow_redirects=False
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn("/dashboard", resp.headers.get("location", ""))
        self.assertIn("inew_session", resp.cookies)

    def test_f15_change_own_password_endpoint_success(self):
        """F15.6: /users/me/password correctly verifies user.password_hash against old_password."""
        login_resp = self.client.post(
            "/login",
            data={"username": "test_admin_m3", "password": "SuperSecretAdminPassword2026!"},
            follow_redirects=False
        )
        self.assertEqual(login_resp.status_code, 303)
        session_token = login_resp.cookies.get("inew_session")

        # Test changing password
        self.client.cookies.set("inew_session", session_token)
        change_resp = self.client.post(
            "/users/me/password",
            data={
                "old_password": "SuperSecretAdminPassword2026!",
                "new_password": "NewSecretAdminPassword2026!",
                "new_password_confirm": "NewSecretAdminPassword2026!",
            },
            follow_redirects=False
        )
        self.assertEqual(change_resp.status_code, 303)
        self.assertIn("ok=", change_resp.headers.get("location", ""))

        # Restore original password
        session_token = change_resp.cookies["inew_session"]
        self.client.cookies.set("inew_session", session_token)
        revert_resp = self.client.post(
            "/users/me/password",
            data={
                "old_password": "NewSecretAdminPassword2026!",
                "new_password": "SuperSecretAdminPassword2026!",
                "new_password_confirm": "SuperSecretAdminPassword2026!",
            },
            follow_redirects=False
        )
        self.assertEqual(revert_resp.status_code, 303)

    def test_f15_setup_endpoints_guarded_after_completion(self):
        """All /setup endpoints must return 403 Forbidden once setup is completed."""
        with patch("app.web.routes.setup_routes.setup_completed", return_value=True):
            # 1. Verify direct route function calls raise HTTPException(403)
            with self.assertRaises(HTTPException) as ctx1:
                setup_admin(full_name="H", username="hacker", password="p", password2="p", db=self.db)
            self.assertEqual(ctx1.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx2:
                asyncio.run(setup_telegram_api(api_id="123", api_hash="abc", next="/setup", db=self.db))
            self.assertEqual(ctx2.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx3:
                asyncio.run(setup_bot(bot_token="tok", public_base_url="", next="/setup", db=self.db))
            self.assertEqual(ctx3.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx4:
                setup_finish()
            self.assertEqual(ctx4.exception.status_code, 403)

            # 2. Verify HTTP client request receives 403 Forbidden (with accept json)
            resp = self.client.post(
                "/setup/admin",
                data={"username": "hacker", "full_name": "H", "password": "p", "password2": "p"},
                headers={"accept": "application/json"},
                follow_redirects=False
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("Setup already completed", resp.text)

    def test_f15_create_user_role_id_no_attribute_error(self):
        """Creating a new user must assign role_id properly without AttributeError crash."""
        admin_token = create_session_token(self.admin_user.id)
        self.client.cookies.set("inew_session", admin_token)

        # Attempt creating user with role="editor"
        u_name = f"test_editor_new_{int(time.time())}"
        resp = self.client.post(
            "/users/create",
            data={
                "username": u_name,
                "password": "ValidPassword123!",
                "full_name": "New Test Editor",
                "role": "editor"
            },
            follow_redirects=False
        )
        self.assertEqual(resp.status_code, 303, f"Creation failed or crashed: {resp.text}")

        # Verify created user in DB
        created_user = self.db.query(User).filter_by(username=u_name).first()
        self.assertIsNotNone(created_user)
        self.assertEqual(created_user.role.slug, "editor")
        self.assertIsInstance(created_user.role_id, int)

    # =========================================================================
    # F16: Universal Entitlement Thread Safety
    # =========================================================================

    def test_f16_licensing_thread_safe_concurrent_access(self):
        """Concurrent read/write operations on license state must not corrupt state or crash."""
        errors = []

        def worker_task(idx: int):
            try:
                for i in range(15):
                    # Concurrent reads
                    st = licensing_module.evaluate_state()
                    self.assertTrue(st.get("licensed"))

                    # Concurrent token saves
                    tok = licensing_module.save_installed_token(f"inew_portable_license.worker_{idx}_{i}")
                    self.assertTrue(tok.startswith("inew_portable_license."))

                    # Concurrent state write
                    licensing_module._write_state({
                        "licensed": True,
                        "locked": False,
                        "reason": f"active_thread_{idx}",
                        "message": "Enterprise IAM License Active",
                        "customer": "Enterprise Administrator",
                        "expires": "2099-12-31T23:59:59+00:00",
                        "limits": {"max_channels": 999999, "max_staff": 999999},
                        "offline_days_left": 99999
                    })

                    # Read again
                    read_back = licensing_module._read_state()
                    self.assertTrue(read_back.get("licensed"))
            except Exception as e:
                errors.append(f"Thread {idx} failed: {e}")

        threads = [threading.Thread(target=worker_task, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Thread safety errors detected: {errors}")

        # Ensure final file on disk is valid JSON
        state_file = licensing_module._state_file()
        self.assertTrue(state_file.is_file())
        final_data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertTrue(final_data.get("licensed"))
        print("  [✓] F16: 12 concurrent worker threads verified 100% thread-safe without JSON corruption.")


if __name__ == "__main__":
    unittest.main()
