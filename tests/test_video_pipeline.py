#!/usr/bin/env python3
# tests/test_video_pipeline.py
import sys
sys.dont_write_bytecode = True
import os
import json
import inspect
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch, AsyncMock
from starlette.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import joinedload

ROOT_DIR = Path(r"d:\iNew")
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.main import app
from app.services.video_producer import assemble_flow_video
from app.services.proc import FFPROBE_BIN
from app.database import SessionLocal
from app.models import User
from app.web.auth import get_current_user, require_editor, require_admin

class TestVideoPipeline(unittest.TestCase):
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

    def test_assemble_flow_video_contract(self):
        """Xác minh hợp đồng tham số của assemble_flow_video có engine, model, prompts"""
        sig = inspect.signature(assemble_flow_video)
        params = sig.parameters
        self.assertIn("engine", params, "assemble_flow_video thiếu tham số 'engine'!")
        self.assertIn("model", params, "assemble_flow_video thiếu tham số 'model'!")
        self.assertIn("prompts", params, "assemble_flow_video thiếu tham số 'prompts'!")
        print("  [✓] assemble_flow_video: Hợp đồng tham số (engine, model, prompts) chuẩn xác.")

    def test_create_video_endpoint_receives_engine_and_model(self):
        """Kiểm tra POST /api/image-studio/create-video tiếp nhận engine và model và chuyển tiếp sang assemble_flow_video"""
        with patch("app.web.routes.image_studio.assemble_flow_video", new_callable=AsyncMock) as mock_assemble:
            mock_assemble.return_value = {
                "ok": True,
                "success": True,
                "video_id": "vid_test_123",
                "file_path": "data/videos/test.mp4",
                "video_url": "/media/download?path=test.mp4",
                "duration": 5.0,
                "scenes_count": 1
            }

            resp = self.client.post("/api/image-studio/create-video", json={
                "images": ["test_sample.png"],
                "title": "Bản tin thử nghiệm đa nguồn",
                "script_text": "Thử nghiệm chuyển tiếp engine và model cho video pipeline.",
                "voice": "edge:vi-VN-HoaiMyNeural",
                "aspect_ratio": "9:16",
                "post_id": 5646,
                "engine": "xkiro",
                "model": "sensenova/sensenova-u1.5-lite",
                "prompts": ["Toàn cảnh radar không lưu"]
            })
            self.assertEqual(resp.status_code, 200, f"create-video thất bại: {resp.text}")
            data = resp.json()
            self.assertTrue(data.get("ok"), f"create-video không trả về ok: {data}")
            
            call_kwargs = mock_assemble.call_args[1]
            self.assertEqual(call_kwargs.get("engine"), "xkiro")
            self.assertEqual(call_kwargs.get("model"), "sensenova/sensenova-u1.5-lite")
            self.assertEqual(call_kwargs.get("prompts"), ["Toàn cảnh radar không lưu"])
            print("  [✓] Endpoint POST /api/image-studio/create-video tiếp nhận và chuyển tiếp engine/model/prompts chuẩn xác.")

    def test_e2e_video_assembly_with_real_ffmpeg(self):
        """Thử nghiệm thực tế dựng video hoàn chỉnh qua FFmpeg và kiểm định streams qua FFPROBE"""
        # 1. Chuẩn bị ảnh mẫu 1080x1920 hợp lệ
        sample_dir = ROOT_DIR / "data" / "outputs" / "image_studio"
        sample_dir.mkdir(parents=True, exist_ok=True)
        sample_img_path = sample_dir / "test_pipeline_e2e.png"

        img = Image.new("RGB", (1080, 1920), color=(15, 23, 42))
        img.save(sample_img_path)

        # 2. Gọi endpoint create-video với ảnh thật và post mẫu 5646
        resp = self.client.post("/api/image-studio/create-video", json={
            "images": [str(sample_img_path)],
            "title": "Kiểm Tra Pipeline Dựng Video Đa Nguồn",
            "script_text": "Hệ thống iNew tự động dựng video từ ảnh minh họa phối hợp cùng audio giọng đọc và tít tiêu đề chuẩn mực.",
            "voice": "edge:vi-VN-HoaiMyNeural",
            "aspect_ratio": "9:16",
            "post_id": 5646,
            "engine": "flow",
            "model": "GEM_PIX_2"
        })
        self.assertEqual(resp.status_code, 200, f"Dựng video thất bại: {resp.text}")
        data = resp.json()
        self.assertTrue(data.get("ok") and data.get("success"), f"Video pipeline failed: {data}")

        video_file = Path(data["file_path"])
        self.assertTrue(video_file.is_file(), f"Tệp video {video_file} không tồn tại trên đĩa!")
        self.assertTrue(video_file.stat().st_size > 10000, f"Tệp video quá nhỏ ({video_file.stat().st_size} bytes)!")

        # 3. Thẩm định qua ffprobe
        probe_cmd = [
            str(FFPROBE_BIN), "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
            "-of", "json", str(video_file)
        ]
        res = subprocess.run(probe_cmd, capture_output=True, text=True, check=True)
        probe_info = json.loads(res.stdout)

        v_stream = next((s for s in probe_info.get("streams", []) if s.get("codec_type") == "video"), None)
        a_stream = next((s for s in probe_info.get("streams", []) if s.get("codec_type") == "audio"), None)

        self.assertIsNotNone(v_stream, "Tệp xuất không chứa video stream!")
        self.assertIsNotNone(a_stream, "Tệp xuất không chứa audio stream!")
        self.assertEqual(v_stream.get("codec_name"), "h264", f"Video codec không phải h264: {v_stream.get('codec_name')}")
        self.assertEqual(a_stream.get("codec_name"), "aac", f"Audio codec không phải aac: {a_stream.get('codec_name')}")
        self.assertEqual(v_stream.get("width"), 1080)
        self.assertEqual(v_stream.get("height"), 1920)

        duration = float(probe_info.get("format", {}).get("duration", 0))
        self.assertTrue(duration > 3.0, f"Thời lượng video quá ngắn: {duration}s")
        print(f"  [✓] FFmpeg Live Assembly: Video MP4 {v_stream.get('width')}x{v_stream.get('height')}, {duration:.1f}s, Codec H.264/AAC xuất xắc!")

if __name__ == "__main__":
    unittest.main()
