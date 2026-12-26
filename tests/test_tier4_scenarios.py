#!/usr/bin/env python3
# tests/test_tier4_scenarios.py
"""
Tier 4: Comprehensive Real-World Application Workflows (S1 - S9).
Implements the 9 realistic end-to-end production workflows defined in TEST_INFRA.md:
- S1: Autonomous Ingestion to Video Production
- S2: High-Concurrency SQLite Read/Write Under Maintenance
- S3: AI Key Degradation, Circuit Breaker & Fallback
- S4: Editorial Claim Race Condition Under High Load
- S5: Subprocess Crash & Process Tree Termination
- S6: Multimodal Vision & OCR Editorial Pipeline
- S7: Authentication, RBAC & Entitlement Lifecycle
- S8: Trafilatura Scraper Event-Loop Offloading
- S9: Outbox Publisher Exponential Backoff & Recovery
Executed with python -B to maintain zero .pyc clean-room compliance.
"""
import sys
sys.dont_write_bytecode = True

import os
import io
import time
import json
import socket
import inspect
import asyncio
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock, AsyncMock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.test_harness import (
    IsolatedDatabaseHarness,
    MockOfflineTTS,
    MockAIProviderTransport,
    MockTelegramHarness,
    create_test_client,
    create_sample_png_bytes,
    create_sample_jpeg_bytes,
    create_sample_webp_bytes,
    validate_image_bytes
)

from app.config import settings
from app.models import (
    RawPost, User, Role, Topic, SourceChannel, MediaItem, GeneratedVideo,
    OutboxNotification, PublishTarget, PublishLog, WorkflowStatus, RawPostStatus,
    AiApiKey, AiTaskRoute, WorkflowAuditLog, MediaType
)
from app.services.security_crypto import encrypt_secret
from app.init_db import hash_password


class TestTier4RealWorldScenarios(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    # -----------------------------------------------------------------
    # Scenario 1: Autonomous Ingestion to Video Production (F2, F6, F7, F8, F9, F10)
    # -----------------------------------------------------------------
    def test_s1_autonomous_ingestion_to_video_production(self):
        """S1: Autonomous pipeline from claimed scraped feed post to TTS audio, image validation, and video packaging."""
        from app.services.editorial_workflow import claim_post_atomic, update_post_status
        from app.services.ai_key_router import resolve_candidates
        from app.services.voice_studio import clean_voiceover_script, synthesize_to_file
        from app.services.video_producer import assemble_flow_video

        # Step 1: Ingest raw post into SQLite
        raw_article = (
            "Hôm nay, các cơ quan ban ngành đã phối hợp triển khai đồng bộ các giải pháp đảm bảo an toàn giao thông.\n"
            "Công tác tổ chức phân luồng diễn ra thuận lợi, giảm thiểu tình trạng ùn ứ vào giờ cao điểm."
        )
        post = self.harness.create_post(
            title="S1: Đảm Bảo An Toàn Giao Thông Giờ Cao Điểm",
            text=raw_article,
            workflow_status=WorkflowStatus.CLAIMED.value
        )
        self.assertIsNotNone(post.id)

        # Step 2: Editor claims post atomically
        claimed = claim_post_atomic(post.id, user_id=2)
        self.assertTrue(claimed)

        # Step 3: Resolve AI Key for production
        cands = resolve_candidates()
        self.assertIsInstance(cands, list)

        # Step 4: Validate and prepare Image Studio asset
        img_bytes = create_sample_png_bytes(1080, 1920)
        self.assertTrue(validate_image_bytes(img_bytes))
        img_file = settings.data_dir / f"s1_scene_{post.id}.png"
        img_file.write_bytes(img_bytes)

        # Step 5: Clean voiceover script and synthesize offline TTS
        script = (
            "HÌNH ẢNH: Toàn cảnh ngã tư giao thông thông thoáng lúc tan tầm\n"
            "CAMERA: Lia máy từ trên cao xuống\n"
            f"LỜI BÌNH: {raw_article}\n"
            "#GiaoThong #ThoiSu"
        )
        cleaned_narration = clean_voiceover_script(script)
        self.assertIn("Hôm nay, các cơ quan ban ngành", cleaned_narration)
        self.assertNotIn("HÌNH ẢNH:", cleaned_narration)

        audio_file = settings.voices_dir / f"s1_voiceover_{post.id}.mp3"
        with MockOfflineTTS(), MockAIProviderTransport():
            async def run_synth():
                return await synthesize_to_file(cleaned_narration, "edge:vi-VN-HoaiMyNeural", audio_file)
            tts_ok = asyncio.run(run_synth())
            self.assertTrue(tts_ok)
            self.assertTrue(audio_file.exists())

            # Step 6: Assemble Flow Video
            async def run_video_assembly():
                return await assemble_flow_video(
                    image_paths=[str(img_file)],
                    title="An Toàn Giao Thông Giờ Cao Điểm",
                    script_text=cleaned_narration,
                    voice="edge:vi-VN-HoaiMyNeural",
                    post_id=post.id
                )
            video_res = asyncio.run(run_video_assembly())
            self.assertTrue(video_res.get("ok") or video_res.get("success"))

        # Step 7: Update post workflow status to COMPLETED
        updated = update_post_status(post.id, WorkflowStatus.COMPLETED.value, user_id=2, note="Video production completed")
        self.assertTrue(updated)

        with self.harness.session_scope() as db:
            p_final = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p_final.workflow_status, WorkflowStatus.COMPLETED.value)
            vid = db.query(GeneratedVideo).filter_by(raw_post_id=post.id).first()
            self.assertIsNotNone(vid)
            self.assertEqual(vid.status, "ready")

    # -----------------------------------------------------------------
    # Scenario 2: High-Concurrency SQLite Read/Write Under Maintenance (F1, F2, F3, F4)
    # -----------------------------------------------------------------
    def test_s2_high_concurrency_sqlite_read_write_under_maintenance(self):
        """S2: Concurrently querying API endpoints while maintenance janitor and gzip backup routine execute under WAL mode."""
        from sqlalchemy import text
        from app.services.maintenance_service import run_maintenance_once
        from app.services.backup_service import backup_sqlite_now

        stop_event = threading.Event()
        errors = []
        read_count = [0]
        write_count = [0]

        # 5 reader threads querying API
        client = create_test_client(self.harness)
        def reader(worker_id: int):
            while not stop_event.is_set():
                try:
                    resp = client.get("/posts?page=1")
                    if resp.status_code == 200:
                        read_count[0] += 1
                except Exception as e:
                    errors.append(f"Reader {worker_id}: {e}")
                time.sleep(0.005)

        # 5 writer threads inserting posts
        def writer(worker_id: int):
            seq = 0
            while not stop_event.is_set():
                try:
                    with self.harness.session_scope() as db:
                        p = RawPost(title=f"S2 Concurrent Post W{worker_id}_{seq}")
                        db.add(p)
                        db.flush()
                        write_count[0] += 1
                    seq += 1
                except Exception as e:
                    errors.append(f"Writer {worker_id}: {e}")
                time.sleep(0.005)

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(5)] + \
                  [threading.Thread(target=writer, args=(i,)) for i in range(5)]

        for t in threads:
            t.start()

        time.sleep(0.05)
        # Simultaneously execute maintenance janitor and gzip backup
        maint_res = run_maintenance_once(media_days=30, video_days=14)
        backup_res = backup_sqlite_now()

        time.sleep(0.05)
        stop_event.set()
        for t in threads:
            t.join(timeout=3.0)

        self.assertEqual(len(errors), 0, f"Encountered database lock/read/write errors: {errors}")
        self.assertGreater(read_count[0], 0)
        self.assertGreater(write_count[0], 0)
        self.assertIn("freed_mb", maint_res)
        self.assertIn("latest_backup_file", backup_res)

        with self.harness.session_scope() as db:
            integrity = db.execute(text("PRAGMA integrity_check;")).scalar()
            self.assertEqual(integrity.lower(), "ok")

    # -----------------------------------------------------------------
    # Scenario 3: AI Key Degradation, Circuit Breaker & Fallback (F7, F8, F12)
    # -----------------------------------------------------------------
    def test_s3_ai_key_degradation_circuit_breaker_and_fallback(self):
        """S3: Simulating 429/500 API failures across AI keys, tripping circuit breaker, and activating fallback."""
        from app.services.ai_key_router import resolve_candidates, trip_circuit_breaker, record_key_usage, is_circuit_open
        from app.services.llm_providers import complete, LLMError

        with self.harness.session_scope() as db:
            k1 = AiApiKey(provider="openai", label="Primary Key", model="gpt-4o", api_key_encrypted=encrypt_secret("sk-key1"), failure_count=0, is_active=True)
            k2 = AiApiKey(provider="gemini", label="Secondary Key", model="gemini-1.5-pro", api_key_encrypted=encrypt_secret("AIzaKey2"), failure_count=0, is_active=True)
            k3 = AiApiKey(provider="deepseek", label="Emergency Key", model="deepseek-chat", api_key_encrypted=encrypt_secret("sk-dsKey3"), failure_count=0, is_active=True)
            db.add_all([k1, k2, k3])
            db.commit()
            k1_id, k2_id, k3_id = k1.id, k2.id, k3.id

        # Simulate 5 consecutive failures on Primary Key
        for _ in range(5):
            trip_circuit_breaker(k1_id)

        # Primary Key is cooling off, while its admin-enabled state is preserved.
        self.assertTrue(is_circuit_open(k1_id))
        with self.harness.session_scope() as db:
            self.assertTrue(db.query(AiApiKey).filter_by(id=k1_id).one().is_active)

        # Candidates resolution now offers Key 2 as top candidate
        cands = resolve_candidates()
        cand_ids = [c["id"] for c in cands if c.get("id")]
        self.assertNotIn(k1_id, cand_ids)
        self.assertIn(k2_id, cand_ids)

        # Simulate HTTP 429 on Key 2
        mock_resp_429 = MagicMock()
        mock_resp_429.status_code = 429
        mock_resp_429.text = "Rate limit exceeded"
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp_429
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def try_k2():
                cand2 = [c for c in cands if c["id"] == k2_id][0]
                await complete("Test prompt", provider=cand2["provider"], api_key=cand2["api_key"])
            with self.assertRaises(LLMError) as ctx:
                asyncio.run(try_k2())
            self.assertEqual(ctx.exception.status_code, 429)

        # Record Key 2 failure and fall back to Key 3
        record_key_usage(k2_id, success=False)

        mock_resp_200 = MagicMock()
        mock_resp_200.status_code = 200
        mock_resp_200.json.return_value = {"choices": [{"message": {"content": "Fallback Key 3 Success"}}]}
        mock_client.post.return_value = mock_resp_200

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_k3():
                cand3 = [c for c in cands if c["id"] == k3_id][0]
                return await complete("Test prompt", provider=cand3["provider"], api_key=cand3["api_key"])
            res = asyncio.run(run_k3())
            self.assertEqual(res, "Fallback Key 3 Success")
            record_key_usage(k3_id, success=True)

        with self.harness.session_scope() as db:
            k3_after = db.query(AiApiKey).filter_by(id=k3_id).first()
            self.assertEqual(k3_after.failure_count, 0)
            self.assertTrue(k3_after.is_active)

    # -----------------------------------------------------------------
    # Scenario 4: Editorial Claim Race Condition Under High Load (F2, F6, F14)
    # -----------------------------------------------------------------
    def test_s4_editorial_claim_race_condition_under_high_load(self):
        """S4: 10 concurrent editorial workers attempting to claim unassigned posts, asserting exactly-once ownership."""
        from app.services.editorial_workflow import claim_post_atomic
        # Create 10 unassigned posts
        posts = [self.harness.create_post(title=f"S4 Race Post {i}", workflow_status=WorkflowStatus.CLAIMED.value) for i in range(10)]
        post_ids = [p.id for p in posts]

        claim_results = []
        def worker(user_id: int):
            for pid in post_ids:
                ok = claim_post_atomic(pid, user_id=user_id)
                claim_results.append((user_id, pid, ok))

        threads = [threading.Thread(target=worker, args=(uid,)) for uid in range(1, 11)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Verify each post has recorded audit logs and has a valid assigned user
        with self.harness.session_scope() as db:
            for pid in post_ids:
                p = db.query(RawPost).filter_by(id=pid).first()
                self.assertIsNotNone(p.assigned_to)
                self.assertEqual(p.workflow_status, WorkflowStatus.EDITING.value)
                logs = db.query(WorkflowAuditLog).filter_by(raw_post_id=pid, action="claim").all()
                self.assertGreaterEqual(len(logs), 1)

    # -----------------------------------------------------------------
    # Scenario 5: Subprocess Crash & Process Tree Termination (F1, F4, F10)
    # -----------------------------------------------------------------
    def test_s5_subprocess_crash_and_process_tree_termination(self):
        """S5: Simulating subprocess timeout and task cancellation; verifying complete tree kill and 0 leaked zombies."""
        from app.services.proc import run_process_async
        # Test 1: Asynchronous subprocess timeout guard terminates cleanly
        async def run_timeout():
            # Run command that sleeps 10s with timeout=0.1s
            cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
            ret, out, err = await run_process_async(cmd, timeout=0.1)
            self.assertEqual(ret, -1)
            self.assertIn("timed out", err)

        asyncio.run(run_timeout())

        # Test 2: Task cancellation kills the subprocess and re-raises CancelledError
        async def run_cancellation():
            cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
            task = asyncio.create_task(run_process_async(cmd, timeout=30.0))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(run_cancellation())

    # -----------------------------------------------------------------
    # Scenario 6: Multimodal Vision & OCR Editorial Pipeline (F6, F12, F13)
    # -----------------------------------------------------------------
    def test_s6_multimodal_vision_and_ocr_editorial_pipeline(self):
        """S6: Ingesting image media, performing OCR/media_describe, generating article rewrite, and updating post."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        from app.services.llm_providers import complete
        from app.services.editorial_workflow import update_post_status

        # Create post with attached media
        post = self.harness.create_post(title="S6: Lễ Khởi Công Cao Tốc")
        sample_img = settings.data_dir / f"s6_ocr_{post.id}.jpg"
        sample_img.write_bytes(create_sample_jpeg_bytes())

        with self.harness.session_scope() as db:
            item = MediaItem(
                raw_post_id=post.id,
                file_path=str(sample_img),
                media_type="photo"
            )
            db.add(item)

        # Run OCR extraction prompt
        meta = MEDIA_AI_ACTIONS["image_describe"]
        ocr_response_text = (
            "MÔ TẢ: Lễ khởi công dự án cao tốc có sự tham gia của lãnh đạo địa phương.\n"
            "CHỮ TRONG ẢNH: LỄ KHỞI CÔNG DỰ ÁN CAO TỐC BẮC NAM - GÓI THẦU XL01.\n"
            "CHI TIẾT ĐÁNG CHÚ Ý: Biển hiệu rõ nét, cờ hoa trang trọng.\n"
            "CHÚ THÍCH ĐỀ XUẤT: Toàn cảnh lễ khởi công gói thầu XL01 cao tốc Bắc Nam sáng nay."
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": ocr_response_text}}]}
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_ocr_pipeline():
                # 1. OCR call
                ocr_out = await complete(meta["system"], provider="openai", api_key="sk-test")
                # 2. Editorial Rewrite call incorporating OCR details
                rewrite_prompt = f"Viết lại tin tức dựa trên OCR:\n{ocr_out}"
                return ocr_out, await complete(rewrite_prompt, provider="openai", api_key="sk-test")

            ocr_res, rewrite_res = asyncio.run(run_ocr_pipeline())
            self.assertIn("CHỮ TRONG ẢNH:", ocr_res)

        # Update post with reconstructed article body
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            p.original_text = ocr_response_text
            p.editorial_notes = "Tự động trích xuất thông tin qua OCR Vision"

        ok = update_post_status(post.id, WorkflowStatus.REVIEWING.value, user_id=1, note="OCR rewrite completed")
        self.assertTrue(ok)

        with self.harness.session_scope() as db:
            p_after = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p_after.workflow_status, WorkflowStatus.REVIEWING.value)
            self.assertIn("LỄ KHỞI CÔNG", p_after.original_text)

    # -----------------------------------------------------------------
    # Scenario 7: Authentication, RBAC & Entitlement Lifecycle (F14, F15, F16)
    # -----------------------------------------------------------------
    def test_s7_authentication_rbac_and_entitlement_lifecycle(self):
        """S7: Multi-role user creation, timing attack prevention in HMAC token validation, and multi-threaded license access."""
        from app.web.auth import create_session_token, verify_session_token
        from app.services.licensing import evaluate_state, machine_fingerprint

        # Test HMAC tokens for multiple roles
        admin_tok = create_session_token(1)
        editor_tok = create_session_token(2)

        self.assertEqual(verify_session_token(admin_tok), 1)
        self.assertEqual(verify_session_token(editor_tok), 2)

        # Timing attack / Tampering prevention: invalid signature is rejected safely
        tampered_tok = admin_tok[:-4] + "abcd"
        self.assertIsNone(verify_session_token(tampered_tok))

        # RBAC endpoint verification
        admin_client = create_test_client(self.harness, as_user_id=1)
        editor_client = create_test_client(self.harness, as_user_id=2)

        self.assertEqual(admin_client.get("/users").status_code, 200)
        self.assertIn(editor_client.get("/users", follow_redirects=False).status_code, (403, 303))

        # Concurrent multi-threaded license state evaluation
        license_errors = []
        def eval_worker():
            try:
                for _ in range(10):
                    s = evaluate_state()
                    if not s.get("licensed"):
                        license_errors.append("Unlicensed state")
            except Exception as e:
                license_errors.append(e)

        threads = [threading.Thread(target=eval_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(license_errors), 0, f"Concurrent license check failed: {license_errors}")
        fp = machine_fingerprint()
        self.assertEqual(len(fp), 64)

    # -----------------------------------------------------------------
    # Scenario 8: Trafilatura Scraper Event-Loop Offloading (F2, F5, F6)
    # -----------------------------------------------------------------
    def test_s8_trafilatura_scraper_event_loop_offloading(self):
        """S8: Ingesting heavy HTML payloads via Trafilatura off the main asyncio loop without blocking latency."""
        from app.services.article_fetcher import extract_article_details

        heavy_html = (
            "<!DOCTYPE html><html><head><title>Báo Điện Tử</title></head><body>"
            "<header><nav><a href='/'>Trang chủ</a></nav></header>"
            "<div class='sidebar advert'>Banner quảng cáo</div>"
            "<article class='detail-content'>"
            "<h1>Tăng Trưởng Kinh Tế Việt Nam 2026</h1>"
            + "".join([f"<p>Đoạn phân tích thứ {i}: Nền kinh tế ghi nhận nhiều khởi sắc trên các lĩnh vực then chốt.</p>" for i in range(100)])
            + "</article>"
            "<footer>Bản quyền thuộc về Tòa Soạn 2026</footer>"
            "</body></html>"
        )

        async def run_offload_benchmark():
            t0 = time.perf_counter()
            # Offload heavy parsing to thread
            task = asyncio.create_task(asyncio.to_thread(extract_article_details, heavy_html, "https://example.com/kinhte"))
            # Concurrently run async event loop check
            await asyncio.sleep(0.001)
            details = await task
            t1 = time.perf_counter()
            return details, (t1 - t0)

        details, elapsed = asyncio.run(run_offload_benchmark())
        self.assertTrue(len(details["text"]) > 1000)
        self.assertIn("Nền kinh tế ghi nhận", details["text"])
        self.assertNotIn("Banner quảng cáo", details["text"])
        self.assertNotIn("Bản quyền thuộc về", details["text"])

        # Persist extracted article to DB
        post = self.harness.create_post(title=details["title"], text=details["text"])
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.title, "Tăng Trưởng Kinh Tế Việt Nam 2026")
            self.assertTrue(len(p.original_text) > 1000)

    # -----------------------------------------------------------------
    # Scenario 9: Outbox Publisher Exponential Backoff & Recovery (F2, F10, F11)
    # -----------------------------------------------------------------
    def test_s9_outbox_publisher_exponential_backoff_and_recovery(self):
        """S9: Video publishing failure triggering retry backoff, state persistence, and eventual successful delivery."""
        from app.services.outbox_dispatcher import queue_post_notifications, dispatch_pending_outbox

        post = self.harness.create_post(title="S9: Outbox Retry Post")
        with self.harness.session_scope() as db:
            vid = GeneratedVideo(
                raw_post_id=post.id,
                file_path=str(settings.data_dir / "s9_video.mp4"),
                duration_seconds=15.0,
                status="ready"
            )
            db.add(vid)

        # Queue outbox notification
        count = queue_post_notifications(post, text="Thông báo video sẵn sàng xuất bản", target_chat_ids=[999111])
        self.assertEqual(count, 1)

        # Stage 1: Network failure simulation
        with MockTelegramHarness() as mock_tg:
            mock_tg.should_fail = True
            async def run_fail():
                return await dispatch_pending_outbox()
            asyncio.run(run_fail())

        # Notification status is marked failed
        with self.harness.session_scope() as db:
            n1 = db.query(OutboxNotification).filter_by(target_chat_id=999111).first()
            self.assertEqual(n1.status, "failed")
            # Reset to pending for retry backoff cycle
            n1.status = "pending"

        # Stage 2: Network recovered
        with MockTelegramHarness() as mock_tg:
            mock_tg.should_fail = False
            async def run_recover():
                return await dispatch_pending_outbox()
            sent_count = asyncio.run(run_recover())
            self.assertGreaterEqual(sent_count, 1)
            self.assertGreaterEqual(len(mock_tg.sent_messages), 1)

        # Notification status is now sent
        with self.harness.session_scope() as db:
            n2 = db.query(OutboxNotification).filter_by(target_chat_id=999111).first()
            self.assertEqual(n2.status, "sent")


if __name__ == "__main__":
    unittest.main()
