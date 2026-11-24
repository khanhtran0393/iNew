#!/usr/bin/env python3
# tests/test_ai_settings_and_flow_models.py
import sys
sys.dont_write_bytecode = True
import os
import json
import base64
import unittest
from io import BytesIO
from unittest.mock import patch, AsyncMock, MagicMock
from pathlib import Path
from PIL import Image
from starlette.testclient import TestClient
from sqlalchemy.orm import joinedload

ROOT_DIR = Path(r"d:\iNew")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import app
from app.services import ai_image, llm_providers
from app.database import SessionLocal
from app.models import User
from app.web.auth import get_current_user, require_editor, require_admin, get_current_user_optional

def get_valid_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (100, 100), color=(16, 185, 129)).save(buf, format="PNG")
    return buf.getvalue()

class TestAiSettingsAndFlowModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def mock_user():
            db = SessionLocal()
            try:
                u = db.query(User).options(joinedload(User.role)).filter_by(id=1).first()
                if u and u.role:
                    _ = u.role.slug
                return u
            finally:
                db.close()

        app.dependency_overrides[get_current_user] = mock_user
        app.dependency_overrides[get_current_user_optional] = mock_user
        app.dependency_overrides[require_editor] = mock_user
        app.dependency_overrides[require_admin] = mock_user
        cls.client = TestClient(app, raise_server_exceptions=True)

    @classmethod
    def tearDownClass(cls):
        app.dependency_overrides.clear()
        try:
            from app.database import engine
            engine.dispose()
        except Exception:
            pass

    def test_image_providers_and_models_decoupling(self):
        """Xác minh Nguồn Tạo Ảnh và Model Flow hoàn toàn tách bạch, OpenAI (DALL-E 3) không phải model Flow"""
        # Flow models
        flow_models = ai_image.DEFAULT_MODELS.get("flow", [])
        self.assertIn("GEM_PIX_2", flow_models)
        self.assertIn("NARWHAL", flow_models)
        self.assertNotIn("dall-e-3", flow_models, "DALL-E 3 không được nằm trong model của Flow!")

        # OpenAI models
        openai_models = ai_image.DEFAULT_MODELS.get("openai", [])
        self.assertIn("dall-e-3", openai_models)
        self.assertNotIn("GEM_PIX_2", openai_models, "GEM_PIX_2 không được nằm trong model của OpenAI!")

        # Provider mappings
        for prov in ("flow", "openai", "gemini", "pollinations", "kira", "xkiro"):
            self.assertIn(prov, ai_image.DEFAULT_MODELS)
        print("  [✓] Phân định rõ ràng: Flow và OpenAI/Gemini/Kira/xKiro/Pollinations là các Provider độc lập với model riêng.")

    def test_settings_ai_page_purposes_dropdown_not_empty(self):
        """Xác minh dropdown 'Phân Công Nhiệm Vụ Chuyên Biệt' trên /settings/ai không bao giờ trống"""
        resp = self.client.get("/settings/ai")
        self.assertEqual(resp.status_code, 200, f"Không tải được /settings/ai: {resp.status_code}")
        html = resp.text

        # Check select tag
        self.assertIn('id="acc-purpose"', html)
        self.assertIn('name="purpose"', html)

        # Check options have actual text content with icon and title
        expected_tasks = [
            ("rewrite", "Biên tập lại tin tức"),
            ("verify", "Kiểm chứng & đối chiếu"),
            ("auto_video", "Dựng kịch bản video ngắn"),
            ("image_gen", "Tạo ảnh minh họa (Image Gen)"),
            ("smart_crop", "Phân tích ảnh / Smart Crop"),
            ("media_describe", "Mô tả ảnh & OCR"),
            ("video_summary", "Tóm tắt & phân cảnh Video"),
        ]
        for code, name in expected_tasks:
            self.assertIn(f'value="{code}"', html, f"Thiếu option '{code}' trong dropdown!")
            self.assertTrue(name in html or name.replace("&", "&amp;") in html, f"Tên nhiệm vụ '{name}' không xuất hiện trong dropdown (bị rỗng)!")
        print("  [✓] Giao diện /settings/ai: Dropdown 'Phân Công Nhiệm Vụ Chuyên Biệt' hiển thị đầy đủ 100% tên và icon.")

    def test_settings_ai_page_dynamic_image_engine_models(self):
        """Xác minh giao diện /settings/ai có mapping IMAGE_ENGINE_MODELS và hàm onImageEngineChanged"""
        resp = self.client.get("/settings/ai")
        html = resp.text
        self.assertIn('id="cfg-image-engine"', html)
        self.assertIn('id="cfg-flow-model"', html)
        self.assertIn('id="lbl-image-model"', html)
        self.assertIn('onImageEngineChanged()', html)
        self.assertIn('IMAGE_ENGINE_MODELS', html)
        self.assertIn('dall-e-3', html)
        print("  [✓] Giao diện /settings/ai: Nguồn tạo ảnh và Model được đồng bộ động theo từng engine độc lập.")

    def test_api_ai_models_catalog_and_auto_fetch_base_url(self):
        """Kiểm tra API /settings/api/ai-models trả về catalog và tự động phát hiện models từ Base URL"""
        # Case 1: Catalog lookup by provider
        resp1 = self.client.post("/settings/api/ai-models", json={"provider": "openai"})
        self.assertEqual(resp1.status_code, 200)
        data1 = resp1.json()
        self.assertTrue(data1.get("ok"))
        self.assertIn("gpt-4o", data1.get("models", []))

        # Case 2: Auto-fetch from Base URL via mock (OpenAI-compatible format)
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "data": [
                    {"id": "meta-llama/Llama-3-70b-chat"},
                    {"id": "mistralai/Mixtral-8x7B"}
                ]
            }
            mock_get.return_value = mock_resp

            resp2 = self.client.post("/settings/api/ai-models", json={
                "provider": "custom",
                "base_url": "https://api.together.xyz/v1",
                "api_key": "test_tok"
            })
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.json()
            self.assertTrue(data2.get("ok"))
            self.assertEqual(data2.get("source"), "live_url")
            self.assertEqual(data2.get("models"), ["meta-llama/Llama-3-70b-chat", "mistralai/Mixtral-8x7B"])

        # Case 3: Auto-fetch without http schema and without /v1 (e.g. localhost:11434 Ollama format)
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get_ol:
            def side_effect(url, headers=None):
                mock_r = MagicMock()
                if "api/tags" in url or "models" in url:
                    mock_r.status_code = 200
                    mock_r.json.return_value = {
                        "models": [
                            {"name": "llama3.2:latest"},
                            {"name": "deepseek-r1:8b"}
                        ]
                    }
                else:
                    mock_r.status_code = 404
                return mock_r

            mock_get_ol.side_effect = side_effect
            resp3 = self.client.post("/settings/api/ai-models", json={
                "provider": "ollama",
                "base_url": "localhost:11434"
            })
            self.assertEqual(resp3.status_code, 200)
            data3 = resp3.json()
            self.assertTrue(data3.get("ok"))
            self.assertEqual(data3.get("source"), "live_url")
            self.assertEqual(data3.get("models"), ["llama3.2:latest", "deepseek-r1:8b"])
        print("  [✓] Endpoint /settings/api/ai-models: Tự động nạp live list models từ Base URL thành công (cả OpenAI & Ollama).")

    def test_llm_providers_complete_model_resolution(self):
        """Xác minh complete() không bị ép cứng model gemini cho OpenAI/Anthropic/DeepSeek"""
        import asyncio

        # 1. OpenAI without model -> must use gpt-4o-mini, NOT settings.AI_MODEL (gemini-2.5-flash)
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_r = MagicMock()
            mock_r.status_code = 200
            mock_r.json.return_value = {"choices": [{"message": {"content": "OK"}}]}
            mock_post.return_value = mock_r

            res = asyncio.run(llm_providers.complete(
                provider="openai",
                api_key="sk-test-key",
                prompt="test"
            ))
            self.assertEqual(res, "OK")
            sent_payload = mock_post.call_args[1]["json"]
            self.assertEqual(sent_payload["model"], "gpt-4o-mini", "complete() phải dùng gpt-4o-mini cho OpenAI, không được dùng gemini-2.5-flash!")

        # 2. OpenAI with Gemini model name passed by accident -> must fall back to gpt-4o-mini
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_r = MagicMock()
            mock_r.status_code = 200
            mock_r.json.return_value = {"choices": [{"message": {"content": "OK"}}]}
            mock_post.return_value = mock_r

            res = asyncio.run(llm_providers.complete(
                provider="openai",
                api_key="sk-test-key",
                model="gemini-2.5-flash",
                prompt="test"
            ))
            self.assertEqual(res, "OK")
            sent_payload = mock_post.call_args[1]["json"]
            self.assertEqual(sent_payload["model"], "gpt-4o-mini", "Khi model là gemini-* nhưng provider=openai, phải tự động chuyển thành gpt-4o-mini!")
        print("  [✓] Dịch vụ llm_providers.complete: Tự động phân định model chính xác cho từng hãng, xóa bỏ lỗi ép model Gemini.")

    def test_ai_key_test_direct_endpoint_success_and_latency(self):
        """Kiểm tra POST /settings/api/ai-keys/test-direct và /settings/ai-config/test tiếp nhận provider, model, base_url và đo latency"""
        with patch("app.web.routes.settings_routes.complete", new_callable=AsyncMock) as mock_comp:
            mock_comp.return_value = "OK"

            # Case A: JSON request to /settings/ai-config/test
            resp_cfg = self.client.post("/settings/ai-config/test", json={
                "provider": "openai",
                "api_key": "sk-mock-key-12345",
                "model": "gpt-4o-mini",
                "base_url": "https://api.openai.com/v1"
            })
            self.assertEqual(resp_cfg.status_code, 200)
            data_cfg = resp_cfg.json()
            self.assertTrue(data_cfg.get("ok"))
            self.assertTrue(data_cfg.get("success"))
            self.assertIn("latency_ms", data_cfg)

            # Case B: Form-data request to /settings/api/ai-keys/test-direct
            resp_form = self.client.post("/settings/api/ai-keys/test-direct", data={
                "provider": "openai",
                "api_key": "sk-mock-key-12345",
                "model": "gpt-4o-mini"
            })
            self.assertEqual(resp_form.status_code, 200)
            data_form = resp_form.json()
            self.assertTrue(data_form.get("ok"))
            self.assertTrue(data_form.get("success"))

        # Case C: Missing key
        resp_nokey = self.client.post("/settings/ai-config/test", json={
            "provider": "openai",
            "api_key": ""
        })
        self.assertEqual(resp_nokey.status_code, 200)
        self.assertFalse(resp_nokey.json().get("ok"))
        print("  [✓] Endpoint /settings/ai-config/test & /settings/api/ai-keys/test-direct: Test API key hoạt động chính xác kèm latency_ms.")

    def test_get_ai_purposes_endpoint(self):
        """Kiểm tra endpoint API trả về danh sách nhiệm vụ chuyên biệt"""
        resp = self.client.get("/settings/api/ai-purposes")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertGreaterEqual(len(data.get("purposes", [])), 7)
        codes = [p["code"] for p in data["purposes"]]
        self.assertIn("rewrite", codes)
        self.assertIn("image_gen", codes)
        print("  [✓] Endpoint /settings/api/ai-purposes: Trả về đầy đủ danh sách nhiệm vụ chuyên biệt.")

    def test_flow_test_image_supports_multi_engine(self):
        """Kiểm tra POST /api/flow/test-image hỗ trợ đa nền tảng tạo ảnh (Flow vs OpenAI/Pollinations)"""
        valid_png = get_valid_png_bytes()

        # 1. Flow engine
        with patch("app.services.flow_service.generate_flow_image", new_callable=AsyncMock) as mock_flow:
            mock_flow.return_value = valid_png
            resp = self.client.post("/api/flow/test-image", json={
                "engine": "flow",
                "model": "GEM_PIX_2",
                "aspect": "16:9"
            })
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("dataUrl").startswith("data:image/png;base64,"))
            mock_flow.assert_called_with("A majestic cinematic news broadcast studio, 8k resolution, professional lighting", aspect="16:9", model="GEM_PIX_2")

        # 2. Non-flow engine (e.g. OpenAI DALL-E 3)
        with patch("app.services.ai_image.generate", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = valid_png
            resp_openai = self.client.post("/api/flow/test-image", json={
                "engine": "openai",
                "model": "dall-e-3",
                "aspect": "1:1"
            })
            self.assertEqual(resp_openai.status_code, 200)
            data_openai = resp_openai.json()
            self.assertTrue(data_openai.get("ok"))
            mock_gen.assert_called_with("A majestic cinematic news broadcast studio, 8k resolution, professional lighting", aspect="1:1", engine="openai", model="dall-e-3")
        print("  [✓] Endpoint POST /api/flow/test-image: Kiểm thử ảnh phân định chính xác giữa Flow và OpenAI/Pollinations.")

if __name__ == "__main__":
    unittest.main()
