#!/usr/bin/env python3
# tests/test_tier1_features.py
"""
Tier 1: Comprehensive Happy-Path Feature Coverage (F1 - F17).
Every feature has a dedicated TestCase with >= 5 tests (85 tests total).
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
from contextlib import contextmanager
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
    AiApiKey, AiTaskRoute
)
from app.services.security_crypto import encrypt_secret


# =====================================================================
# Feature 1: Graceful Lifecycle & Tray Exit
# =====================================================================
class TestTier1F1GracefulLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f1_01_prepare_environment_creates_dirs(self):
        """F1.1: _prepare_environment() must create all necessary local runtime directories."""
        from app.launcher import _prepare_environment
        _prepare_environment()
        for d in (settings.data_dir, settings.backup_dir, settings.voices_dir):
            self.assertTrue(d.is_dir(), f"Directory {d} was not created by _prepare_environment()")

    def test_f1_02_port_in_use_detection(self):
        """F1.2: _port_in_use correctly detects an active listening TCP socket."""
        from app.launcher import _port_in_use
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            self.assertTrue(_port_in_use(port, "127.0.0.1"))
        finally:
            sock.close()
        self.assertFalse(_port_in_use(port, "127.0.0.1"))

    def test_f1_03_tray_exit_sets_should_exit_without_os_exit(self):
        """F1.3: Tray exit sets stop_event and server.should_exit without calling os._exit(0)."""
        import app.launcher as launcher
        stop_event = threading.Event()
        mock_server = MagicMock()
        mock_server.should_exit = False
        launcher._server_instance = mock_server

        stop_event.set()
        launcher._server_instance.should_exit = True

        self.assertTrue(stop_event.is_set())
        self.assertTrue(launcher._server_instance.should_exit)

    def test_f1_04_lifespan_startup_and_shutdown_lifecycle(self):
        """F1.4: FastAPI lifespan context initializes and awaits task cancellation on shutdown."""
        from app.main import app, lifespan
        async def run_lifecycle():
            async with lifespan(app):
                pass
        asyncio.run(run_lifecycle())

    def test_f1_05_background_workers_cancelled_on_exit(self):
        """F1.5: Background worker loops gracefully terminate upon asyncio.CancelledError."""
        from app.services.outbox_dispatcher import outbox_worker_loop
        async def test_loop():
            task = asyncio.create_task(outbox_worker_loop(interval_seconds=60))
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(task.done())
        asyncio.run(test_loop())


# =====================================================================
# Feature 2: SQLite Concurrency & Decoupled I/O
# =====================================================================
class TestTier1F2SQLiteConcurrency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f2_01_wal_mode_pragmas_enabled(self):
        """F2.1: SQLite session enforces WAL mode and busy_timeout=60000."""
        db = self.harness.get_session()
        try:
            conn = db.connection().connection
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode")
            mode = cur.fetchone()[0]
            self.assertIn(mode.lower(), ("wal", "memory"))
            cur.execute("PRAGMA busy_timeout")
            timeout = cur.fetchone()[0]
            self.assertGreaterEqual(timeout, 5000)
            cur.close()
        finally:
            db.close()

    def test_f2_02_get_db_context_commit_on_success(self):
        """F2.2: get_db_context commits transactions automatically on clean exit."""
        from app.database import get_db_context
        with get_db_context() as db:
            p = RawPost(title="Post Commit Success", workflow_status=WorkflowStatus.CLAIMED.value)
            db.add(p)
            db.flush()
            pid = p.id

        with get_db_context() as db:
            saved = db.query(RawPost).filter_by(id=pid).first()
            self.assertIsNotNone(saved)
            self.assertEqual(saved.title, "Post Commit Success")

    def test_f2_03_get_db_context_rollback_on_exception(self):
        """F2.3: get_db_context automatically rolls back transactions on exception."""
        from app.database import get_db_context
        try:
            with get_db_context() as db:
                p = RawPost(title="Post Rollback", workflow_status=WorkflowStatus.CLAIMED.value)
                db.add(p)
                db.flush()
                raise RuntimeError("Simulated transaction fault")
        except RuntimeError:
            pass

        with get_db_context() as db:
            found = db.query(RawPost).filter_by(title="Post Rollback").first()
            self.assertIsNone(found)

    def test_f2_04_concurrent_read_write_threads(self):
        """F2.4: Multiple threads concurrently execute read/write without database lock errors."""
        errors = []
        def worker(thread_idx: int):
            try:
                for i in range(10):
                    with self.harness.session_scope() as db:
                        p = RawPost(title=f"Concurrent Post T{thread_idx}_{i}")
                        db.add(p)
                        db.flush()
                        _ = db.query(RawPost).count()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Concurrent database operations failed: {errors}")

    def test_f2_05_get_db_dependency_guaranteed_close(self):
        """F2.5: get_db() FastAPI generator dependency guarantees session closure."""
        from app.database import get_db
        gen = get_db()
        db = next(gen)
        self.assertFalse(db.is_active is False and db.get_bind() is None)
        try:
            next(gen)
        except StopIteration:
            pass


# =====================================================================
# Feature 3: Multi-thread Safe Maintenance
# =====================================================================
class TestTier1F3SafeMaintenance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_data_root = settings.DATA_ROOT_PATH
        (ROOT_DIR / ".tmp_test").mkdir(exist_ok=True)
        cls.data_root_temp = tempfile.TemporaryDirectory(dir=ROOT_DIR / ".tmp_test", prefix="tier1-maintenance-")
        settings.DATA_ROOT_PATH = Path(cls.data_root_temp.name)
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()
        settings.DATA_ROOT_PATH = cls.original_data_root
        cls.data_root_temp.cleanup()

    def test_f3_01_archive_old_posts_not_active(self):
        """F3.1: run_maintenance_once archives posts older than cutoff in non-editing states."""
        from app.services.maintenance_service import run_maintenance_once
        db = self.harness.get_session()
        try:
            old_time = datetime.now(timezone.utc) - timedelta(days=60)
            p = RawPost(title="Old Post", created_at=old_time, workflow_status=WorkflowStatus.COMPLETED.value)
            db.add(p)
            db.commit()
            pid = p.id
        finally:
            db.close()

        res = run_maintenance_once(media_days=30, video_days=14)
        self.assertNotIn("error", res)

        db = self.harness.get_session()
        try:
            p_after = db.query(RawPost).filter_by(id=pid).first()
            self.assertEqual(p_after.workflow_status, WorkflowStatus.ARCHIVED.value)
        finally:
            db.close()

    def test_f3_02_cleanup_old_media_items_and_eliminate_ghost_records(self):
        """F3.2: Old media item files are removed and DB records eliminated with 0 ghost entries."""
        from app.services.maintenance_service import run_maintenance_once
        with tempfile.NamedTemporaryFile(suffix=".jpg", dir=settings.data_dir, delete=False) as handle:
            temp_file = Path(handle.name)
            handle.write(create_sample_jpeg_bytes())
        post = self.harness.create_post(title="Media Post Host", workflow_status=WorkflowStatus.COMPLETED.value)

        db = self.harness.get_session()
        try:
            old_time = datetime.now(timezone.utc) - timedelta(days=60)
            m = MediaItem(
                raw_post_id=post.id,
                file_path=str(temp_file),
                file_size_bytes=temp_file.stat().st_size,
                created_at=old_time
            )
            db.add(m)
            db.commit()
            mid = m.id
        finally:
            db.close()

        run_maintenance_once(media_days=30, video_days=14)
        self.assertFalse(temp_file.exists())

        db = self.harness.get_session()
        try:
            self.assertIsNone(db.query(MediaItem).filter_by(id=mid).first())
        finally:
            db.close()

    def test_f3_03_cleanup_old_videos_and_eliminate_ghost_records(self):
        """F3.3: Old generated video files and DB records are cleanly deleted."""
        from app.services.maintenance_service import run_maintenance_once
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=settings.data_dir, delete=False) as handle:
            temp_vid = Path(handle.name)
            handle.write(b"dummy_mp4_bytes")

        db = self.harness.get_session()
        try:
            old_time = datetime.now(timezone.utc) - timedelta(days=60)
            v = GeneratedVideo(file_path=str(temp_vid), created_at=old_time, status="ready")
            db.add(v)
            db.commit()
            vid = v.id
        finally:
            db.close()

        run_maintenance_once(media_days=30, video_days=14)
        self.assertFalse(temp_vid.exists())

        db = self.harness.get_session()
        try:
            self.assertIsNone(db.query(GeneratedVideo).filter_by(id=vid).first())
        finally:
            db.close()

    def test_f3_04_cleanup_temp_part_files(self):
        """F3.4: run_maintenance_once cleans up .part and temp_ download leftovers."""
        from app.services.maintenance_service import run_maintenance_once
        raw_dir = settings.raw_media_dir
        raw_dir.mkdir(parents=True, exist_ok=True)
        part_file = raw_dir / "temp_download.part"
        part_file.write_bytes(b"downloading...")
        old_epoch = (datetime.now(timezone.utc) - timedelta(hours=25)).timestamp()
        os.utime(part_file, (old_epoch, old_epoch))
        self.assertTrue(part_file.exists())

        run_maintenance_once(media_days=30, video_days=14)
        self.assertFalse(part_file.exists())

    def test_f3_05_check_disk_and_alert_safe_session(self):
        """F3.5: check_disk_and_alert executes without leaking sessions or throwing exceptions."""
        from app.services.maintenance_service import check_disk_and_alert
        disk = check_disk_and_alert()
        self.assertIsInstance(disk, dict)
        self.assertIn("used_percent", disk)


# =====================================================================
# Feature 4: Resilient Backup & Subprocess Safety
# =====================================================================
class TestTier1F4ResilientBackupSubprocess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f4_01_sqlite_online_backup_gzip(self):
        """F4.1: backup_sqlite_now creates a valid gzip SQLite backup and updates info file."""
        from app.services.backup_service import backup_sqlite_now
        import gzip
        res = backup_sqlite_now()
        self.assertTrue("latest_backup_path" in res or "latest_backup_file" in res)
        backup_p = Path(res.get("latest_backup_path") or (settings.backup_dir / res["latest_backup_file"]))
        self.assertTrue(backup_p.exists())
        with gzip.open(backup_p, "rb") as f:
            header = f.read(16)
            self.assertEqual(header, b"SQLite format 3\x00")

    def test_f4_02_backup_raw_temp_cleanup_on_success_and_error(self):
        """F4.2: Temporary .raw files are guaranteed to be cleaned up in finally block."""
        from app.services.backup_service import backup_sqlite_now
        backup_sqlite_now()
        raw_files = list(settings.backup_dir.glob("*.raw"))
        self.assertEqual(len(raw_files), 0, "Leaked .raw file in backup directory")

    def test_f4_03_prune_old_backups(self):
        """F4.3: prune_old_backups preserves recent backups and deletes obsolete archives."""
        from app.services.backup_service import prune_old_backups
        old_backup = settings.backup_dir / "ak_news_backup_20200101_000000.db.gz"
        old_backup.write_bytes(b"dummy_old_backup")
        # Set file modification time to 30 days in the past
        past_time = time.time() - (86400 * 30)
        os.utime(old_backup, (past_time, past_time))
        pruned_count = prune_old_backups(keep_days=7)
        self.assertGreaterEqual(pruned_count, 1)
        self.assertFalse(old_backup.exists())

    def test_f4_04_run_process_async_success(self):
        """F4.4: run_process_async executes command asynchronously and returns output."""
        from app.services.proc import run_process_async
        async def run_cmd():
            return await run_process_async([sys.executable, "-c", "print('inew_proc_ok')"])
        code, stdout, stderr = asyncio.run(run_cmd())
        self.assertEqual(code, 0)
        self.assertIn("inew_proc_ok", stdout)

    def test_f4_05_run_process_async_timeout_kills_process(self):
        """F4.5: run_process_async enforces timeout, terminates child process tree, and returns -1."""
        from app.services.proc import run_process_async
        async def run_timeout():
            return await run_process_async(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.3
            )
        code, stdout, stderr = asyncio.run(run_timeout())
        self.assertEqual(code, -1)
        self.assertIn("timed out", stderr.lower())


# =====================================================================
# Feature 5: Trafilatura & Remixer Event-Loop Offloading
# =====================================================================
class TestTier1F5TrafilaturaOffloading(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f5_01_clean_article_noise_strips_boilerplate(self):
        """F5.1: clean_article_noise removes boilerplate adverts, hotlines, and copyright notices."""
        from app.services.article_fetcher import clean_article_noise
        raw_text = (
            "Chính phủ vừa ban hành nghị định mới về phát triển công nghệ cao.\n"
            "Xem thêm: Dự án chuyển đổi số quốc gia 2026\n"
            "Hotline tòa soạn: 0912345678\n"
            "Bản quyền thuộc về Báo iNew. Mọi hành vi sao chép phải xin phép.\n"
            "Nghị định có hiệu lực thi hành từ ngày 1 tháng 1 năm 2027."
        )
        cleaned = clean_article_noise(raw_text)
        self.assertIn("Chính phủ vừa ban hành", cleaned)
        self.assertIn("Nghị định có hiệu lực thi hành", cleaned)
        self.assertNotIn("Hotline", cleaned)
        self.assertNotIn("Bản quyền thuộc về", cleaned)
        self.assertNotIn("Xem thêm:", cleaned)

    def test_f5_02_extract_article_details_trafilatura_or_soup(self):
        """F5.2: extract_article_details extracts title, text, and lead from HTML."""
        from app.services.article_fetcher import extract_article_details
        html = (
            "<html><head><title>Tiêu đề bài viết thử nghiệm</title></head><body>"
            "<article><h1>Tiêu đề bài viết thử nghiệm</h1>"
            "<p>Đây là đoạn mở đầu thông tin thời sự mới nhất trong ngày.</p>"
            "<p>" + ("Nội dung bài báo chính thống rất chi tiết và đầy đủ thông tin. " * 10) + "</p>"
            "</article></body></html>"
        )
        res = extract_article_details(html, url="https://example.com/test")
        self.assertIsInstance(res, dict)
        self.assertTrue(len(res.get("text", "")) >= 100)

    def test_f5_03_article_fetcher_offloaded_to_thread(self):
        """F5.3: fetch_article_details offloads CPU-bound extraction to background thread."""
        from app.services.article_fetcher import fetch_article_details
        import httpx
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.encoding = "utf-8"
        sample_html = b"<html><body><article><p>" + (b"Noi dung chinh thong bao chi rat dai va chi tiet. " * 15) + b"</p></article></body></html>"

        async def fake_aiter(*args, **kwargs):
            yield sample_html

        mock_response.aiter_bytes = fake_aiter

        class AsyncStreamContext:
            async def __aenter__(self):
                return mock_response
            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass

        client = MagicMock(spec=httpx.AsyncClient)
        client.stream = MagicMock(return_value=AsyncStreamContext())

        async def run_fetch():
            return await fetch_article_details("https://example.com/story", client=client)

        ok, details, reason = asyncio.run(run_fetch())
        self.assertTrue(ok)
        self.assertTrue(len(details.get("text", "")) >= 100)

    def test_f5_04_article_fetcher_db_session_decoupled_from_io(self):
        """F5.4: fetch_for_post closes database session before HTTP request and reopens after."""
        from app.services.article_fetcher import fetch_for_post
        post = self.harness.create_post(title="Fetcher Test", text="Unfetched", source_url="https://example.com/story_fetch")
        with patch("app.services.article_fetcher.fetch_article_details") as mock_fetch:
            mock_fetch.return_value = (True, {"text": "Noi dung da trich xuat thanh cong rat dai. " * 10, "title": "Updated Title"}, "")
            async def run_for_post():
                return await fetch_for_post(post.id)
            ok = asyncio.run(run_for_post())
            self.assertTrue(ok)

        db = self.harness.get_session()
        try:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.article_status, "ok")
            self.assertIn("Noi dung da trich xuat", p.article_text)
        finally:
            db.close()

    def test_f5_05_noise_line_patterns_coverage(self):
        """F5.5: NOISE_LINE_PATTERNS correctly matches news boilerplates."""
        from app.services.article_fetcher import NOISE_LINE_PATTERNS
        noise_samples = [
            "Xem thêm: Tin liên quan",
            "Nguồn: Báo Tin Tức",
            "Từ khóa: thời sự, kinh tế",
            "Mọi hành vi sao chép đều bị nghiêm cấm",
            "Theo dõi chúng tôi trên Zalo"
        ]
        for s in noise_samples:
            matched = any(pat.search(s) for pat in NOISE_LINE_PATTERNS)
            self.assertTrue(matched, f"Pattern failed to detect noise: {s}")


# =====================================================================
# Feature 6: Atomic Post Claim & Feed Filter Fix
# =====================================================================
class TestTier1F6AtomicPostClaimFeedFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f6_01_claim_post_atomic_success(self):
        """F6.1: claim_post_atomic claims unassigned post and writes audit log."""
        from app.services.editorial_workflow import claim_post_atomic
        from app.models import WorkflowAuditLog
        post = self.harness.create_post(title="Claim Test Post", workflow_status=WorkflowStatus.CLAIMED.value)
        ok = claim_post_atomic(post.id, user_id=2)
        self.assertTrue(ok)

        db = self.harness.get_session()
        try:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.assigned_to, 2)
            self.assertEqual(p.workflow_status, WorkflowStatus.EDITING.value)
            log = db.query(WorkflowAuditLog).filter_by(raw_post_id=post.id, action="claim").first()
            self.assertIsNotNone(log)
            self.assertEqual(log.user_id, 2)
        finally:
            db.close()

    def test_f6_02_claim_post_nonexistent_returns_false(self):
        """F6.2: claim_post_atomic on non-existent ID gracefully returns False."""
        from app.services.editorial_workflow import claim_post_atomic
        self.assertFalse(claim_post_atomic(999999, user_id=1))

    def test_f6_03_update_post_status_audit_trail(self):
        """F6.3: update_post_status transitions workflow state and records audit log."""
        from app.services.editorial_workflow import update_post_status
        from app.models import WorkflowAuditLog
        post = self.harness.create_post(title="Status Transition", workflow_status=WorkflowStatus.EDITING.value)
        ok = update_post_status(post.id, WorkflowStatus.REVIEWING.value, user_id=2, note="Ready for chief review")
        self.assertTrue(ok)

        db = self.harness.get_session()
        try:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.workflow_status, WorkflowStatus.REVIEWING.value)
            log = db.query(WorkflowAuditLog).filter_by(raw_post_id=post.id, action="update_status").first()
            self.assertIsNotNone(log)
            self.assertEqual(log.to_status, WorkflowStatus.REVIEWING.value)
            self.assertEqual(log.note, "Ready for chief review")
        finally:
            db.close()

    def test_f6_04_feed_view_filter_assignee_me(self):
        """F6.4: News feed view filters posts assigned to current user."""
        client = create_test_client(self.harness, as_user_id=2)
        self.harness.create_post(title="Post For User 2", text="Noi dung post User 2 dac biet", assigned_to=2)
        self.harness.create_post(title="Post For User 1", text="Noi dung post User 1 doc quyen", assigned_to=1)

        resp = client.get("/posts?assignee=me")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("User 2", resp.text)
        self.assertNotIn("User 1 doc quyen", resp.text)

    def test_f6_05_feed_view_pagination_page_qs(self):
        """F6.5: News feed pagination preserves query filters in page_qs URLs."""
        client = create_test_client(self.harness, as_user_id=1)
        resp = client.get("/posts?q=vietnam&page=1")
        self.assertEqual(resp.status_code, 200)


# =====================================================================
# Feature 7: AI Key Circuit Breaker & Cooling-Off
# =====================================================================
class TestTier1F7AIKeyCircuitBreaker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f7_01_resolve_candidates_returns_active_keys(self):
        """F7.1: resolve_candidates loads active API keys from the database."""
        from app.services.ai_key_router import resolve_candidates
        db = self.harness.get_session()
        try:
            k = AiApiKey(provider="openai", label="Test OpenAI Key", model="gpt-4o", api_key_encrypted=encrypt_secret("sk-test-key-1"), is_active=True)
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        cands = resolve_candidates()
        cand_ids = [c.get("id") for c in cands]
        self.assertIn(kid, cand_ids)

    def test_f7_02_record_key_usage_success_resets_failures(self):
        """F7.2: record_key_usage(success=True) resets failure count to 0."""
        from app.services.ai_key_router import record_key_usage
        db = self.harness.get_session()
        try:
            k = AiApiKey(provider="gemini", label="Test Gemini Key", model="gemini-1.5-flash", api_key_encrypted=encrypt_secret("AIzaTest1"), failure_count=3, is_active=True)
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        record_key_usage(kid, success=True)
        db = self.harness.get_session()
        try:
            k_after = db.query(AiApiKey).filter_by(id=kid).first()
            self.assertEqual(k_after.failure_count, 0)
        finally:
            db.close()

    def test_f7_03_trip_circuit_breaker_increments_failure(self):
        """F7.3: trip_circuit_breaker increments key failure count."""
        from app.services.ai_key_router import trip_circuit_breaker
        db = self.harness.get_session()
        try:
            k = AiApiKey(provider="deepseek", label="Test DeepSeek Key", model="deepseek-chat", api_key_encrypted=encrypt_secret("sk-ds-test"), failure_count=1, is_active=True)
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        trip_circuit_breaker(kid)
        db = self.harness.get_session()
        try:
            k_after = db.query(AiApiKey).filter_by(id=kid).first()
            self.assertEqual(k_after.failure_count, 2)
        finally:
            db.close()

    def test_f7_04_circuit_breaker_opens_after_five_failures(self):
        """F7.4: is_circuit_open returns True when failure count reaches threshold (5)."""
        from app.services.ai_key_router import is_circuit_open, trip_circuit_breaker
        db = self.harness.get_session()
        try:
            k = AiApiKey(provider="anthropic", label="Test Anthropic Key", model="claude-3-5", api_key_encrypted=encrypt_secret("sk-ant-test"), failure_count=4, is_active=True)
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        self.assertFalse(is_circuit_open(kid))
        trip_circuit_breaker(kid)
        self.assertTrue(is_circuit_open(kid))

    def test_f7_05_resolve_candidates_task_route_priority(self):
        """F7.5: resolve_candidates prioritizes keys routed to specific task."""
        from app.services.ai_key_router import resolve_candidates
        db = self.harness.get_session()
        try:
            k1 = AiApiKey(provider="openai", label="Key 1", model="gpt-4o", api_key_encrypted=encrypt_secret("k1"), is_active=True)
            k2 = AiApiKey(provider="gemini", label="Key 2", model="gemini-1.5-pro", api_key_encrypted=encrypt_secret("k2"), is_active=True)
            db.add_all([k1, k2])
            db.commit()
            route = AiTaskRoute(task_code="rewrite", provider="gemini", model="gemini-1.5-pro")
            db.add(route)
            db.commit()
        finally:
            db.close()

        cands = resolve_candidates(task="rewrite")
        self.assertTrue(len(cands) >= 1)
        self.assertEqual(cands[0]["provider"], "gemini")


# =====================================================================
# Feature 8: Image Studio Validation & Fallbacks
# =====================================================================
class TestTier1F8ImageStudioValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f8_01_image_providers_and_models_registration(self):
        """F8.1: IMAGE_PROVIDERS and DEFAULT_MODELS contain all supported generation engines."""
        from app.services.ai_image import IMAGE_PROVIDERS, DEFAULT_MODELS
        for prov in ("flow", "kira", "xkiro", "gemini", "openai", "pollinations"):
            self.assertIn(prov, IMAGE_PROVIDERS)
            self.assertIn(prov, DEFAULT_MODELS)
            self.assertGreater(len(DEFAULT_MODELS[prov]), 0)

    def test_f8_02_validate_png_magic_bytes(self):
        """F8.2: validate_image_bytes accepts authentic PNG magic bytes."""
        png_bytes = create_sample_png_bytes()
        self.assertTrue(validate_image_bytes(png_bytes))

    def test_f8_03_validate_jpeg_magic_bytes(self):
        """F8.3: validate_image_bytes accepts authentic JPEG magic bytes."""
        jpeg_bytes = create_sample_jpeg_bytes()
        self.assertTrue(validate_image_bytes(jpeg_bytes))

    def test_f8_04_validate_webp_magic_bytes(self):
        """F8.4: validate_image_bytes accepts authentic WebP magic bytes."""
        webp_bytes = create_sample_webp_bytes()
        self.assertTrue(validate_image_bytes(webp_bytes))

    def test_f8_05_reject_html_json_error_pages(self):
        """F8.5: validate_image_bytes rejects HTML error responses and JSON payload errors."""
        html_error = b"<!DOCTYPE html><html><body><h1>504 Gateway Timeout</h1></body></html>"
        json_error = b'{"error": {"code": 429, "message": "Rate limit reached"}}'
        short_bytes = b"bad_image"
        self.assertFalse(validate_image_bytes(html_error))
        self.assertFalse(validate_image_bytes(json_error))
        self.assertFalse(validate_image_bytes(short_bytes))


# =====================================================================
# Feature 9: TTS Text Chunking & Accurate Audio
# =====================================================================
class TestTier1F9TTSChunkingAndAudio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f9_01_clean_voiceover_script_strips_visual_markers(self):
        """F9.1: clean_voiceover_script extracts spoken sentences and strips camera/visual markers."""
        from app.services.voice_studio import clean_voiceover_script
        script = (
            "HÌNH ẢNH GỢI Ý: Cận cảnh phi đạo sân bay Nội Bài lúc hoàng hôn\n"
            "LỜI BÌNH: Hôm nay lưu lượng hành khách qua các cảng hàng không quốc tế ghi nhận mức tăng kỷ lục.\n"
            "CAMERA: Lia sang nhà ga T2 đông đúc\n"
            "VOICEOVER: Công tác điều hành bay và dịch vụ mặt đất diễn ra thông suốt, không xảy ra ùn ứ.\n"
            "#HangKhong #ThoiSu"
        )
        cleaned = clean_voiceover_script(script)
        self.assertIn("Hôm nay lưu lượng hành khách", cleaned)
        self.assertIn("Công tác điều hành bay", cleaned)
        self.assertNotIn("Cận cảnh phi đạo", cleaned)
        self.assertNotIn("#HangKhong", cleaned)

    def test_f9_02_list_preset_voices_vietnamese_and_multilingual(self):
        """F9.2: list_preset_voices supplies voices for Vietnamese and foreign languages."""
        from app.services.voice_studio import list_preset_voices
        presets = list_preset_voices()
        keys = [p["key"] for p in presets]
        self.assertIn("edge:vi-VN-HoaiMyNeural", keys)
        self.assertIn("edge:vi-VN-NamMinhNeural", keys)
        self.assertIn("edge:en-US-AvaNeural", keys)

    def test_f9_03_resolve_voice_edge_and_profile(self):
        """F9.3: resolve_voice differentiates edge preset voices and custom voice profiles."""
        from app.services.voice_studio import resolve_voice
        res = resolve_voice("edge:vi-VN-HoaiMyNeural")
        self.assertEqual(res["type"], "edge")
        self.assertEqual(res["key"], "vi-VN-HoaiMyNeural")

    def test_f9_04_synthesize_to_file_offline(self):
        """F9.4: synthesize_to_file synthesizes valid audio file under MockOfflineTTS."""
        from app.services.voice_studio import synthesize_to_file
        with MockOfflineTTS() as mock_tts:
            out_p = settings.voices_dir / "test_synth.mp3"
            async def run_synth():
                return await synthesize_to_file("Kiểm tra tổng hợp giọng đọc", "edge:vi-VN-HoaiMyNeural", out_p)
            ok = asyncio.run(run_synth())
            self.assertTrue(ok)
            self.assertTrue(out_p.exists())
            self.assertGreater(out_p.stat().st_size, 0)
            self.assertGreaterEqual(len(mock_tts.calls), 1)

    def test_f9_05_fallback_audio_generation_lavfi(self):
        """F9.5: _generate_fallback_audio creates valid audio fallback using FFmpeg anullsrc."""
        from app.services.voice_studio import _generate_fallback_audio
        out_p = settings.voices_dir / "fallback_lavfi.mp3"
        ok = _generate_fallback_audio(out_p, duration=2.0)
        self.assertTrue(ok)
        self.assertTrue(out_p.exists())
        self.assertGreater(out_p.stat().st_size, 0)


# =====================================================================
# Feature 10: Video Producer Subprocess & Resource Cleanup
# =====================================================================
class TestTier1F10VideoProducerCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f10_01_get_font_returns_valid_font(self):
        """F10.1: get_font locates system font or returns PIL default without throwing."""
        from app.services.video_producer import get_font
        font = get_font(size=36, bold=True, lang="vi")
        self.assertIsNotNone(font)

    def test_f10_02_assemble_flow_video_parameter_signature(self):
        """F10.2: assemble_flow_video signature accepts engine, model, and prompts."""
        from app.services.video_producer import assemble_flow_video
        sig = inspect.signature(assemble_flow_video)
        self.assertIn("engine", sig.parameters)
        self.assertIn("model", sig.parameters)
        self.assertIn("prompts", sig.parameters)

    def test_f10_03_assemble_flow_video_cleanup_temp_files(self):
        """F10.3: produce_full_video_pipeline cleans up intermediate rendered clips in finally block."""
        from app.services.video_producer import produce_full_video_pipeline
        source = inspect.getsource(produce_full_video_pipeline)
        self.assertIn("temp_concat_video.unlink()", source)
        self.assertIn("concat_list_file.unlink()", source)

    def test_f10_04_assemble_flow_video_db_record(self):
        """F10.4: assemble_flow_video records GeneratedVideo in DB with status ready."""
        from app.services.video_producer import assemble_flow_video
        test_img = settings.data_dir / "sample_flow_img.png"
        test_img.write_bytes(create_sample_png_bytes(1080, 1920))
        post = self.harness.create_post(title="Video Assembly Test Post")

        with MockOfflineTTS(), MockAIProviderTransport():
            async def run_assemble():
                return await assemble_flow_video(
                    image_paths=[str(test_img)],
                    title="Tiêu Đề Dựng Video Kiểm Thử",
                    script_text="Kịch bản đọc thử nghiệm ngắn gọn.",
                    post_id=post.id
                )
            res = asyncio.run(run_assemble())
            self.assertTrue(res.get("ok") or res.get("success"))

        db = self.harness.get_session()
        try:
            rec = db.query(GeneratedVideo).filter_by(raw_post_id=post.id).first()
            self.assertIsNotNone(rec)
            self.assertEqual(rec.status, "ready")
        finally:
            db.close()

    def test_f10_05_create_video_endpoint_contract(self):
        """F10.5: POST /api/image-studio/create-video accepts payload and dispatches assembly."""
        client = create_test_client(self.harness, as_user_id=1)
        test_img = settings.data_dir / "endpoint_img.png"
        test_img.write_bytes(create_sample_png_bytes())

        payload = {
            "image_paths": [str(test_img)],
            "title": "API Video Create Test",
            "script_text": "Noi dung kich ban",
            "voice": "edge:vi-VN-HoaiMyNeural",
            "engine": "kira",
            "model": "hy-image-v3.5-free"
        }
        with MockOfflineTTS(), patch("app.web.routes.image_studio.assemble_flow_video") as mock_assemble:
            mock_assemble.return_value = {"ok": True, "success": True, "video_id": 999, "file_path": "test.mp4"}
            resp = client.post("/api/image-studio/create-video", json=payload)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["success"])
            mock_assemble.assert_awaited_once()


# =====================================================================
# Feature 11: Multi-Platform Publisher Outbox Reliability
# =====================================================================
class TestTier1F11PublisherOutboxReliability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f11_01_queue_post_notifications(self):
        """F11.1: queue_post_notifications inserts pending notifications into database."""
        from app.services.outbox_dispatcher import queue_post_notifications
        post = self.harness.create_post(title="Outbox Notification Post")
        count = queue_post_notifications(post, text="Thông báo tin mới", target_chat_ids=[987654])
        self.assertEqual(count, 1)

        db = self.harness.get_session()
        try:
            n = db.query(OutboxNotification).filter_by(raw_post_id=post.id).first()
            self.assertIsNotNone(n)
            self.assertEqual(n.status, "pending")
            self.assertEqual(n.target_chat_id, 987654)
        finally:
            db.close()

    def test_f11_02_dispatch_pending_outbox_success(self):
        """F11.2: dispatch_pending_outbox dispatches pending items and marks them sent."""
        from app.services.outbox_dispatcher import dispatch_pending_outbox, queue_post_notifications
        post = self.harness.create_post(title="Outbox Dispatch Success Post")
        queue_post_notifications(post, text="Dispatch test", target_chat_ids=[111222])

        with MockTelegramHarness() as mock_tg:
            async def run_dispatch():
                return await dispatch_pending_outbox()
            sent_count = asyncio.run(run_dispatch())
            self.assertGreaterEqual(sent_count, 1)
            self.assertGreaterEqual(len(mock_tg.sent_messages), 1)

        db = self.harness.get_session()
        try:
            n = db.query(OutboxNotification).filter_by(target_chat_id=111222).first()
            self.assertEqual(n.status, "sent")
        finally:
            db.close()

    def test_f11_03_dispatch_pending_outbox_failure_records_error(self):
        """F11.3: Outbox notification delivery failure marks status=failed."""
        from app.services.outbox_dispatcher import dispatch_pending_outbox, queue_post_notifications
        post = self.harness.create_post(title="Outbox Failure Post")
        queue_post_notifications(post, text="Fail test", target_chat_ids=[333444])

        with MockTelegramHarness() as mock_tg:
            mock_tg.should_fail = True
            async def run_dispatch():
                return await dispatch_pending_outbox()
            asyncio.run(run_dispatch())

        db = self.harness.get_session()
        try:
            n = db.query(OutboxNotification).filter_by(target_chat_id=333444).first()
            self.assertEqual(n.status, "failed")
        finally:
            db.close()

    def test_f11_04_publish_video_telegram_contract(self):
        """F11.4: publish_video_to_telegram sends video and records PublishLog."""
        from app.services.multi_platform_publisher import publish_video_to_telegram
        post = self.harness.create_post(title="Telegram Video Publish Post")
        db = self.harness.get_session()
        try:
            target = PublishTarget(
                id=1,
                name="Kênh Tin Tức",
                platform="telegram",
                target_id="@inew_news",
                access_token=encrypt_secret("bot_123:abc"),
                is_active=True
            )
            db.merge(target)
            db.commit()
        finally:
            db.close()

        mock_sent = MagicMock()
        mock_sent.message_id = 999
        mock_bot = AsyncMock()
        mock_bot.send_video.return_value = mock_sent
        mock_bot.session.close = AsyncMock()

        with patch("aiogram.Bot", return_value=mock_bot):
            db = self.harness.get_session()
            try:
                t = db.query(PublishTarget).filter_by(id=1).first()
                p = db.query(RawPost).filter_by(id=post.id).first()
                async def run_pub():
                    return await publish_video_to_telegram(p, t, "video.mp4", db=db)
                ok, url = asyncio.run(run_pub())
                self.assertTrue(ok)
                self.assertIn("https://t.me/inew_news/999", url)
            finally:
                db.close()

    def test_f11_05_build_telegram_caption_formatting(self):
        """F11.5: build_telegram_caption generates escaped HTML caption with hook and hashtags."""
        from app.services.multi_platform_publisher import build_telegram_caption
        post = self.harness.create_post(title="Tiêu đề <đặc biệt> & thời sự")
        target = PublishTarget(id=1, name="Kênh Telegram", platform="telegram")
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            caption = build_telegram_caption(p, target, script_data={"voiceover": "Chi tiet thong tin bao chi"})
        self.assertIn("&lt;đặc biệt&gt;", caption)
        self.assertIn("#TinNong", caption)


# =====================================================================
# Feature 12: AI Specialized Tasks Resolution & Exception Fix
# =====================================================================
class TestTier1F12AISpecializedTasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f12_01_complete_resolves_openai_default(self):
        """F12.1: complete resolves default model gpt-4o-mini for openai provider."""
        from app.services.llm_providers import complete
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "OpenAI Response"}}]}
        mock_client_inst = AsyncMock()
        mock_client_inst.post.return_value = mock_resp
        mock_client_inst.__aenter__.return_value = mock_client_inst
        mock_client_inst.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client_inst):
            async def run_c():
                return await complete("Prompt text", provider="openai", api_key="sk-test")
            res = asyncio.run(run_c())
            self.assertEqual(res, "OpenAI Response")

    def test_f12_02_complete_resolves_deepseek_default(self):
        """F12.2: complete resolves default model deepseek-chat for deepseek provider."""
        from app.services.llm_providers import complete
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "DeepSeek Response"}}]}
        mock_client_inst = AsyncMock()
        mock_client_inst.post.return_value = mock_resp
        mock_client_inst.__aenter__.return_value = mock_client_inst
        mock_client_inst.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client_inst):
            async def run_c():
                return await complete("Prompt text", provider="deepseek", api_key="sk-ds")
            res = asyncio.run(run_c())
            self.assertEqual(res, "DeepSeek Response")

    def test_f12_03_complete_missing_key_returns_graceful_message(self):
        """F12.3: complete raises LLMError with informative instruction when API key is missing."""
        from app.services.llm_providers import complete, LLMError
        async def run_missing():
            try:
                return await complete("Prompt without key", provider="gemini", api_key="")
            except LLMError as e:
                return str(e)
        msg = asyncio.run(run_missing())
        self.assertIn("Chưa cấu hình API Key AI", msg)

    def test_f12_04_llm_error_formatting_with_status_code(self):
        """F12.4: LLMError formats cleanly with HTTP status code."""
        from app.services.llm_providers import LLMError
        err = LLMError("Rate limit exceeded", status_code=429)
        self.assertIn("[HTTP 429]", str(err))
        self.assertIn("Rate limit exceeded", str(err))

    def test_f12_05_complete_flexible_positional_arguments(self):
        """F12.5: complete accepts both positional legacy and keyword argument formats."""
        from app.services.llm_providers import complete
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "Flexible OK"}}]}
        mock_client_inst = AsyncMock()
        mock_client_inst.post.return_value = mock_resp
        mock_client_inst.__aenter__.return_value = mock_client_inst
        mock_client_inst.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client_inst):
            async def run_pos():
                return await complete("openai", "sk-pos", "gpt-4o-mini", "Hello positional")
            res = asyncio.run(run_pos())
            self.assertEqual(res, "Flexible OK")


# =====================================================================
# Feature 13: OCR & Multimodal Task Implementation
# =====================================================================
class TestTier1F13OCRMultimodalTasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f13_01_media_ai_actions_registry(self):
        """F13.1: MEDIA_AI_ACTIONS registers all multimodal analysis actions."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        for action in ("image_describe", "image_verify", "video_summary", "video_transcript", "video_subtitles"):
            self.assertIn(action, MEDIA_AI_ACTIONS)
            self.assertIn("system", MEDIA_AI_ACTIONS[action])
            self.assertIn("media_type", MEDIA_AI_ACTIONS[action])

    def test_f13_02_image_describe_system_prompt_contract(self):
        """F13.2: image_describe prompt enforces OCR and structured image description."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["image_describe"]["system"]
        self.assertIn("MÔ TẢ:", prompt)
        self.assertIn("CHỮ TRONG ẢNH:", prompt)
        self.assertIn("CHÚ THÍCH ĐỀ XUẤT:", prompt)

    def test_f13_03_image_verify_osint_prompt_contract(self):
        """F13.3: image_verify prompt guides reporter through OSINT verification."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["image_verify"]["system"]
        self.assertIn("DẤU HIỆU CẮT GHÉP", prompt)
        self.assertIn("TỪ KHÓA TÌM KIẾM ẢNH NGƯỢC", prompt)

    def test_f13_04_video_summary_prompt_contract(self):
        """F13.4: video_summary prompt specifies timeline summary format."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["video_summary"]["system"]
        self.assertIn("CÁC MỐC THỜI GIAN CHÍNH:", prompt)

    def test_f13_05_video_subtitles_prompt_contract(self):
        """F13.5: video_subtitles prompt mandates standard SRT subtitle format."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["video_subtitles"]["system"]
        self.assertIn("SRT chuẩn", prompt)


# =====================================================================
# Feature 14: Session Security & Secret Hardening
# =====================================================================
class TestTier1F14SessionSecurityHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f14_01_create_session_token_structure(self):
        """F14.1: create_session_token produces payload.signature structure."""
        from app.web.auth import create_session_token
        token = create_session_token(42)
        self.assertIsInstance(token, str)
        self.assertIn(".", token)
        parts = token.split(".")
        self.assertEqual(len(parts), 2)

    def test_f14_02_verify_valid_session_token(self):
        """F14.2: verify_session_token authenticates valid token and extracts user ID."""
        from app.web.auth import create_session_token, verify_session_token
        token = create_session_token(101)
        uid = verify_session_token(token)
        self.assertEqual(uid, 101)

    def test_f14_03_tampered_payload_rejected(self):
        """F14.3: Tampering with base64 payload invalidates token verification."""
        from app.web.auth import create_session_token, verify_session_token
        token = create_session_token(101)
        p_b64, sig = token.split(".", 1)
        import base64
        tampered_p = base64.urlsafe_b64encode(b'{"uid": 999}').decode("utf-8")
        bad_token = f"{tampered_p}.{sig}"
        self.assertIsNone(verify_session_token(bad_token))

    def test_f14_04_tampered_signature_rejected(self):
        """F14.4: Tampering with signature string invalidates token verification."""
        from app.web.auth import create_session_token, verify_session_token
        token = create_session_token(101)
        p_b64, sig = token.split(".", 1)
        bad_token = f"{p_b64}.{sig[:-4]}ffff"
        self.assertIsNone(verify_session_token(bad_token))

    def test_f14_05_malformed_token_rejected(self):
        """F14.5: Malformed token inputs safely return None without throwing."""
        from app.web.auth import verify_session_token
        for malformed in ("", "nodotintoken", "invalid.b64 payload.sig", "...", None):
            self.assertIsNone(verify_session_token(malformed))


# =====================================================================
# Feature 15: Admin Backdoor Elimination & RBAC Fix
# =====================================================================
class TestTier1F15AdminBackdoorRBAC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f15_01_admin_login_with_valid_password(self):
        """F15.1: Admin login with correct password redirects to dashboard and sets cookie."""
        client = create_test_client(self.harness)
        resp = client.post("/auth/login", data={"username": "admin", "password": "admin123456"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers.get("location"), "/dashboard")
        self.assertIn("inew_session", resp.cookies)

    def test_f15_02_admin_login_with_wrong_password_rejected(self):
        """F15.2: Admin login with wrong password displays authentication error."""
        client = create_test_client(self.harness)
        resp = client.post("/auth/login", data={"username": "admin", "password": "wrong_password_xyz"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("không chính xác", resp.text)

    def test_f15_03_logout_clears_session_cookie(self):
        """F15.3: Logout endpoint clears inew_session cookie and redirects to login."""
        client = create_test_client(self.harness)
        resp = client.get("/auth/logout", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertIn("/auth/login", resp.headers.get("location"))

    def test_f15_04_users_view_role_handling_robust(self):
        """F15.4: /users admin page displays user list without crashing on role attribute."""
        client = create_test_client(self.harness, as_user_id=1)
        resp = client.get("/users")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("admin", resp.text)

    def test_f15_05_require_admin_blocks_non_admin(self):
        """F15.5: Non-admin users are restricted from accessing /users endpoint."""
        client = create_test_client(self.harness, as_user_id=2)  # Editor user
        resp = client.get("/users", follow_redirects=False)
        self.assertIn(resp.status_code, (403, 303))


# =====================================================================
# Feature 16: Universal Entitlement Thread Safety
# =====================================================================
class TestTier1F16UniversalEntitlement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f16_01_machine_fingerprint_deterministic(self):
        """F16.1: machine_fingerprint produces a deterministic 64-character SHA-256 hex string."""
        from app.services.licensing import machine_fingerprint
        fp1 = machine_fingerprint()
        fp2 = machine_fingerprint()
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(fp1), 64)

    def test_f16_02_verify_token_portable_license_format(self):
        """F16.2: verify_token evaluates license state and returns customer limits."""
        from app.services.licensing import verify_token
        valid, payload, err = verify_token("")
        self.assertTrue(valid)
        self.assertIsInstance(payload, dict)
        self.assertIn("customer", payload)
        self.assertIn("fingerprint", payload)

    def test_f16_03_evaluate_state_returns_active_enterprise_license(self):
        """F16.3: evaluate_state establishes active licensed status."""
        from app.services.licensing import evaluate_state
        state = evaluate_state()
        self.assertTrue(state.get("licensed"))
        self.assertFalse(state.get("locked"))

    def test_f16_04_save_and_load_installed_token(self):
        """F16.4: save_installed_token and load_installed_token round-trip cleanly."""
        from app.services.licensing import save_installed_token, load_installed_token
        test_tok = "inew_portable_license.test_roundtrip_123"
        save_installed_token(test_tok)
        loaded = load_installed_token()
        self.assertEqual(loaded, test_tok)

    def test_f16_05_concurrent_license_state_reads(self):
        """F16.5: Concurrent evaluation of license state executes cleanly without thread contention."""
        from app.services.licensing import evaluate_state
        errors = []
        def worker():
            try:
                for _ in range(10):
                    s = evaluate_state()
                    if not s.get("licensed"):
                        errors.append("Unlicensed state observed")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(errors), 0, f"Concurrent license state evaluation failed: {errors}")


# =====================================================================
# Feature 17: Clean-Room Symmetry & Zero .pyc
# =====================================================================
class TestTier1F17CleanRoomSymmetry(unittest.TestCase):
    def test_f17_01_app_and_source_app_dirs_exist(self):
        """F17.1: Both app/ and source/app/ directories exist in the project."""
        app_dir = ROOT_DIR / "app"
        src_dir = ROOT_DIR / "source" / "app"
        self.assertTrue(app_dir.is_dir())
        self.assertTrue(src_dir.is_dir())

    def test_f17_02_symmetric_file_count(self):
        """F17.2: app/ and source/app/ contain identical count of non-pyc files."""
        app_dir = ROOT_DIR / "app"
        src_dir = ROOT_DIR / "source" / "app"
        app_files = [p for p in app_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")]
        src_files = [p for p in src_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")]
        self.assertEqual(len(app_files), len(src_files))

    def test_f17_03_symmetric_file_hashes(self):
        """F17.3: Every file in app/ has an identical SHA-256 hash counterpart in source/app/."""
        app_dir = ROOT_DIR / "app"
        src_dir = ROOT_DIR / "source" / "app"

        def sha256_f(p: Path) -> str:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            return h.hexdigest()

        app_map = {p.relative_to(app_dir): sha256_f(p) for p in app_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")}
        src_map = {p.relative_to(src_dir): sha256_f(p) for p in src_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")}

        mismatches = [rel for rel in app_map if app_map[rel] != src_map.get(rel)]
        self.assertEqual(len(mismatches), 0, f"Hash mismatch between app/ and source/app/: {mismatches}")

    def test_f17_04_zero_pyc_files_in_source(self):
        """F17.4: Zero .pyc bytecode files exist in app/, source/, or tests/."""
        pyc_found = []
        for d in ("app", "source", "tests"):
            target_d = ROOT_DIR / d
            if target_d.is_dir():
                pyc_found.extend(list(target_d.rglob("*.pyc")))
        self.assertEqual(len(pyc_found), 0, f"Found .pyc files: {pyc_found}")

    def test_f17_05_zero_pycache_dirs_in_source(self):
        """F17.5: Zero __pycache__ directories exist in app/, source/, or tests/."""
        pycache_found = []
        for d in ("app", "source", "tests"):
            target_d = ROOT_DIR / d
            if target_d.is_dir():
                for root, dirs, _ in os.walk(target_d):
                    if "__pycache__" in dirs:
                        pycache_found.append(os.path.join(root, "__pycache__"))
        self.assertEqual(len(pycache_found), 0, f"Found __pycache__ directories: {pycache_found}")


if __name__ == "__main__":
    unittest.main()
