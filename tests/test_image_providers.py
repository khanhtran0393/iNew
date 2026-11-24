#!/usr/bin/env python3
# tests/test_image_providers.py
import sys
sys.dont_write_bytecode = True
import os
import json
import base64
import unittest
from io import BytesIO
from unittest.mock import patch, AsyncMock
from pathlib import Path
from PIL import Image
from starlette.testclient import TestClient
from sqlalchemy.orm import joinedload

ROOT_DIR = Path(r"d:\iNew")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import app
from app.services import ai_image
from app.database import SessionLocal
from app.models import User
from app.web.auth import get_current_user, require_editor, require_admin

def get_valid_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (100, 100), color=(59, 130, 246)).save(buf, format="PNG")
    return buf.getvalue()

class TestImageProviders(unittest.TestCase):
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

    def test_image_providers_and_default_models(self):
        """Xác minh các provider flow, kira, xkiro đã được đăng ký trong IMAGE_PROVIDERS và DEFAULT_MODELS"""
        for prov in ("flow", "kira", "xkiro", "gemini", "openai", "pollinations"):
            self.assertIn(prov, ai_image.IMAGE_PROVIDERS, f"Provider '{prov}' thiếu trong IMAGE_PROVIDERS!")
            self.assertIn(prov, ai_image.DEFAULT_MODELS, f"Provider '{prov}' thiếu trong DEFAULT_MODELS!")
            self.assertTrue(len(ai_image.DEFAULT_MODELS[prov]) > 0, f"DEFAULT_MODELS cho '{prov}' không có model nào!")

        self.assertIn("hy-image-v3.5-free", ai_image.DEFAULT_MODELS["kira"])
        self.assertIn("sensenova/sensenova-u1.5-lite", ai_image.DEFAULT_MODELS["xkiro"])
        self.assertIn("GEM_PIX_2", ai_image.DEFAULT_MODELS["flow"])
        print("  [✓] Cấu hình AI Image: 100% providers và models (flow, kira, xkiro, ...) đã đăng ký chuẩn.")

    def test_video_editor_template_contains_all_providers(self):
        """Xác minh giao diện /editor/video chứa đầy đủ các nguồn tạo ảnh"""
        resp = self.client.get("/editor/video")
        self.assertEqual(resp.status_code, 200, f"Không thể tải /editor/video: {resp.status_code}")
        html = resp.text
        for p in ("flow", "xkiro", "kira", "pollinations", "gemini", "openai"):
            self.assertIn(f'value="{p}"', html, f"Thiếu option '{p}' trong select ai-engine của video_editor.html!")
        print("  [✓] Giao diện Video Studio: Đã bổ sung đầy đủ các tùy chọn engine tạo ảnh.")

    def test_image_studio_template_contains_all_providers(self):
        """Xác minh giao diện /image-studio chứa đầy đủ các nguồn tạo ảnh"""
        resp = self.client.get("/image-studio")
        self.assertEqual(resp.status_code, 200, f"Không thể tải /image-studio: {resp.status_code}")
        html = resp.text
        for p in ("flow", "xkiro", "kira", "pollinations", "gemini", "openai"):
            self.assertIn(f'value="{p}"', html, f"Thiếu option '{p}' trong select sel-engine của image_studio.html!")
        print("  [✓] Giao diện Image Studio: Đã có đầy đủ các tùy chọn engine tạo ảnh.")

    def test_image_studio_generate_endpoint_routing(self):
        """Kiểm tra POST /api/image-studio/generate định tuyến thành công cho tất cả providers"""
        valid_png = get_valid_png_bytes()

        with patch("app.services.ai_image.generate", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = valid_png

            providers = ["flow", "kira", "xkiro", "pollinations", "gemini", "openai"]
            for prov in providers:
                resp = self.client.post("/api/image-studio/generate", json={
                    "prompt": f"Ảnh minh họa kiểm thử cho provider {prov}",
                    "aspect_ratio": "16:9",
                    "engine": prov,
                    "model": "test-model-1"
                })
                self.assertEqual(resp.status_code, 200, f"Engine {prov} trả về status {resp.status_code}: {resp.text}")
                data = resp.json()
                self.assertTrue(data.get("ok"), f"Engine {prov} không trả về ok=True: {data}")
                self.assertTrue(data.get("filename"), f"Engine {prov} không có filename")
                print(f"  [✓] Endpoint /api/image-studio/generate định tuyến thành công cho '{prov}'.")

    def test_studio_ai_image_endpoint_routing(self):
        """Kiểm tra POST /api/studio/ai-image chuyển tiếp engine và model"""
        valid_png = get_valid_png_bytes()

        with patch("app.services.ai_image.generate", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = valid_png

            resp = self.client.post("/api/studio/ai-image", json={
                "post_id": 5646,
                "prompt": "Radar không lưu ban đêm",
                "aspect": "9:16",
                "engine": "kira",
                "model": "hy-image-v3.5-free"
            })
            self.assertEqual(resp.status_code, 200, f"Lỗi gọi /api/studio/ai-image: {resp.text}")
            data = resp.json()
            self.assertTrue(data.get("success"), f"Không thành công: {data}")
            mock_gen.assert_called_with("Radar không lưu ban đêm", "9:16", topic_id=mock_gen.call_args[1].get("topic_id"), engine="kira", model="hy-image-v3.5-free")
            print("  [✓] Endpoint /api/studio/ai-image chuyển tiếp đúng engine='kira' và model.")

    def test_openai_helper_supports_b64_and_url(self):
        """Xác minh hàm _openai hỗ trợ cả phản hồi b64_json và URL ảnh"""
        import asyncio
        from unittest.mock import MagicMock

        fake_bytes = b"IMAGE_DATA_12345"

        # Case 1: b64_json response
        mock_client = AsyncMock()
        mock_resp1 = MagicMock()
        mock_resp1.status_code = 200
        mock_resp1.json.return_value = {
            "data": [{"b64_json": base64.b64encode(fake_bytes).decode()}]
        }
        mock_client.post.return_value = mock_resp1

        res1 = asyncio.run(ai_image._openai(mock_client, "fake_key", "model_x", "prompt", "16:9"))
        self.assertEqual(res1, fake_bytes, "Không giải mã được ảnh từ b64_json!")

        # Case 2: URL response
        mock_resp2 = MagicMock()
        mock_resp2.status_code = 200
        mock_resp2.json.return_value = {
            "data": [{"url": "https://img.example.com/generated.png"}]
        }
        mock_img_resp = MagicMock()
        mock_img_resp.status_code = 200
        mock_img_resp.content = fake_bytes

        mock_client.post.return_value = mock_resp2
        mock_client.get.return_value = mock_img_resp

        res2 = asyncio.run(ai_image._openai(mock_client, "fake_key", "model_x", "prompt", "16:9"))
        self.assertEqual(res2, fake_bytes, "Không tải được ảnh từ url response!")
        print("  [✓] ai_image._openai: Xử lý hoàn hảo cả b64_json và url phản hồi ảnh.")

if __name__ == "__main__":
    unittest.main()
