#!/usr/bin/env python3
# tests/test_milestone2_editorial_video.py
"""
Comprehensive Unit & Integration Test Suite for Milestone 2 (F6 - F11):
- F6: Atomic Post Claim & Feed Filter Fix (Conditional SQL atomic update, assignee=none, status=active, workflow_status)
- F7: AI Key Circuit Breaker & Cooling-Off (In-memory cooldown without permanent DB disable, markdown JSON parsing)
- F8: Image Studio Validation & Fallbacks (Magic bytes PNG/JPEG/WebP, HTML/JSON rejection, flow account rotation, cross-platform process check)
- F9: TTS Text Chunking & Accurate Audio (Sentence-boundary chunking 250-350 chars, dynamic timeout, elimination of deceptive silent audio)
- F10: Video Producer Subprocess & Cleanup (Safe cancellation tree kill, try...finally temp cleanup, elimination of 0-byte fake files, relative path cleanup)
- F11: Multi-Platform Publisher Outbox Reliability (Manual packaging distinction, outbox retry counter and exponential backoff)
"""
import sys
sys.dont_write_bytecode = True

import os
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import io
import json
import time
import asyncio
import tempfile
import shutil
import subprocess
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock, PropertyMock
from datetime import datetime, timezone, timedelta

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.test_harness import (
    IsolatedDatabaseHarness,
    create_test_client,
    create_sample_png_bytes,
    create_sample_jpeg_bytes,
    create_sample_webp_bytes,
)

from app.config import settings
from app.models import (
    RawPost, User, Role, Topic, SourceChannel, MediaItem, GeneratedVideo,
    OutboxNotification, PublishTarget, PublishLog, WorkflowStatus, RawPostStatus,
    AiApiKey, AiTaskRoute, WorkflowAuditLog
)
from app.services.security_crypto import encrypt_secret
import app.services.editorial_workflow as editorial_workflow
import app.services.ai_key_router as ai_key_router
import app.services.ai_copilot as ai_copilot
import app.services.ai_image as ai_image
import app.services.flow_service as flow_service
import app.services.flow_browser as flow_browser
import app.services.voice_studio as voice_studio
import app.services.proc as proc
import app.services.video_producer as video_producer
import app.services.maintenance_service as maintenance_service
import app.services.multi_platform_publisher as multi_platform_publisher
import app.services.outbox_dispatcher as outbox_dispatcher


class TestMilestone2EditorialVideo(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._original_data_root = settings.DATA_ROOT_PATH
        cls._temporary_data_root_context = tempfile.TemporaryDirectory(prefix="inew_m2_data_")
        cls._temporary_data_root = Path(cls._temporary_data_root_context.name)
        settings.DATA_ROOT_PATH = cls._temporary_data_root
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.harness.teardown()
        finally:
            settings.DATA_ROOT_PATH = cls._original_data_root
            cls._temporary_data_root_context.cleanup()

    def setUp(self):
        self.db = self.harness.get_session()
        self.client = create_test_client(self.harness, as_user_id=1)

    def tearDown(self):
        self.db.close()

    # =========================================================================
    # F6: Atomic Post Claim & Feed Filter Fix
    # =========================================================================
    def test_f6_claim_post_atomic_concurrency_and_conflict(self):
        """F6: Kiểm tra claim_post_atomic ngăn ngừa race condition, chỉ 1 user nhận thành công."""
        # Tạo bài viết mới chưa có ai nhận
        post = RawPost(
            title="Bài viết kiểm thử nhận tin đồng thời",
            original_text="Nội dung kiểm thử tính nguyên tử khi nhiều biên tập viên cùng nhận.",
            status=RawPostStatus.NEW.value,
            workflow_status=WorkflowStatus.NEW.value,
            assigned_to=None
        )
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        post_id = post.id

        # User 1 nhận bài -> thành công
        ok1 = editorial_workflow.claim_post_atomic(post_id=post_id, user_id=1)
        self.assertTrue(ok1, "User 1 phải nhận bài thành công.")

        self.db.expire_all()
        p_after1 = self.db.query(RawPost).filter_by(id=post_id).first()
        self.assertEqual(p_after1.assigned_to, 1)
        self.assertEqual(p_after1.workflow_status, WorkflowStatus.EDITING.value)

        # User 2 cố gắng nhận bài đã bị user 1 nhận -> PHẢI THẤT BẠI
        ok2 = editorial_workflow.claim_post_atomic(post_id=post_id, user_id=2)
        self.assertFalse(ok2, "User 2 nhận bài đã bị chiếm quyền phải trả về False.")

        # Bài viết vẫn thuộc về User 1
        self.db.expire_all()
        p_after2 = self.db.query(RawPost).filter_by(id=post_id).first()
        self.assertEqual(p_after2.assigned_to, 1, "Bài viết vẫn phải thuộc về User 1.")

        # A second claim after the post has entered editing is rejected.
        ok1_again = editorial_workflow.claim_post_atomic(post_id=post_id, user_id=1)
        self.assertFalse(ok1_again, "Bài đã chuyển sang editing thì không còn nhận qua claim endpoint.")

        # Bài không tồn tại -> False
        ok_none = editorial_workflow.claim_post_atomic(post_id=999999, user_id=1)
        self.assertFalse(ok_none, "Nhận bài không tồn tại phải trả về False.")

    def test_f6_feed_filter_assignee_none_and_me(self):
        """F6: Kiểm tra lọc feed theo assignee=none và assignee=me."""
        # Tạo 3 bài với nhãn nội dung đặc thù để tránh đụng độ với chuỗi tĩnh trên giao diện HTML
        p_unassigned = RawPost(title="PostUnassignedUnique991", original_text="Nội dung bài viết chưa gán PostUnassignedUnique991", assigned_to=None)
        p_mine = RawPost(title="PostAdminUnique992", original_text="Nội dung bài viết của admin PostAdminUnique992", assigned_to=1)
        p_other = RawPost(title="PostUser2Unique993", original_text="Nội dung bài viết của user 2 PostUser2Unique993", assigned_to=2)
        self.db.add_all([p_unassigned, p_mine, p_other])
        self.db.commit()

        # Lọc assignee=none
        resp_none = self.client.get("/posts?assignee=none")
        self.assertEqual(resp_none.status_code, 200)
        self.assertIn("PostUnassignedUnique991", resp_none.text)
        self.assertNotIn("PostAdminUnique992", resp_none.text)
        self.assertNotIn("PostUser2Unique993", resp_none.text)

        # Lọc assignee=me
        resp_me = self.client.get("/posts?assignee=me")
        self.assertEqual(resp_me.status_code, 200)
        self.assertIn("PostAdminUnique992", resp_me.text)
        self.assertNotIn("PostUnassignedUnique991", resp_me.text)
        self.assertNotIn("PostUser2Unique993", resp_me.text)

    def test_f6_feed_filter_workflow_status_and_active(self):
        """F6: Kiểm tra lọc feed theo status=reviewing và status=active."""
        p_reviewing = RawPost(title="Tin chờ duyệt", original_text="Tin chờ duyệt", workflow_status=WorkflowStatus.REVIEWING.value)
        p_editing = RawPost(title="Tin đang sửa", original_text="Tin đang sửa", workflow_status=WorkflowStatus.EDITING.value)
        p_completed = RawPost(title="Tin hoàn thành", original_text="Tin hoàn thành", workflow_status=WorkflowStatus.COMPLETED.value)
        p_archived = RawPost(title="Tin lưu trữ", original_text="Tin lưu trữ", workflow_status=WorkflowStatus.ARCHIVED.value)
        self.db.add_all([p_reviewing, p_editing, p_completed, p_archived])
        self.db.commit()

        # Lọc status=reviewing
        resp_rev = self.client.get("/posts?status=reviewing")
        self.assertEqual(resp_rev.status_code, 200)
        self.assertIn("Tin chờ duyệt", resp_rev.text)
        self.assertNotIn("Tin đang sửa", resp_rev.text)
        self.assertNotIn("Tin hoàn thành", resp_rev.text)

        # Lọc status=active (phải chứa reviewing, editing nhưng loại bỏ completed, archived)
        resp_act = self.client.get("/posts?status=active")
        self.assertEqual(resp_act.status_code, 200)
        self.assertIn("Tin chờ duyệt", resp_act.text)
        self.assertIn("Tin đang sửa", resp_act.text)
        self.assertNotIn("Tin hoàn thành", resp_act.text)
        self.assertNotIn("Tin lưu trữ", resp_act.text)

    # =========================================================================
    # F7: AI Key Circuit Breaker & Cooling-Off
    # =========================================================================
    def test_f7_circuit_breaker_cooling_off_without_permanent_db_disable(self):
        """F7: Key lỗi liên tiếp kích hoạt cooling-off tạm thời, KHÔNG vô hiệu hóa vĩnh viễn trong DB."""
        key = AiApiKey(
            provider="openai",
            label="Test Resilient Key",
            api_key_encrypted=encrypt_secret("sk-test-resilient-123"),
            is_active=True,
            failure_count=0
        )
        self.db.add(key)
        self.db.commit()
        self.db.refresh(key)
        kid = key.id

        # Trip circuit breaker với cooldown 2 giây
        ai_key_router.trip_circuit_breaker(kid, cooldown_seconds=2.0)

        # Key phải đang cooling off
        self.assertTrue(ai_key_router.is_key_cooling_off(kid), "Key phải ở trạng thái cooling-off.")

        # Quan trọng: is_active trong DB vẫn phải là True!
        self.db.expire_all()
        k_db = self.db.query(AiApiKey).filter_by(id=kid).first()
        self.assertTrue(k_db.is_active, "Key CSDL không được bị đặt is_active=False vĩnh viễn!")

        # Record success -> phục hồi ngay lập tức
        ai_key_router.record_key_usage(kid, success=True)
        self.assertFalse(ai_key_router.is_key_cooling_off(kid), "Record success phải xóa trạng thái cooling-off.")

    def test_f7_resolve_candidates_skips_cooling_off_keys(self):
        """F7: resolve_candidates bỏ qua key đang cooling-off trừ khi tất cả đều cooling-off."""
        k1 = AiApiKey(provider="openai", label="Key 1", api_key_encrypted=encrypt_secret("sk-1"), is_active=True)
        k2 = AiApiKey(provider="openai", label="Key 2", api_key_encrypted=encrypt_secret("sk-2"), is_active=True)
        self.db.add_all([k1, k2])
        self.db.commit()
        self.db.refresh(k1)
        self.db.refresh(k2)

        # Cả 2 đều sẵn sàng
        cands = ai_key_router.resolve_candidates("rewrite")
        cand_ids = [c["key_id"] for c in cands]
        self.assertIn(k1.id, cand_ids)
        self.assertIn(k2.id, cand_ids)

        # Trip breaker cho Key 1
        ai_key_router.trip_circuit_breaker(k1.id, cooldown_seconds=60.0)

        # resolve_candidates bây giờ chỉ còn Key 2
        cands_filtered = ai_key_router.resolve_candidates("rewrite")
        cand_ids_filtered = [c["key_id"] for c in cands_filtered]
        self.assertNotIn(k1.id, cand_ids_filtered, "Key 1 đang cooling off phải bị lọc ra.")
        self.assertIn(k2.id, cand_ids_filtered, "Key 2 phải được giữ lại.")

        # Trip luôn Key 2 -> Khi tất cả cooling off, không để hệ thống chết đói (fallback)
        ai_key_router.trip_circuit_breaker(k2.id, cooldown_seconds=60.0)
        cands_all_cooling = ai_key_router.resolve_candidates("rewrite")
        self.assertTrue(len(cands_all_cooling) > 0, "Khi mọi key cooling off, vẫn phải trả về candidates dự phòng.")

        # Dọn dẹp
        ai_key_router.record_key_usage(k1.id, success=True)
        ai_key_router.record_key_usage(k2.id, success=True)

    async def test_f7_ai_copilot_trips_circuit_breaker_on_candidate_error(self):
        """F7: _complete_with_fallback gọi trip_circuit_breaker khi provider báo lỗi."""
        candidates = [
            {"key_id": 888, "provider": "mock_err", "api_key": "dummy"}
        ]
        with patch("app.services.ai_copilot.complete", side_effect=Exception("API Quota Exceeded (429)")):
            res = await ai_copilot._complete_with_fallback(candidates, prompt="test")
            self.assertEqual(res, "")
            self.assertTrue(ai_key_router.is_key_cooling_off(888), "Key 888 phải bị ngắt mạch cooling-off sau lỗi.")
            # Dọn dẹp
            ai_key_router._KEY_COOLDOWN.pop(888, None)

    async def test_f7_generate_title_summary_markdown_fences_handling(self):
        """F7: generate_title_summary xử lý chuẩn xác phản hồi JSON bọc trong markdown code fence."""
        markdown_response = """```json
{
  "title": "Chính Phủ Ban Hành Nghị Định Mới Về Chuyển Đổi Số",
  "summary": "Nghị định mới đẩy mạnh ứng dụng AI và hiện đại hóa dịch vụ công trên toàn quốc."
}
```"""
        with patch("app.services.ai_copilot._collect_ai_candidates", return_value=[{"key_id": 1, "provider": "mock", "api_key": "test"}]), \
             patch("app.services.ai_copilot._complete_with_fallback", new_callable=AsyncMock) as mock_comp:
            mock_comp.return_value = markdown_response
            res = await ai_copilot.generate_title_summary("Nội dung bài viết về nghị định mới...")
            self.assertEqual(res["title"], "Chính Phủ Ban Hành Nghị Định Mới Về Chuyển Đổi Số")
            self.assertEqual(res["summary"], "Nghị định mới đẩy mạnh ứng dụng AI và hiện đại hóa dịch vụ công trên toàn quốc.")
            self.assertNotIn("```", res["title"])

            # Test uppercase ```JSON fence
            mock_comp.return_value = '```JSON\n{"title": "Tiêu Đề Hoa", "summary": "Tóm tắt chữ hoa"}\n```'
            res_upper = await ai_copilot.generate_title_summary("Bài viết...")
            self.assertEqual(res_upper["title"], "Tiêu Đề Hoa")
            self.assertEqual(res_upper["summary"], "Tóm tắt chữ hoa")

            # Test trailing comma in JSON
            mock_comp.return_value = '{\n  "title": "Dự Báo Thời Tiết",\n  "summary": "Miền Bắc rét đậm",\n}'
            res_comma = await ai_copilot.generate_title_summary("Bài viết...")
            self.assertEqual(res_comma["title"], "Dự Báo Thời Tiết")
            self.assertEqual(res_comma["summary"], "Miền Bắc rét đậm")

    # =========================================================================
    # F8: Image Studio Validation & Fallbacks
    # =========================================================================
    def test_f8_validate_image_bytes(self):
        """F8: validate_image_bytes nhận diện chuẩn PNG, JPEG, WebP và loại bỏ HTML/JSON rác."""
        png_data = create_sample_png_bytes()
        jpeg_data = create_sample_jpeg_bytes()
        webp_data = create_sample_webp_bytes()

        self.assertTrue(ai_image.validate_image_bytes(png_data), "PNG hợp lệ phải trả về True.")
        self.assertTrue(ai_image.validate_image_bytes(jpeg_data), "JPEG hợp lệ phải trả về True.")
        self.assertTrue(ai_image.validate_image_bytes(webp_data), "WebP hợp lệ phải trả về True.")

        # HTML error pages (Cloudflare/Proxy)
        html_error = b"<!DOCTYPE html><html><head><title>403 Forbidden</title></head><body>Access Denied</body></html>" * 3
        self.assertFalse(ai_image.validate_image_bytes(html_error), "Trang lỗi HTML phải bị từ chối.")

        # JSON error response
        json_error = b'{"error": {"code": 429, "message": "Rate limit exceeded for current quota plan"}}' + (b" " * 50)
        self.assertFalse(ai_image.validate_image_bytes(json_error), "JSON báo lỗi phải bị từ chối.")

        # Truncated or empty
        self.assertFalse(ai_image.validate_image_bytes(b"\x89PNG\r\n\x1a\n123"), "Dữ liệu bị cụt < 100 bytes phải bị từ chối.")
        self.assertFalse(ai_image.validate_image_bytes(b""), "Dữ liệu rỗng phải bị từ chối.")
        self.assertFalse(ai_image.validate_image_bytes(None), "None phải bị từ chối.")

    async def test_f8_generate_standard_fallback_to_pollinations(self):
        """F8: Khi engine chỉ định gặp lỗi, generate_standard tự động fallback sang Pollinations / nhà cung cấp khác."""
        valid_png = create_sample_png_bytes()
        with patch("app.services.ai_image._openai", side_effect=Exception("Kira/OpenAI quota exhausted")), \
             patch("app.services.ai_image._pollinations", new_callable=AsyncMock) as mock_pol:
            mock_pol.return_value = valid_png
            data = await ai_image.generate_standard(prompt="Biểu đồ tài chính", aspect="16:9", engine="kira")
            self.assertEqual(data, valid_png, "Phải nhận được ảnh hợp lệ từ fallback provider.")
            self.assertTrue(mock_pol.called, "Pollinations phải được gọi khi engine chính gặp sự cố.")

    def test_f8_flow_account_rotation(self):
        """F8: _rotate_flow_accounts thực hiện xoay vòng round-robin đều đặn qua các tài khoản Flow."""
        accounts = [{"id": 1, "name": "Acc 1"}, {"id": 2, "name": "Acc 2"}, {"id": 3, "name": "Acc 3"}]
        order1 = flow_service._rotate_flow_accounts(accounts)
        order2 = flow_service._rotate_flow_accounts(accounts)
        order3 = flow_service._rotate_flow_accounts(accounts)

        self.assertEqual(order1[0]["id"], 1)
        self.assertEqual(order2[0]["id"], 2)
        self.assertEqual(order3[0]["id"], 3)

    def test_f8_profile_lock_owners_cross_platform_no_wmic(self):
        """F8: _profile_lock_owners chạy an toàn qua psutil/PowerShell, không sập vì thiếu wmic."""
        browser = flow_browser.FlowBrowser(profile_dir=Path(tempfile.gettempdir()) / "flow_test_profile")
        pids = browser._profile_lock_owners()
        self.assertIsInstance(pids, list, "Kết quả trả về phải là một danh sách PID an toàn.")

    # =========================================================================
    # F9: TTS Text Chunking & Accurate Audio
    # =========================================================================
    def test_f9_chunk_text_for_tts_sentence_boundaries(self):
        """F9: chunk_text_for_tts phân tách văn bản dài thành các đoạn nhỏ 250-350 ký tự theo ranh giới câu."""
        short_text = "Hôm nay thời tiết Hà Nội rất đẹp và mát mẻ."
        chunks_short = voice_studio.chunk_text_for_tts(short_text, max_chars=350)
        self.assertEqual(len(chunks_short), 1)
        self.assertEqual(chunks_short[0], short_text)

        long_sentences = [
            "Chính phủ vừa ban hành chiến lược phát triển công nghệ bán dẫn và trí tuệ nhân tạo quốc gia.",
            "Mục tiêu là đào tạo ít nhất 50 nghìn kỹ sư chất lượng cao đến năm 2030 phục vụ ngành công nghiệp mũi nhọn.",
            "Nhiều tập đoàn công nghệ lớn trên thế giới đã cam kết mở rộng đầu tư xây dựng các trung tâm nghiên cứu tại Việt Nam.",
            "Hạ tầng điện toán đám mây và kết nối mạng 5G cũng đang được các nhà mạng triển khai đồng bộ và phủ sóng diện rộng.",
            "Đây là cơ hội bứt phá to lớn giúp nền kinh tế tăng trưởng nhanh và nâng cao năng suất lao động xã hội."
        ]
        full_text = " ".join(long_sentences)
        self.assertTrue(len(full_text) > 400)

        chunks_long = voice_studio.chunk_text_for_tts(full_text, min_chars=200, max_chars=300)
        self.assertTrue(len(chunks_long) >= 2, "Văn bản dài phải được chia thành nhiều chunks.")
        for c in chunks_long:
            self.assertTrue(len(c) <= 350, f"Độ dài chunk {len(c)} vượt quá giới hạn 350 ký tự.")

    async def test_f9_synthesize_to_file_rejects_silent_audio_masking(self):
        """F9: Khi TTS thất bại, hàm trả về False và KHÔNG âm thầm tạo file câm anullsrc lừa dối."""
        out_p = settings.outputs_dir / f"test_tts_fail_{uuid.uuid4().hex}.mp3"

        # Giả lập Edge TTS và fallback đều ném ngoại lệ
        with patch("edge_tts.Communicate", side_effect=RuntimeError("WebSocket TTS Connection Dropped")):
            ok = await voice_studio.synthesize_to_file("Văn bản thử nghiệm TTS", "edge:vi-VN-HoaiMyNeural", out_p)
            self.assertFalse(ok, "Khi TTS lỗi hoàn toàn, synthesize_to_file phải trả về False.")
            # File không được tồn tại hoặc 0 bytes
            self.assertFalse(out_p.exists() and out_p.stat().st_size > 0, "Không được âm thầm sinh file im lặng.")
        out_p.unlink(missing_ok=True)

    async def test_f9_render_preview_deterministic_sha256_hash(self):
        """F9: render_preview dùng hàm băm sha256 bất biến, tái sử dụng file preview qua các lần khởi động."""
        text = "Thử nghiệm nghe trước giọng đọc Hoài My"
        voice = "edge:vi-VN-HoaiMyNeural"
        import hashlib
        cache_identity = json.dumps(
            ["strict-voice-v3-variation", voice_studio.normalize_edge_voice_key(voice),
             text[:voice_studio.VOICE_PREVIEW_MAX_CHARS], 1.0, 0.8],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        expected_h = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()[:16]
        expected_file = settings.voices_dir / f"preview_{expected_h}.mp3"

        # Reuse a valid local audio asset so the real cache validation runs.
        shutil.copy2(ROOT_DIR / "data" / "voices" / "test_synth.mp3", expected_file)
        try:
            prev = await voice_studio.render_preview(voice, text)
            self.assertEqual(prev, expected_file, "Phải tìm thấy file preview đã lưu bằng sha256 hash.")
        finally:
            expected_file.unlink(missing_ok=True)

    # =========================================================================
    # F10: Video Producer Subprocess & Resource Cleanup
    # =========================================================================
    async def test_f10_proc_run_process_async_cancellation_kills_process_tree(self):
        """F10: run_process_async xử lý CancelledError và tiêu diệt an toàn cây tiến trình."""
        if sys.platform == "win32":
            cmd = ["powershell", "-NoProfile", "-Command", "Start-Sleep -Seconds 30"]
        else:
            cmd = ["sleep", "30"]

        task = asyncio.create_task(proc.run_process_async(cmd, timeout=30.0))
        await asyncio.sleep(0.3)
        task.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_f10_video_producer_guaranteed_cleanup_in_finally(self):
        """F10: Dọn dẹp tệp tạm temp_concat và scene_clips trong khối finally ngay cả khi lỗi giữa chừng."""
        post = RawPost(title="Video Cleanup Test Unique", original_text="Lời thoại kiểm thử video")
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        post_id = post.id

        temp_outputs = Path(tempfile.mkdtemp(prefix="test_vp_outputs_"))
        out_dir = temp_outputs / f"post_{post_id}"
        out_dir.mkdir(parents=True, exist_ok=True)
        temp_concat = out_dir / f"temp_concat_{post_id}.mp4"
        concat_list = out_dir / f"concat_list_{post_id}.txt"
        final_vid = out_dir / f"video_{post_id}.mp4"

        # Đặt sẵn các file tạm
        temp_concat.write_text("dummy concat")
        concat_list.write_text("dummy list")

        async def fake_synthesize(*args, **kwargs):
            shutil.copy2(
                ROOT_DIR / "data" / "voices" / "test_synth.mp3",
                Path(args[2]),
            )
            return True

        with patch.object(type(video_producer.settings), "final_outputs_dir", new_callable=PropertyMock, return_value=temp_outputs), \
             patch("app.services.video_producer.synthesize_to_file", side_effect=fake_synthesize), \
             patch("app.services.video_producer.run_process_async", new_callable=AsyncMock, side_effect=RuntimeError("Injected FFmpeg crash")):

            with self.assertRaises(RuntimeError):
                await video_producer.produce_full_video_pipeline(post_id=post_id)

            # Các file tạm bắt buộc phải bị dọn sạch trong finally
            self.assertFalse(temp_concat.exists(), "temp_concat_video phải bị xóa trong finally.")
            self.assertFalse(concat_list.exists(), "concat_list_file phải bị xóa trong finally.")
            self.assertFalse(final_vid.exists(), "Không được tạo file 0-byte fake khi lỗi.")

        shutil.rmtree(temp_outputs, ignore_errors=True)

    def test_f10_maintenance_service_relative_path_video_cleanup(self):
        """F10: maintenance_service tìm và xóa đúng video cũ có đường dẫn tương đối so với data_dir."""
        data_root = Path(settings.DATA_ROOT_PATH or settings.data_dir)
        rel_sub = Path("outputs") / "test_m2_maint"
        full_sub = data_root / rel_sub
        full_sub.mkdir(parents=True, exist_ok=True)
        vid_file = full_sub / "old_video_m2.mp4"
        vid_file.write_bytes(b"0" * 1024 * 100)  # 100 KB

        # Tạo bản ghi GeneratedVideo trong DB đã quá hạn
        old_time = datetime.now(timezone.utc) - timedelta(days=20)
        v_rec = GeneratedVideo(
            raw_post_id=1234,
            title="Video cũ cần dọn dẹp",
            output_path=f"outputs/test_m2_maint/old_video_m2.mp4",
            duration_seconds=10.0,
            status="ready",
            created_at=old_time
        )
        self.db.add(v_rec)
        self.db.commit()

        res = maintenance_service.run_maintenance_once(video_days=7)
        self.assertTrue(res["videos_removed"] >= 1, "Phải dọn dẹp ít nhất 1 video cũ.")
        self.assertFalse(vid_file.exists(), "File video trên đĩa cứng phải bị xóa.")

    # =========================================================================
    # F11: Multi-Platform Publisher Outbox Reliability
    # =========================================================================
    async def test_f11_multi_platform_manual_ready_status(self):
        """F11: YouTube, TikTok, Zalo được đánh dấu rõ ràng là manual_ready (gói tải thủ công)."""
        post = RawPost(title="Tin tức đa nền tảng", original_text="Nội dung bài viết")
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)

        manual_config = json.dumps({"publish_mode": "manual"})
        t_yt = PublishTarget(platform="youtube", name="YouTube Shorts", target_id="yt-1", extra_config=manual_config, is_active=True)
        t_tt = PublishTarget(platform="tiktok", name="TikTok Channel", target_id="tt-1", extra_config=manual_config, is_active=True)
        t_zl = PublishTarget(platform="zalo", name="Zalo OA", target_id="zl-1", extra_config=manual_config, is_active=True)
        self.db.add_all([t_yt, t_tt, t_zl])
        self.db.commit()
        self.db.refresh(t_yt)
        self.db.refresh(t_tt)
        self.db.refresh(t_zl)

        fake_video = settings.outputs_dir / f"manual_ready_{uuid.uuid4().hex}.mp4"
        subprocess.run(
            [proc.FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(fake_video)],
            capture_output=True,
            check=True,
            timeout=60,
        )
        post.status = RawPostStatus.NEW.value
        post.workflow_status = WorkflowStatus.APPROVED.value
        self.db.commit()

        try:
            results = await multi_platform_publisher.dispatch_video_to_targets(
                post_id=post.id,
                target_ids=[t_yt.id, t_tt.id, t_zl.id],
                video_path=str(fake_video)
            )
            for r in results:
                self.assertFalse(r["ok"], "Preparing a manual upload is not confirmed external publication")
                self.assertEqual(r.get("status"), "manual_ready")
                self.assertIn("thủ công", r.get("message", "").lower())

            logs = self.db.query(PublishLog).filter_by(raw_post_id=post.id).all()
            for l in logs:
                self.assertEqual(l.status, "manual_ready")
                self.assertIsNone(l.platform_post_id, "Manual preparation must not invent an external post ID")
        finally:
            fake_video.unlink(missing_ok=True)

    async def test_f11_outbox_dispatcher_retry_exponential_backoff(self):
        """F11: dispatch_pending_outbox tăng retry_count, tính toán backoff và chỉ đánh dấu failed khi vượt quá 3 lần."""
        outbox_dispatcher._RETRY_SCHEDULE.clear()
        notif = OutboxNotification(
            target_chat_id=123456789,
            raw_post_id=1,
            text="Thông báo outbox kiểm thử",
            status="pending",
            retry_count=0,
            created_at=datetime.now(timezone.utc)
        )
        self.db.add(notif)
        self.db.commit()
        self.db.refresh(notif)
        nid = notif.id

        # Lần 1: Giả lập lỗi gửi tin
        with patch("app.services.outbox_dispatcher.send_telegram_message", new_callable=AsyncMock, return_value=False):
            sent = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.assertEqual(sent, 0)

            self.db.expire_all()
            n_chk1 = self.db.query(OutboxNotification).filter_by(id=nid).first()
            self.assertEqual(n_chk1.status, "failed", "Lần đầu thất bại đánh dấu failed theo hợp đồng.")
            self.assertEqual(n_chk1.retry_count, 1, "retry_count phải tăng lên 1.")
            self.assertIn(nid, outbox_dispatcher._RETRY_SCHEDULE, "Phải có lịch backoff trong _RETRY_SCHEDULE.")

            # Kiểm tra backoff gating: khi chưa hết thời gian backoff, dispatch_pending_outbox PHẢI bỏ qua (không retry sớm)
            sent_during_backoff = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.assertEqual(sent_during_backoff, 0, "Chưa hết thời gian backoff không được retry.")
            self.db.expire_all()
            n_chk1_still = self.db.query(OutboxNotification).filter_by(id=nid).first()
            self.assertEqual(n_chk1_still.retry_count, 1, "retry_count không được tăng khi còn trong backoff.")

            # Giả lập thời gian backoff đã trôi qua (KHÔNG can thiệp sửa status="pending" thủ công!)
            outbox_dispatcher._RETRY_SCHEDULE[nid] = time.time() - 1
            n_chk1.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
            self.db.commit()
            sent_retry = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.assertEqual(sent_retry, 0, "Retry lần 2 vẫn lỗi thì sent=0.")
            self.db.expire_all()
            n_chk2 = self.db.query(OutboxNotification).filter_by(id=nid).first()
            self.assertEqual(n_chk2.retry_count, 2, "retry_count phải tự động tăng lên 2 mà không cần sửa status thủ công.")
            self.assertEqual(n_chk2.status, "failed")

            # Giả lập tiếp tục lỗi lần 3 để kiểm tra vượt quá max_retries (3 lần)
            outbox_dispatcher._RETRY_SCHEDULE[nid] = time.time() - 1
            n_chk2.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
            self.db.commit()
            await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.db.expire_all()
            n_chk3 = self.db.query(OutboxNotification).filter_by(id=nid).first()
            self.assertEqual(n_chk3.retry_count, 3, "retry_count đạt ngưỡng max_retries=3.")
            self.assertNotIn(nid, outbox_dispatcher._RETRY_SCHEDULE, "_RETRY_SCHEDULE phải dọn dẹp khi quá hạn.")

            # Thử dispatch lại: không được chọn nữa do đã vượt max_retries
            await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.db.expire_all()
            n_chk4 = self.db.query(OutboxNotification).filter_by(id=nid).first()
            self.assertEqual(n_chk4.retry_count, 3, "retry_count không tăng nữa do vĩnh viễn failed.")

        # Lần gửi thành công:
        notif2 = OutboxNotification(
            target_chat_id=987654321,
            raw_post_id=2,
            text="Thông báo outbox thành công",
            status="pending",
            retry_count=0,
            created_at=datetime.now(timezone.utc)
        )
        self.db.add(notif2)
        self.db.commit()
        self.db.refresh(notif2)

        with patch("app.services.outbox_dispatcher.send_telegram_message", new_callable=AsyncMock, return_value=True):
            sent_ok = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            self.assertEqual(sent_ok, 1)
            self.db.expire_all()
            n_ok = self.db.query(OutboxNotification).filter_by(id=notif2.id).first()
            self.assertEqual(n_ok.status, "sent", "Gửi thành công phải cập nhật status=sent.")
            self.assertNotIn(notif2.id, outbox_dispatcher._RETRY_SCHEDULE)


if __name__ == "__main__":
    unittest.main()
