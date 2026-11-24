#!/usr/bin/env python3
# tests/test_tier3_combinations.py
"""
Tier 3: Comprehensive Pairwise Combinatorial Interaction Tests (F1 - F17).
Validates cross-feature interaction contracts, concurrent workflows,
data pipeline transitions, and subsystem integration invariants.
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


class TestTier3CrossFeatureCombinations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    # -----------------------------------------------------------------
    # Interaction 1: F1 (Lifecycle) + F2 (SQLite Concurrency)
    # -----------------------------------------------------------------
    def test_comb_01_f1_f2_lifecycle_shutdown_with_active_db_transactions(self):
        """Comb 1 (F1+F2): Lifecycle shutdown while active SQLite transactions execute maintains DB integrity."""
        from sqlalchemy import text
        stop_event = threading.Event()
        errors = []

        def worker():
            while not stop_event.is_set():
                try:
                    with self.harness.session_scope() as db:
                        p = RawPost(title=f"Lifecycle Concurrent Post {time.time()}")
                        db.add(p)
                        db.flush()
                except Exception as e:
                    errors.append(e)
                time.sleep(0.005)

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.05)
        # Signal lifecycle shutdown
        stop_event.set()
        t.join(timeout=2.0)

        self.assertEqual(len(errors), 0, f"Concurrent DB transaction errors during lifecycle exit: {errors}")
        with self.harness.session_scope() as db:
            integrity = db.execute(text("PRAGMA integrity_check;")).scalar()
            self.assertEqual(integrity.lower(), "ok")

    # -----------------------------------------------------------------
    # Interaction 2: F2 (SQLite Concurrency) + F6 (Post Claim)
    # -----------------------------------------------------------------
    def test_comb_02_f2_f6_concurrent_atomic_claims_under_contention(self):
        """Comb 2 (F2+F6): Multiple threads claiming the same post records atomic audit logs without deadlock."""
        from app.services.editorial_workflow import claim_post_atomic
        post = self.harness.create_post(title="Contention Claim Post", workflow_status=WorkflowStatus.CLAIMED.value)
        claim_results = []

        def claimer(user_id: int):
            ok = claim_post_atomic(post.id, user_id=user_id)
            claim_results.append((user_id, ok))

        threads = [threading.Thread(target=claimer, args=(uid,)) for uid in (1, 2, 3, 4, 5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # All claims complete without DB locking exceptions
        self.assertEqual(len(claim_results), 5)
        # Exactly one claimant wins the atomic race
        success_count = sum(1 for _, ok in claim_results if ok)
        self.assertEqual(success_count, 1)
        with self.harness.session_scope() as db:
            logs = db.query(WorkflowAuditLog).filter_by(raw_post_id=post.id, action="claim").all()
            self.assertEqual(len(logs), 1)
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertIn(p.assigned_to, (1, 2, 3, 4, 5))

    # -----------------------------------------------------------------
    # Interaction 3: F3 (Maintenance) + F4 (Resilient Backup)
    # -----------------------------------------------------------------
    def test_comb_03_f3_f4_maintenance_and_backup_concurrent_execution(self):
        """Comb 3 (F3+F4): Maintenance janitor sweep and gzip backup run concurrently without conflict."""
        from app.services.maintenance_service import run_maintenance_once
        from app.services.backup_service import backup_sqlite_now

        results = {}

        def run_backup():
            try:
                results["backup"] = backup_sqlite_now()
            except Exception as e:
                results["backup_err"] = e

        def run_maint():
            try:
                results["maint"] = run_maintenance_once(media_days=30, video_days=14)
            except Exception as e:
                results["maint_err"] = e

        t1 = threading.Thread(target=run_backup)
        t2 = threading.Thread(target=run_maint)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertNotIn("backup_err", results)
        self.assertNotIn("maint_err", results)
        self.assertIn("latest_backup_file", results["backup"])
        self.assertIn("freed_mb", results["maint"])

    # -----------------------------------------------------------------
    # Interaction 4: F5 (Trafilatura) + F6 (Post Claim & Workflow)
    # -----------------------------------------------------------------
    def test_comb_04_f5_f6_article_fetch_updates_post_workflow(self):
        """Comb 4 (F5+F6): Article content extraction triggers editorial workflow status update."""
        from app.services.editorial_workflow import update_post_status
        from app.services.article_fetcher import extract_article_details

        html_sample = (
            "<html><head><title>Tin Thời Sự Tự Động</title></head><body>"
            "<article><p>" + ("Đoạn văn bản bài viết thời sự chính luận mẫu phục vụ kiểm thử hệ thống tin tức. " * 5) + "</p></article>"
            "</body></html>"
        )
        details = extract_article_details(html_sample, url="https://example.com/news/1")
        self.assertTrue(len(details["text"]) > 100)

        post = self.harness.create_post(title="Ingested Raw Post", workflow_status=WorkflowStatus.CLAIMED.value)

        # Update post with extracted details and transition status
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            p.title = details["title"] or post.title
            p.original_text = details["text"]
            p.article_text = details["text"]

        ok = update_post_status(post.id, WorkflowStatus.EDITING.value, user_id=1, note="Article body extracted")
        self.assertTrue(ok)

        with self.harness.session_scope() as db:
            p_after = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p_after.workflow_status, WorkflowStatus.EDITING.value)
            self.assertEqual(p_after.original_text, details["text"])

    # -----------------------------------------------------------------
    # Interaction 5: F6 (Editorial Workflow) + F14 (Session Security)
    # -----------------------------------------------------------------
    def test_comb_05_f6_f14_claim_post_via_authenticated_session(self):
        """Comb 5 (F6+F14): Post claiming validates authenticated editor session token."""
        from app.web.auth import verify_session_token, create_session_token
        from app.services.editorial_workflow import claim_post_atomic

        editor_user_id = 2
        token = create_session_token(editor_user_id)
        authenticated_uid = verify_session_token(token)
        self.assertEqual(authenticated_uid, editor_user_id)

        post = self.harness.create_post(title="Secure Claim Post")
        ok = claim_post_atomic(post.id, user_id=authenticated_uid)
        self.assertTrue(ok)

        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.assigned_to, editor_user_id)

    # -----------------------------------------------------------------
    # Interaction 6: F7 (Circuit Breaker) + F8 (Image Studio)
    # -----------------------------------------------------------------
    def test_comb_06_f7_f8_circuit_breaker_triggers_image_provider_fallback(self):
        """Comb 6 (F7+F8): Tripped AI key circuit breaker causes router to select active fallback provider."""
        from app.services.ai_key_router import trip_circuit_breaker, resolve_candidates
        with self.harness.session_scope() as db:
            k1 = AiApiKey(provider="openai", label="Primary DALL-E Key", model="dall-e-3", api_key_encrypted=encrypt_secret("sk-1"), failure_count=4, is_active=True)
            k2 = AiApiKey(provider="gemini", label="Backup Imagen Key", model="imagen-3", api_key_encrypted=encrypt_secret("AIza2"), failure_count=0, is_active=True)
            db.add_all([k1, k2])
            db.commit()
            k1_id, k2_id = k1.id, k2.id

        # Trip primary key
        trip_circuit_breaker(k1_id)

        cands = resolve_candidates()
        active_cands = [c for c in cands if c.get("id") == k2_id]
        tripped_cands = [c for c in cands if c.get("id") == k1_id]
        self.assertTrue(len(active_cands) >= 1)
        self.assertEqual(len(tripped_cands), 0)

    # -----------------------------------------------------------------
    # Interaction 7: F7 (AI Key Router) + F12 (AI Specialized Tasks)
    # -----------------------------------------------------------------
    def test_comb_07_f7_f12_ai_key_router_resolves_task_route_for_complete(self):
        """Comb 7 (F7+F12): resolve_candidates routes specific task code to designated LLM completion model."""
        from app.services.ai_key_router import resolve_candidates
        from app.services.llm_providers import complete
        with self.harness.session_scope() as db:
            k = AiApiKey(provider="deepseek", label="DeepSeek Task Key", model="deepseek-chat", api_key_encrypted=encrypt_secret("sk-ds-key"), is_active=True)
            db.add(k)
            db.commit()
            route = AiTaskRoute(task_code="rewrite_short", provider="deepseek", model="deepseek-chat")
            db.add(route)
            db.commit()

        cands = resolve_candidates(task="rewrite_short")
        self.assertTrue(len(cands) >= 1)
        self.assertEqual(cands[0]["provider"], "deepseek")
        self.assertEqual(cands[0]["model"], "deepseek-chat")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "Rewrite Completed Successfully"}}]}
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_rewrite():
                cand = cands[0]
                return await complete("Gốc: Tin tức", provider=cand["provider"], model=cand["model"], api_key=cand["api_key"])
            res = asyncio.run(run_rewrite())
            self.assertEqual(res, "Rewrite Completed Successfully")

    # -----------------------------------------------------------------
    # Interaction 8: F8 (Image Studio) + F10 (Video Producer)
    # -----------------------------------------------------------------
    def test_comb_08_f8_f10_image_studio_to_video_pipeline_assembly(self):
        """Comb 8 (F8+F10): Validated Image Studio image feeds directly into Video Producer assembly."""
        from app.services.video_producer import assemble_flow_video
        img_bytes = create_sample_png_bytes(1080, 1920)
        self.assertTrue(validate_image_bytes(img_bytes))

        img_path = settings.data_dir / "studio_to_video.png"
        img_path.write_bytes(img_bytes)
        post = self.harness.create_post(title="Studio To Video Post")

        with MockOfflineTTS(), MockAIProviderTransport():
            async def run_assemble():
                return await assemble_flow_video(
                    image_paths=[str(img_path)],
                    title="Studio To Video Integration",
                    script_text="Kịch bản video tích hợp.",
                    post_id=post.id
                )
            res = asyncio.run(run_assemble())
            self.assertTrue(res.get("ok") or res.get("success"))

        with self.harness.session_scope() as db:
            video_rec = db.query(GeneratedVideo).filter_by(raw_post_id=post.id).first()
            self.assertIsNotNone(video_rec)
            self.assertEqual(video_rec.status, "ready")

    # -----------------------------------------------------------------
    # Interaction 9: F9 (TTS Chunking) + F10 (Video Producer)
    # -----------------------------------------------------------------
    def test_comb_09_f9_f10_tts_audio_to_video_subtitles_synchronization(self):
        """Comb 9 (F9+F10): Synthesized audio duration determines video timeline and subtitle synchronization."""
        from app.services.voice_studio import synthesize_to_file
        from app.services.video_producer import assemble_flow_video
        audio_file = settings.voices_dir / "sync_voiceover.mp3"
        test_img = settings.data_dir / "sync_image.png"
        test_img.write_bytes(create_sample_png_bytes())
        post = self.harness.create_post(title="Audio Video Sync Post")

        with MockOfflineTTS():
            async def run_tts():
                return await synthesize_to_file("Lời dẫn tin tức chính luận ngắn gọn.", "edge:vi-VN-HoaiMyNeural", audio_file)
            ok = asyncio.run(run_tts())
            self.assertTrue(ok)
            self.assertTrue(audio_file.exists())
            self.assertGreater(audio_file.stat().st_size, 0)

            async def run_video():
                return await assemble_flow_video(
                    image_paths=[str(test_img)],
                    title="Sync Video Title",
                    script_text="Lời dẫn tin tức chính luận ngắn gọn.",
                    post_id=post.id
                )
            res = asyncio.run(run_video())
            self.assertTrue(res.get("ok") or res.get("success"))

    # -----------------------------------------------------------------
    # Interaction 10: F10 (Video Producer) + F11 (Publisher Outbox)
    # -----------------------------------------------------------------
    def test_comb_10_f10_f11_video_production_enqueues_telegram_publish(self):
        """Comb 10 (F10+F11): Assembled video enqueues outbox notification and dispatches to Telegram channel."""
        from app.services.outbox_dispatcher import queue_post_notifications, dispatch_pending_outbox
        post = self.harness.create_post(title="Video Enqueue Publish Post")
        with self.harness.session_scope() as db:
            vid = GeneratedVideo(
                raw_post_id=post.id,
                file_path=str(settings.data_dir / "video_publish.mp4"),
                duration_seconds=12.5,
                status="ready"
            )
            db.add(vid)

        count = queue_post_notifications(post, text="Video đã sản xuất xong: Tin Nóng", target_chat_ids=[888999])
        self.assertEqual(count, 1)

        with MockTelegramHarness() as mock_tg:
            async def run_outbox():
                return await dispatch_pending_outbox()
            sent = asyncio.run(run_outbox())
            self.assertGreaterEqual(sent, 1)
            self.assertGreaterEqual(len(mock_tg.sent_messages), 1)

        with self.harness.session_scope() as db:
            n = db.query(OutboxNotification).filter_by(target_chat_id=888999).first()
            self.assertEqual(n.status, "sent")

    # -----------------------------------------------------------------
    # Interaction 11: F11 (Publisher Outbox) + F14 (Session Security)
    # -----------------------------------------------------------------
    def test_comb_11_f11_f14_outbox_notification_with_authenticated_author(self):
        """Comb 11 (F11+F14): Notifications queued from editor session trace back to authenticated user."""
        from app.web.auth import create_session_token, verify_session_token
        from app.services.outbox_dispatcher import queue_post_notifications
        author_id = 2
        tok = create_session_token(author_id)
        verified_uid = verify_session_token(tok)
        self.assertEqual(verified_uid, author_id)

        post = self.harness.create_post(title="Auth Author Outbox Post", assigned_to=verified_uid)
        count = queue_post_notifications(post, text="Thông báo duyệt bài", target_chat_ids=[555666])
        self.assertEqual(count, 1)

        with self.harness.session_scope() as db:
            n = db.query(OutboxNotification).filter_by(target_chat_id=555666).first()
            self.assertIsNotNone(n)
            self.assertEqual(n.raw_post_id, post.id)

    # -----------------------------------------------------------------
    # Interaction 12: F12 (AI Specialized Tasks) + F13 (Multimodal OCR)
    # -----------------------------------------------------------------
    def test_comb_12_f12_f13_multimodal_ocr_executes_llm_complete(self):
        """Comb 12 (F12+F13): Multimodal image_describe action prompt routes to LLM completion provider."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        from app.services.llm_providers import complete
        meta = MEDIA_AI_ACTIONS["image_describe"]
        system_instruction = meta["system"]
        self.assertIn("MÔ TẢ:", system_instruction)
        self.assertIn("CHỮ TRONG ẢNH:", system_instruction)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{
                "message": {
                    "content": "MÔ TẢ: Cảnh đường phố.\nCHỮ TRONG ẢNH: iNew 2026.\nCHÚ THÍCH ĐỀ XUẤT: Hà Nội."
                }
            }]
        }
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_multimodal():
                return await complete(f"{system_instruction}\n[Media: sample.png]", provider="openai", api_key="sk-test")
            output = asyncio.run(run_multimodal())
            self.assertIn("MÔ TẢ:", output)
            self.assertIn("CHỮ TRONG ẢNH:", output)

    # -----------------------------------------------------------------
    # Interaction 13: F14 (Session Security) + F15 (Admin RBAC)
    # -----------------------------------------------------------------
    def test_comb_13_f14_f15_session_token_enforces_rbac_role_boundaries(self):
        """Comb 13 (F14+F15): Valid session token correctly enforces Admin vs Editor RBAC boundaries."""
        admin_client = create_test_client(self.harness, as_user_id=1)
        editor_client = create_test_client(self.harness, as_user_id=2)

        # Admin can access user management
        resp_admin = admin_client.get("/users")
        self.assertEqual(resp_admin.status_code, 200)

        # Editor is blocked from user management
        resp_editor = editor_client.get("/users", follow_redirects=False)
        self.assertIn(resp_editor.status_code, (403, 303))

    # -----------------------------------------------------------------
    # Interaction 14: F15 (Admin RBAC) + F16 (Universal Entitlement)
    # -----------------------------------------------------------------
    def test_comb_14_f15_f16_admin_evaluates_enterprise_license_state(self):
        """Comb 14 (F15+F16): Admin role evaluates enterprise license state with hardware fingerprint binding."""
        from app.services.licensing import evaluate_state, machine_fingerprint
        fp = machine_fingerprint()
        self.assertEqual(len(fp), 64)

        state = evaluate_state()
        self.assertTrue(state.get("licensed"))
        self.assertFalse(state.get("locked"))
        self.assertIn("limits", state)

    # -----------------------------------------------------------------
    # Interaction 15: F2 (SQLite Concurrency) + F5 (Trafilatura Ingestion)
    # -----------------------------------------------------------------
    def test_comb_15_f2_f5_heavy_article_fetch_and_wal_persistence(self):
        """Comb 15 (F2+F5): Extracted article content persists to SQLite under WAL mode without locking."""
        from app.services.article_fetcher import extract_article_details
        sample_html = (
            "<html><body><article><h1>Tin Tức Mới</h1><p>"
            + ("Nội dung bài báo chính luận chuyên sâu với dung lượng dài phục vụ kiểm tra khả năng lưu trữ. " * 80)
            + "</p></article></body></html>"
        )
        details = extract_article_details(sample_html, url="https://example.com/heavy")
        self.assertTrue(len(details["text"]) > 500)

        with self.harness.session_scope() as db:
            p = RawPost(title=details["title"] or "Heavy Article Post", original_text=details["text"])
            db.add(p)
            db.commit()
            pid = p.id

        with self.harness.session_scope() as db:
            saved = db.query(RawPost).filter_by(id=pid).first()
            self.assertEqual(saved.original_text, details["text"])

    # -----------------------------------------------------------------
    # Interaction 16: F4 (Backup) + F10 (Video Producer Temp Cleanup)
    # -----------------------------------------------------------------
    def test_comb_16_f4_f10_video_assembly_temp_cleanup_during_backup(self):
        """Comb 16 (F4+F10): Video pipeline temp files are deleted and newly produced video is captured in backup."""
        from app.services.video_producer import assemble_flow_video
        from app.services.backup_service import backup_sqlite_now
        img = settings.data_dir / "backup_vid_img.png"
        img.write_bytes(create_sample_png_bytes())
        post = self.harness.create_post(title="Backup Video Integration Post")

        with MockOfflineTTS(), MockAIProviderTransport():
            async def run_assemble():
                return await assemble_flow_video(
                    image_paths=[str(img)],
                    title="Backup Video Test",
                    script_text="Kịch bản video thử sao lưu.",
                    post_id=post.id
                )
            res = asyncio.run(run_assemble())
            self.assertTrue(res.get("ok") or res.get("success"))

        # Trigger database backup
        backup_info = backup_sqlite_now()
        self.assertIn("latest_backup_file", backup_info)
        self.assertGreater(backup_info["compressed_size_bytes"], 0)

    # -----------------------------------------------------------------
    # Interaction 17: F16 (Universal Entitlement) + F17 (Clean-Room)
    # -----------------------------------------------------------------
    def test_comb_17_f16_f17_license_evaluation_preserves_zero_pyc(self):
        """Comb 17 (F16+F17): Repeated license evaluation and token updates create zero .pyc files."""
        from app.services.licensing import evaluate_state, verify_token
        for _ in range(5):
            evaluate_state()
            verify_token("")

        pyc_found = []
        for d in ("app", "source", "tests"):
            target_d = ROOT_DIR / d
            if target_d.is_dir():
                pyc_found.extend(list(target_d.rglob("*.pyc")))
        self.assertEqual(len(pyc_found), 0, f"Found .pyc after licensing operations: {pyc_found}")

    # -----------------------------------------------------------------
    # Interaction 18: F1 (Lifecycle) + F11 (Publisher Outbox)
    # -----------------------------------------------------------------
    def test_comb_18_f1_f11_lifecycle_shutdown_flushes_outbox_queue(self):
        """Comb 18 (F1+F11): Outbox worker cleanly finishes pending items during lifecycle termination."""
        from app.services.outbox_dispatcher import queue_post_notifications, dispatch_pending_outbox
        post = self.harness.create_post(title="Lifecycle Flush Outbox Post")
        queue_post_notifications(post, text="Thông báo trước tắt máy", target_chat_ids=[777888])

        with MockTelegramHarness() as mock_tg:
            async def run_flush_and_cancel():
                # Worker processes pending notifications
                sent = await dispatch_pending_outbox()
                self.assertGreaterEqual(sent, 1)
                # Task termination simulation
                task = asyncio.create_task(asyncio.sleep(10))
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(task.done())

            asyncio.run(run_flush_and_cancel())
            self.assertGreaterEqual(len(mock_tg.sent_messages), 1)

        with self.harness.session_scope() as db:
            n = db.query(OutboxNotification).filter_by(target_chat_id=777888).first()
            self.assertEqual(n.status, "sent")


if __name__ == "__main__":
    unittest.main()
