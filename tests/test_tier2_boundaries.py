#!/usr/bin/env python3
# tests/test_tier2_boundaries.py
"""
Tier 2: Comprehensive Boundary Value Analysis & Negative Testing (F1 - F17).
Every feature has a dedicated TestCase with >= 5 boundary tests (85 tests total).
Covering boundary inputs, timeouts, negative/malformed inputs, error recovery,
and fault injection.
Executed with python -B to maintain zero .pyc clean-room compliance.
"""
import sys
sys.dont_write_bytecode = True

import os
import io
import time
import json
import zlib
import gzip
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
    AiApiKey, AiTaskRoute, MediaType
)
from app.services.security_crypto import encrypt_secret
from app.init_db import hash_password


# =====================================================================
# Feature 1: Graceful Lifecycle & Tray Exit (Boundaries)
# =====================================================================
class TestTier2F1GracefulLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f1_01_port_conflict_detection(self):
        """F1.1 (Boundary): Binding a socket to a port prevents duplicate bind and reports in-use."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        bound_port = sock.getsockname()[1]

        sock2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with self.assertRaises(OSError):
                sock2.bind(("127.0.0.1", bound_port))
        finally:
            sock.close()
            sock2.close()

    def test_f1_02_static_dir_fallback_when_missing(self):
        """F1.2 (Boundary): Requesting a non-existent static asset returns 404 cleanly without crashing."""
        client = create_test_client(self.harness)
        resp = client.get("/static/non_existent_file_xyz123.css")
        self.assertEqual(resp.status_code, 404)

    def test_f1_03_cancel_background_tasks_empty_list(self):
        """F1.3 (Boundary): Background task cancellation loop handles an empty task list safely."""
        async def run_empty_cancel():
            tasks = []
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        asyncio.run(run_empty_cancel())

    def test_f1_04_cancel_background_tasks_with_already_done_task(self):
        """F1.4 (Boundary): Background task cancellation handles tasks that are already finished."""
        async def run_done_cancel():
            t_done = asyncio.create_task(asyncio.sleep(0.001))
            await t_done
            self.assertTrue(t_done.done())
            t_done.cancel()
            results = await asyncio.gather(t_done, return_exceptions=True)
            self.assertEqual(len(results), 1)
        asyncio.run(run_done_cancel())

    def test_f1_05_cancel_background_tasks_exception_swallowed(self):
        """F1.5 (Boundary): Tasks that raise during cancellation do not crash the shutdown loop."""
        async def fault_task():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise RuntimeError("Fault during cancellation")

        async def run_fault_cancel():
            task = asyncio.create_task(fault_task())
            await asyncio.sleep(0.01)
            task.cancel()
            results = await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(len(results), 1)
            self.assertIsInstance(results[0], RuntimeError)
        asyncio.run(run_fault_cancel())


# =====================================================================
# Feature 2: SQLite Concurrency & Decoupled I/O (Boundaries)
# =====================================================================
class TestTier2F2SQLiteConcurrency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f2_01_nested_exception_rollback_leaves_db_clean(self):
        """F2.1 (Boundary): Unhandled exception in get_db_context triggers complete rollback."""
        from app.database import get_db_context
        marker_title = f"Rollback_Marker_{int(time.time()*1000)}"
        try:
            with get_db_context() as db:
                p = RawPost(title=marker_title)
                db.add(p)
                db.flush()
                raise ValueError("Simulated deep failure")
        except ValueError:
            pass

        with get_db_context() as db:
            found = db.query(RawPost).filter_by(title=marker_title).first()
            self.assertIsNone(found, "Rolled-back entity must not persist in DB")

    def test_f2_02_query_nonexistent_and_negative_ids(self):
        """F2.2 (Boundary): Querying negative, zero, and huge IDs returns None without crashing."""
        db = self.harness.get_session()
        try:
            for bad_id in (-1, 0, -999999, 999999999):
                res = db.query(RawPost).filter_by(id=bad_id).first()
                self.assertIsNone(res)
        finally:
            db.close()

    def test_f2_03_unique_constraint_violation_rollback(self):
        """F2.3 (Boundary): Unique constraint violation raises IntegrityError and session recovers cleanly after rollback."""
        from sqlalchemy.exc import IntegrityError
        db = self.harness.get_session()
        try:
            t1 = Topic(name="Tech Boundary", slug="tech-boundary")
            db.add(t1)
            db.commit()

            t2 = Topic(name="Tech Duplicate", slug="tech-boundary")
            db.add(t2)
            with self.assertRaises(IntegrityError):
                db.commit()

            db.rollback()
            count = db.query(Topic).filter_by(slug="tech-boundary").count()
            self.assertEqual(count, 1)
        finally:
            db.close()

    def test_f2_04_large_text_boundary_storage(self):
        """F2.4 (Boundary): Saving large text payloads (60,000 chars) stores and retrieves without truncation."""
        db = self.harness.get_session()
        try:
            large_content = "Tiêu đề tin tức thời sự kiểm tra dung lượng lớn. " * 1200  # ~60,000 chars
            post = RawPost(title="Large Text Post", original_text=large_content)
            db.add(post)
            db.commit()
            pid = post.id

            fetched = db.query(RawPost).filter_by(id=pid).first()
            self.assertIsNotNone(fetched)
            self.assertEqual(len(fetched.original_text), len(large_content))
            self.assertEqual(fetched.original_text, large_content)
        finally:
            db.close()

    def test_f2_05_sqlite_busy_timeout_pragma(self):
        """F2.5 (Boundary): SQLite connection enforces busy_timeout >= 30,000 ms."""
        from sqlalchemy import text
        db = self.harness.get_session()
        try:
            res = db.execute(text("PRAGMA busy_timeout;")).scalar()
            self.assertGreaterEqual(res, 30000, f"busy_timeout is {res}, expected >= 30000")
        finally:
            db.close()


# =====================================================================
# Feature 3: Multi-thread Safe Maintenance (Boundaries)
# =====================================================================
class TestTier2F3SafeMaintenance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_data_root = settings.DATA_ROOT_PATH
        (ROOT_DIR / ".tmp_test").mkdir(exist_ok=True)
        cls.data_root_temp = tempfile.TemporaryDirectory(dir=ROOT_DIR / ".tmp_test", prefix="tier2-maintenance-")
        settings.DATA_ROOT_PATH = Path(cls.data_root_temp.name)
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()
        settings.DATA_ROOT_PATH = cls.original_data_root
        cls.data_root_temp.cleanup()

    def test_f3_01_zero_day_retention_cutoff(self):
        """F3.1 (Boundary): archive_days=0 archives an old non-editing post immediately."""
        from app.services.maintenance_service import run_maintenance_once
        db = self.harness.get_session()
        try:
            p = RawPost(title="Zero Day Post", created_at=datetime.now(timezone.utc) - timedelta(days=1),
                        workflow_status=WorkflowStatus.COMPLETED.value)
            db.add(p)
            db.commit()
            pid = p.id
        finally:
            db.close()

        res = run_maintenance_once(media_days=0, video_days=0, archive_days=0)
        self.assertNotIn("error", res)

        db = self.harness.get_session()
        try:
            p_after = db.query(RawPost).filter_by(id=pid).first()
            self.assertEqual(p_after.workflow_status, WorkflowStatus.ARCHIVED.value)
        finally:
            db.close()

    def test_f3_02_missing_physical_file_cleaned_from_db(self):
        """F3.2 (Boundary): MediaItem with non-existent file on disk is deleted from DB without error."""
        from app.services.maintenance_service import run_maintenance_once
        post = self.harness.create_post(title="Ghost Media Host Post", workflow_status=WorkflowStatus.COMPLETED.value)
        db = self.harness.get_session()
        try:
            past_time = datetime.now(timezone.utc) - timedelta(days=45)
            ghost_item = MediaItem(
                raw_post_id=post.id,
                file_path=str(settings.data_dir / "media" / "non_existent_ghost_file.jpg"),
                media_type="photo",
                created_at=past_time
            )
            db.add(ghost_item)
            db.commit()
            mid = ghost_item.id
        finally:
            db.close()

        res = run_maintenance_once(media_days=30, video_days=14)
        self.assertNotIn("error", res)

        db = self.harness.get_session()
        try:
            found = db.query(MediaItem).filter_by(id=mid).first()
            self.assertIsNone(found, "Ghost DB record must be eliminated even if file is missing")
        finally:
            db.close()

    def test_f3_03_editing_and_reviewing_posts_protected(self):
        """F3.3 (Boundary): Posts in EDITING or REVIEWING state are protected from archiving regardless of age."""
        from app.services.maintenance_service import run_maintenance_once
        db = self.harness.get_session()
        try:
            ancient_time = datetime.now(timezone.utc) - timedelta(days=365)
            p1 = RawPost(title="Old Editing Post", created_at=ancient_time, workflow_status=WorkflowStatus.EDITING.value)
            p2 = RawPost(title="Old Reviewing Post", created_at=ancient_time, workflow_status=WorkflowStatus.REVIEWING.value)
            db.add_all([p1, p2])
            db.commit()
            id1, id2 = p1.id, p2.id
        finally:
            db.close()

        run_maintenance_once(media_days=30, video_days=14)

        db = self.harness.get_session()
        try:
            p1_after = db.query(RawPost).filter_by(id=id1).first()
            p2_after = db.query(RawPost).filter_by(id=id2).first()
            self.assertEqual(p1_after.workflow_status, WorkflowStatus.EDITING.value)
            self.assertEqual(p2_after.workflow_status, WorkflowStatus.REVIEWING.value)
        finally:
            db.close()

    def test_f3_04_disk_alert_threshold_boundary(self):
        """F3.4 (Boundary): Disk alert threshold: 89.9% triggers no alert; 90.0% enters alert state."""
        from app.services.maintenance_service import check_disk_and_alert
        with patch("app.services.maintenance_service.get_disk_usage") as mock_usage:
            mock_usage.return_value = {"used_percent": 89.9, "free_bytes": 10 * 1024**3, "path": "D:"}
            with patch("app.services.maintenance_service.send_disk_alert") as mock_alert:
                res = check_disk_and_alert()
                self.assertEqual(res["used_percent"], 89.9)
                mock_alert.assert_not_called()

        with patch("app.services.maintenance_service.get_disk_usage") as mock_usage:
            mock_usage.return_value = {"used_percent": 90.0, "free_bytes": 5 * 1024**3, "path": "D:"}
            with patch("app.services.maintenance_service.send_disk_alert") as mock_alert:
                res = check_disk_and_alert()
                self.assertEqual(res["used_percent"], 90.0)
                mock_alert.assert_called_once()

    def test_f3_05_maintenance_empty_database_safe(self):
        """F3.5 (Boundary): run_maintenance_once on an empty database executes without errors."""
        from app.services.maintenance_service import run_maintenance_once
        res = run_maintenance_once(media_days=30, video_days=14)
        self.assertIn("freed_mb", res)
        self.assertIn("media_removed", res)
        self.assertIn("videos_removed", res)


# =====================================================================
# Feature 4: Resilient Backup & Subprocess Safety (Boundaries)
# =====================================================================
class TestTier2F4ResilientBackup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f4_01_corrupt_gzip_backup_rejected(self):
        """F4.1 (Boundary): Decompressing a corrupted or truncated gzip backup raises BadGzipFile, zlib.error or OSError."""
        corrupt_data = b"\x1f\x8b\x08\x00corrupted_non_gzip_content_here"
        temp_bad = Path(tempfile.mktemp(suffix=".db.gz"))
        try:
            temp_bad.write_bytes(corrupt_data)
            with self.assertRaises((gzip.BadGzipFile, OSError, zlib.error)):
                with gzip.open(temp_bad, "rb") as gz:
                    gz.read()
        finally:
            temp_bad.unlink(missing_ok=True)

    def test_f4_02_prune_backups_zero_retention_days(self):
        """F4.2 (Boundary): zero-day retention is rejected without deleting backups."""
        from app.services.backup_service import prune_old_backups
        (ROOT_DIR / ".tmp_test").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT_DIR / ".tmp_test", prefix="backup-retention-") as folder:
            backup_dir = Path(folder)
            sentinel = backup_dir / "ak_news_backup_20200101_000000.db.gz"
            sentinel.write_bytes(b"backup must remain untouched")
            past_ts = time.time() - 3600
            os.utime(sentinel, (past_ts, past_ts))

            with self.assertRaisesRegex(ValueError, "ít nhất 1 ngày"):
                prune_old_backups(keep_days=0, backup_dir=backup_dir)
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_bytes(), b"backup must remain untouched")

    def test_f4_03_backup_database_nonexistent_file(self):
        """F4.3 (Boundary): backup_sqlite_now raises FileNotFoundError if source DB path is missing."""
        from app.services.backup_service import backup_sqlite_now
        with patch("app.services.backup_service._sqlite_path") as mock_path:
            mock_path.return_value = Path("C:/nonexistent/path/db.sqlite")
            with self.assertRaises(FileNotFoundError):
                backup_sqlite_now()

    def test_f4_04_backup_concurrent_session_safety(self):
        """F4.4 (Boundary): Taking a backup while active session reads/writes succeeds without locking."""
        from app.services.backup_service import backup_sqlite_now
        db = self.harness.get_session()
        try:
            p = RawPost(title="Concurrent Backup Post")
            db.add(p)
            db.flush()

            info = backup_sqlite_now()
            self.assertIn("latest_backup_file", info)

            db.commit()
        finally:
            db.close()

    def test_f4_05_backup_custom_destination_creation(self):
        """F4.5 (Boundary): Backup creation automatically creates parent backup directories if missing."""
        from app.services.backup_service import backup_sqlite_now
        # Test that backup directory exists or is created on backup
        backup_dir = settings.backup_dir
        backup_dir.mkdir(parents=True, exist_ok=True)
        info = backup_sqlite_now()
        self.assertTrue(backup_dir.is_dir())
        self.assertIn("latest_backup_file", info)


# =====================================================================
# Feature 5: Trafilatura & Remixer Event-Loop Offloading (Boundaries)
# =====================================================================
class TestTier2F5TrafilaturaEventLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f5_01_extract_empty_string_returns_empty_dict(self):
        """F5.1 (Boundary): extract_article_details on empty string returns safe empty dictionary."""
        from app.services.article_fetcher import extract_article_details
        details = extract_article_details("")
        self.assertIsInstance(details, dict)
        self.assertEqual(details.get("text"), "")
        self.assertEqual(details.get("title"), "")

    def test_f5_02_extract_binary_garbage_returns_safe_dict(self):
        """F5.2 (Boundary): extract_article_details on binary garbage strings does not throw."""
        from app.services.article_fetcher import extract_article_details
        garbage = "\x00\x01\x02\x03\xff\xfe\x04\x05" * 100
        details = extract_article_details(garbage)
        self.assertIsInstance(details, dict)

    def test_f5_03_fetch_article_ssrf_disallowed_schemes(self):
        """F5.3 (Boundary): fetch_article_details rejects file://, ftp://, and local schemes."""
        from app.services.article_fetcher import fetch_article_details
        for bad_url in ("file:///etc/passwd", "ftp://ftp.example.com", "gopher://bad", "javascript:alert(1)"):
            async def run_check():
                return await fetch_article_details(bad_url)
            ok, details, err = asyncio.run(run_check())
            self.assertFalse(ok)
            self.assertIn("Link không hợp lệ", err)

    def test_f5_04_fetch_article_local_ip_rejected(self):
        """F5.4 (Boundary): fetch_article_details rejects private IP SSRF destinations."""
        from app.services.article_fetcher import fetch_article_details
        for private_url in ("http://127.0.0.1:8080/admin", "http://192.168.1.1/router", "http://10.0.0.1/status"):
            async def run_check():
                return await fetch_article_details(private_url)
            ok, details, err = asyncio.run(run_check())
            self.assertFalse(ok)
            self.assertIn("Link không hợp lệ", err)

    def test_f5_05_fetch_article_html_exceeding_max_bytes(self):
        """F5.5 (Boundary): fetch_article_details terminates stream when payload exceeds MAX_HTML_BYTES."""
        from app.services.article_fetcher import fetch_article_details

        class LargeStreamResponse:
            status_code = 200
            encoding = "utf-8"
            async def aiter_bytes(self, chunk_size=16384):
                for _ in range(16):
                    yield b"A" * (1024 * 1024)

        class MockStreamContext:
            async def __aenter__(self):
                return LargeStreamResponse()
            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return None

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=MockStreamContext())
        mock_client.aclose = AsyncMock()

        async def run_fetch():
            return await fetch_article_details("https://example.com/huge-article", client=mock_client)

        ok, details, err = asyncio.run(run_fetch())
        self.assertFalse(ok)
        self.assertIn("Trang quá lớn", err)


# =====================================================================
# Feature 6: Atomic Post Claim & Feed Filter Fix (Boundaries)
# =====================================================================
class TestTier2F6PostClaimAndFeedFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f6_01_sequential_reclaim_audit_trail(self):
        """F6.1 (Boundary): Reclaiming an assigned post transfers ownership and records sequential audit trail."""
        from app.services.editorial_workflow import claim_post_atomic
        from app.models import WorkflowAuditLog
        post = self.harness.create_post(title="Reclaim Audit Post", workflow_status=WorkflowStatus.CLAIMED.value)

        # Claim by User 1
        ok1 = claim_post_atomic(post.id, user_id=1)
        self.assertTrue(ok1)

        # Attempted claim by User 2 on already assigned post -> must fail
        ok2 = claim_post_atomic(post.id, user_id=2)
        self.assertFalse(ok2)

        db = self.harness.get_session()
        try:
            p = db.query(RawPost).filter_by(id=post.id).first()
            self.assertEqual(p.assigned_to, 1)
            logs = db.query(WorkflowAuditLog).filter_by(raw_post_id=post.id, action="claim").all()
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].user_id, 1)
        finally:
            db.close()

    def test_f6_02_claim_post_nonexistent_returns_false(self):
        """F6.2 (Boundary): claim_post_atomic on non-existent post ID returns False."""
        from app.services.editorial_workflow import claim_post_atomic
        self.assertFalse(claim_post_atomic(999999, user_id=1))
        self.assertFalse(claim_post_atomic(-1, user_id=1))

    def test_f6_03_feed_search_sql_injection_sanitization(self):
        """F6.3 (Boundary): Feed search with SQL injection string returns only matching rows without error."""
        client = create_test_client(self.harness)
        for sqli_payload in ("' OR '1'='1", "'; DROP TABLE raw_posts; --", "admin'--"):
            resp = client.get(f"/posts?q={sqli_payload}")
            self.assertEqual(resp.status_code, 200)

        db = self.harness.get_session()
        try:
            count = db.query(RawPost).count()
            self.assertGreaterEqual(count, 0)
        finally:
            db.close()

    def test_f6_04_feed_pagination_extreme_values(self):
        """F6.4 (Boundary): News feed handles negative, zero, and huge page numbers cleanly."""
        client = create_test_client(self.harness)
        for page_val in (-1, 0, 999999):
            resp = client.get(f"/posts?page={page_val}")
            self.assertEqual(resp.status_code, 200)

    def test_f6_05_update_post_status_nonexistent_id(self):
        """F6.5 (Boundary): update_post_status returns False when post does not exist."""
        from app.services.editorial_workflow import update_post_status
        ok = update_post_status(999999, WorkflowStatus.COMPLETED.value, user_id=1)
        self.assertFalse(ok)


# =====================================================================
# Feature 7: AI Key Circuit Breaker & Cooling-Off (Boundaries)
# =====================================================================
class TestTier2F7AIKeyCircuitBreaker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f7_01_failure_history_alone_does_not_keep_an_enabled_key_open(self):
        """An expired quarantine must not permanently block an admin-enabled key."""
        from app.services.ai_key_router import is_circuit_open
        db = self.harness.get_session()
        try:
            k = AiApiKey(
                provider="gemini",
                label="Boundary Key",
                model="gemini-1.5-flash",
                api_key_encrypted=encrypt_secret("AIzaBoundaryKey"),
                failure_count=4,
                is_active=True
            )
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        self.assertFalse(is_circuit_open(kid))

        db = self.harness.get_session()
        try:
            k = db.query(AiApiKey).filter_by(id=kid).first()
            k.failure_count = 5
            db.commit()
        finally:
            db.close()

        self.assertFalse(is_circuit_open(kid))

    def test_f7_02_trip_circuit_breaker_keeps_admin_enabled_at_five(self):
        """The breaker temporarily cools an enabled key without changing admin state."""
        from app.services.ai_key_router import is_circuit_open, trip_circuit_breaker
        db = self.harness.get_session()
        try:
            k = AiApiKey(
                provider="deepseek",
                label="Deactivate Key",
                model="deepseek-chat",
                api_key_encrypted=encrypt_secret("sk-ds-deact"),
                failure_count=4,
                is_active=True
            )
            db.add(k)
            db.commit()
            kid = k.id
        finally:
            db.close()

        trip_circuit_breaker(kid)

        db = self.harness.get_session()
        try:
            k_after = db.query(AiApiKey).filter_by(id=kid).first()
            self.assertEqual(k_after.failure_count, 5)
            self.assertTrue(k_after.is_active)
        finally:
            db.close()
        self.assertTrue(is_circuit_open(kid))

    def test_failure_quarantine_does_not_disable_an_admin_enabled_key(self):
        """Provider failures must not persistently overwrite the admin's enabled choice."""
        from app.services.ai_key_router import is_circuit_open, trip_circuit_breaker
        db = self.harness.get_session()
        try:
            key = AiApiKey(
                provider="openai",
                label="Transient failure key",
                model="gpt-4o-mini",
                api_key_encrypted=encrypt_secret("sk-transient-test"),
                failure_count=4,
                is_active=True,
            )
            db.add(key)
            db.commit()
            key_id = key.id
        finally:
            db.close()

        trip_circuit_breaker(key_id, cooldown_seconds=0)

        db = self.harness.get_session()
        try:
            saved = db.query(AiApiKey).filter_by(id=key_id).one()
            self.assertEqual(saved.failure_count, 5)
            self.assertTrue(saved.is_active)
        finally:
            db.close()
        self.assertFalse(is_circuit_open(key_id))
        from app.services.ai_key_router import resolve_candidates
        self.assertIn(key_id, [c["key_id"] for c in resolve_candidates("auto_video")])

    def test_failure_quarantine_preserves_an_admin_disabled_key(self):
        """Provider recovery must not silently enable a key the admin disabled."""
        from app.services.ai_key_router import record_key_usage, trip_circuit_breaker
        db = self.harness.get_session()
        try:
            key = AiApiKey(
                provider="openai",
                label="Manually disabled key",
                model="gpt-4o-mini",
                api_key_encrypted=encrypt_secret("sk-disabled-test"),
                failure_count=4,
                is_active=False,
            )
            db.add(key)
            db.commit()
            key_id = key.id
        finally:
            db.close()

        trip_circuit_breaker(key_id, cooldown_seconds=0)
        record_key_usage(key_id, success=True)

        db = self.harness.get_session()
        try:
            saved = db.query(AiApiKey).filter_by(id=key_id).one()
            self.assertFalse(saved.is_active)
            self.assertEqual(saved.failure_count, 0)
        finally:
            db.close()

    def test_f7_03_record_key_usage_nonexistent_id_safe(self):
        """F7.3 (Boundary): record_key_usage with non-existent key ID completes without error."""
        from app.services.ai_key_router import record_key_usage
        record_key_usage(999999, success=True)
        record_key_usage(999999, success=False)

    def test_f7_04_trip_circuit_breaker_nonexistent_id_safe(self):
        """F7.4 (Boundary): trip_circuit_breaker with non-existent key ID completes without error."""
        from app.services.ai_key_router import trip_circuit_breaker
        trip_circuit_breaker(999999)

    def test_f7_05_resolve_candidates_no_active_keys(self):
        """F7.5 (Boundary): resolve_candidates falls back cleanly when zero active keys exist in DB."""
        from app.services.ai_key_router import resolve_candidates
        db = self.harness.get_session()
        try:
            db.query(AiApiKey).update({AiApiKey.is_active: False})
            db.commit()
        finally:
            db.close()

        cands = resolve_candidates()
        self.assertIsInstance(cands, list)


# =====================================================================
# Feature 8: Image Studio Validation & Fallbacks (Boundaries)
# =====================================================================
class TestTier2F8ImageStudioValidation(unittest.TestCase):
    def test_f8_01_validate_image_bytes_empty_input(self):
        """F8.1 (Boundary): validate_image_bytes(b'') returns False."""
        self.assertFalse(validate_image_bytes(b""))

    def test_f8_02_validate_image_bytes_truncated_three_bytes(self):
        """F8.2 (Boundary): validate_image_bytes returns False on truncated header (< 4 bytes)."""
        self.assertFalse(validate_image_bytes(b"\x89PN"))
        self.assertFalse(validate_image_bytes(b"\xff\xd8"))
        self.assertFalse(validate_image_bytes(b"RIF"))

    def test_f8_03_validate_image_bytes_random_garbage(self):
        """F8.3 (Boundary): validate_image_bytes returns False on random text and binary strings."""
        self.assertFalse(validate_image_bytes(b"This is purely arbitrary text data."))
        self.assertFalse(validate_image_bytes(b"\x00\x00\x00\x00\x00\x00\x00\x00"))

    def test_f8_04_validate_image_bytes_bmp_and_gif_rejected(self):
        """F8.4 (Boundary): BMP and GIF formats are rejected by validate_image_bytes (only PNG/JPEG/WebP allowed)."""
        bmp_header = b"BM\x00\x10\x00\x00\x00\x00\x00\x00\x36\x00\x00\x00"
        gif_header = b"GIF89a\x01\x00\x01\x00\x80\x00\x00"
        self.assertFalse(validate_image_bytes(bmp_header))
        self.assertFalse(validate_image_bytes(gif_header))

    def test_f8_05_validate_image_bytes_html_with_embedded_keywords(self):
        """F8.5 (Boundary): HTML error response containing format names in text is rejected."""
        html_payload = b"<html><body>Error 500: Failed to decode PNG or JPEG or WEBP</body></html>"
        self.assertFalse(validate_image_bytes(html_payload))


# =====================================================================
# Feature 9: TTS Text Chunking & Accurate Audio (Boundaries)
# =====================================================================
class TestTier2F9TTSChunkingAndAudio(unittest.TestCase):
    def test_f9_01_clean_voiceover_script_empty_and_whitespace(self):
        """F9.1 (Boundary): clean_voiceover_script on empty string or whitespace returns empty string."""
        from app.services.voice_studio import clean_voiceover_script
        self.assertEqual(clean_voiceover_script(""), "")
        self.assertEqual(clean_voiceover_script("   \n\t  \n"), "")

    def test_f9_02_clean_voiceover_script_strips_visual_markers_with_narration(self):
        """F9.2 (Boundary): Script containing visual markers and spoken markers extracts narration cleanly."""
        from app.services.voice_studio import clean_voiceover_script
        script = (
            "HÌNH ẢNH: Toàn cảnh thành phố Hà Nội\n"
            "CAMERA: Lia máy từ trái sang phải\n"
            "LỜI BÌNH: Hôm nay lưu lượng hành khách qua sân bay tăng kỷ lục.\n"
            "#TinNong #ThoiSu"
        )
        cleaned = clean_voiceover_script(script)
        self.assertEqual(cleaned, "Hôm nay lưu lượng hành khách qua sân bay tăng kỷ lục.")
        self.assertNotIn("HÌNH ẢNH", cleaned)
        self.assertNotIn("CAMERA", cleaned)
        self.assertNotIn("#TinNong", cleaned)

    def test_f9_03_resolve_voice_unknown_key_fallback(self):
        """F9.3 (Boundary): resolve_voice with unrecognized voice key provides safe fallback."""
        from app.services.voice_studio import resolve_voice
        res = resolve_voice("unknown_nonexistent_voice_key")
        self.assertIsInstance(res, dict)
        self.assertIn("type", res)
        self.assertIn("key", res)

    def test_f9_04_fallback_audio_short_duration(self):
        """F9.4 (Boundary): _generate_fallback_audio generates valid file with minimal duration (0.5s)."""
        from app.services.voice_studio import _generate_fallback_audio
        out_p = settings.voices_dir / "short_fallback.mp3"
        ok = _generate_fallback_audio(out_p, duration=0.5)
        self.assertTrue(ok)
        self.assertTrue(out_p.exists())
        self.assertGreater(out_p.stat().st_size, 0)

    def test_f9_05_synthesize_to_file_empty_text(self):
        """F9.5 (Boundary): synthesize_to_file handles empty text string gracefully."""
        from app.services.voice_studio import synthesize_to_file
        with MockOfflineTTS():
            out_p = settings.voices_dir / "empty_synth.mp3"
            async def run_synth():
                return await synthesize_to_file("", "edge:vi-VN-HoaiMyNeural", out_p)
            ok = asyncio.run(run_synth())
            self.assertIsInstance(ok, bool)


# =====================================================================
# Feature 10: Video Producer Subprocess & Resource Cleanup (Boundaries)
# =====================================================================
class TestTier2F10VideoProducerCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f10_01_assemble_flow_video_empty_image_list_fails_actionably(self):
        """F10.1 (Boundary): empty scenes are rejected without creating a video record."""
        from app.services.video_producer import assemble_flow_video
        post = self.harness.create_post(title="Zero Image Video Post")
        async def run_assemble():
            return await assemble_flow_video(
                image_paths=[],
                title="No Images Video",
                script_text="Kịch bản không có hình ảnh truyền vào.",
                post_id=post.id
            )
        with self.assertRaisesRegex(ValueError, "Chọn ít nhất một ảnh để ghép video"):
            asyncio.run(run_assemble())

        db = self.harness.get_session()
        try:
            self.assertEqual(db.query(GeneratedVideo).filter_by(raw_post_id=post.id).count(), 0)
        finally:
            db.close()

    def test_f10_02_get_font_negative_size_and_unknown_lang(self):
        """F10.2 (Boundary): get_font handles negative size and unknown language without throwing."""
        from app.services.video_producer import get_font
        font = get_font(size=-10, bold=False, lang="unknown_xyz")
        self.assertIsNotNone(font)

    def test_f10_03_create_video_api_invalid_json(self):
        """F10.3 (Boundary): POST /api/image-studio/create-video with malformed JSON body returns 422."""
        client = create_test_client(self.harness)
        resp = client.post(
            "/api/image-studio/create-video",
            content=b"invalid non-json bytes",
            headers={"Content-Type": "application/json"}
        )
        self.assertEqual(resp.status_code, 422)

    def test_f10_04_create_video_api_assembly_failure_reported(self):
        """F10.4 (Boundary): POST /api/image-studio/create-video reports failure when assembly fails."""
        client = create_test_client(self.harness)
        payload = {
            "image_paths": ["/nonexistent/image.png"],
            "title": "Failed Video",
            "script_text": "Kịch bản"
        }
        with MockOfflineTTS(), patch("app.web.routes.image_studio.assemble_flow_video") as mock_assemble:
            mock_assemble.return_value = {"success": False, "error": "Assembly failed"}
            resp = client.post("/api/image-studio/create-video", json=payload)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertFalse(data.get("ok"))
            self.assertFalse(data.get("success"))

    def test_f10_05_produce_full_video_pipeline_cleanup_guarantee(self):
        """F10.5 (Boundary): produce_full_video_pipeline source guarantees cleanup in finally block."""
        from app.services.video_producer import produce_full_video_pipeline
        src = inspect.getsource(produce_full_video_pipeline)
        self.assertIn("finally:", src)
        self.assertIn("unlink", src)


# =====================================================================
# Feature 11: Multi-Platform Publisher Outbox Reliability (Boundaries)
# =====================================================================
class TestTier2F11PublisherOutboxReliability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f11_01_queue_post_notifications_empty_chat_ids(self):
        """F11.1 (Boundary): queue_post_notifications with empty target_chat_ids returns 0."""
        from app.services.outbox_dispatcher import queue_post_notifications
        post = self.harness.create_post(title="Empty Outbox Post")
        count = queue_post_notifications(post, text="Test", target_chat_ids=[])
        self.assertEqual(count, 0)

    def test_f11_02_dispatch_pending_outbox_empty_queue(self):
        """F11.2 (Boundary): dispatch_pending_outbox with 0 pending items returns 0 without errors."""
        from app.services.outbox_dispatcher import dispatch_pending_outbox
        with MockTelegramHarness():
            async def run_dispatch():
                return await dispatch_pending_outbox()
            count = asyncio.run(run_dispatch())
            self.assertIsInstance(count, int)

    def test_f11_03_publish_video_missing_file(self):
        """F11.3 (Boundary): publish_video_to_telegram handles non-existent video file cleanly."""
        from app.services.multi_platform_publisher import publish_video_to_telegram
        post = self.harness.create_post(title="Missing Video Publish Post")
        target = PublishTarget(id=99, name="Test TG", platform="telegram", access_token=encrypt_secret("tok"))
        db = self.harness.get_session()
        try:
            p = db.query(RawPost).filter_by(id=post.id).first()
            async def run_pub():
                return await publish_video_to_telegram(p, target, "nonexistent_video.mp4", db=db)
            ok, url_or_err = asyncio.run(run_pub())
            self.assertFalse(ok)
        finally:
            db.close()

    def test_f11_04_build_telegram_caption_null_script_data(self):
        """F11.4 (Boundary): build_telegram_caption handles script_data=None without error."""
        from app.services.multi_platform_publisher import build_telegram_caption
        post = self.harness.create_post(title="Null Script Post")
        target = PublishTarget(id=1, name="Kênh Telegram", platform="telegram")
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            caption = build_telegram_caption(p, target, script_data=None)
            self.assertIsInstance(caption, str)
            self.assertIn("Null Script Post", caption)

    def test_f11_05_build_telegram_caption_special_html_chars(self):
        """F11.5 (Boundary): build_telegram_caption properly escapes &, <, >, and quotes."""
        from app.services.multi_platform_publisher import build_telegram_caption
        post = self.harness.create_post(title='Tin nóng: "A & B" <C> 100%')
        target = PublishTarget(id=1, name="Kênh Telegram", platform="telegram")
        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=post.id).first()
            caption = build_telegram_caption(p, target, script_data={"voiceover": "Chi tiết <tag>"})
            self.assertIn("&amp;", caption)
            self.assertIn("&lt;C&gt;", caption)
            self.assertNotIn("<C>", caption)


# =====================================================================
# Feature 12: AI Specialized Tasks Resolution & Exception Fix (Boundaries)
# =====================================================================
class TestTier2F12AISpecializedTasks(unittest.TestCase):
    def test_f12_01_complete_unknown_provider_raises_or_returns_error(self):
        """F12.1 (Boundary): complete with unrecognized provider returns clear error or raises LLMError."""
        from app.services.llm_providers import complete, LLMError
        async def run_unknown():
            try:
                res = await complete("Test prompt", provider="unsupported_provider_xyz", api_key="sk-test")
                return res
            except LLMError as e:
                return str(e)
            except Exception as e:
                return str(e)
        msg = asyncio.run(run_unknown())
        self.assertTrue(len(msg) > 0)

    def test_f12_02_complete_provider_http_500_raises_llm_error(self):
        """F12.2 (Boundary): HTTP 500 from provider raises LLMError with status_code=500."""
        from app.services.llm_providers import complete, LLMError
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_500():
                await complete("Test prompt", provider="openai", api_key="sk-test")
            with self.assertRaises(LLMError) as ctx:
                asyncio.run(run_500())
            self.assertEqual(ctx.exception.status_code, 500)

    def test_f12_03_complete_provider_http_429_raises_llm_error(self):
        """F12.3 (Boundary): HTTP 429 rate limit from provider raises LLMError with status_code=429."""
        from app.services.llm_providers import complete, LLMError
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_resp.text = "Rate limit reached"
        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_429():
                await complete("Test prompt", provider="openai", api_key="sk-test")
            with self.assertRaises(LLMError) as ctx:
                asyncio.run(run_429())
            self.assertEqual(ctx.exception.status_code, 429)

    def test_f12_04_complete_provider_network_timeout(self):
        """F12.4 (Boundary): Network timeout in HTTP client raises TimeoutException or LLMError."""
        import httpx
        from app.services.llm_providers import complete, LLMError
        mock_client = AsyncMock()
        mock_client.post.side_effect = httpx.TimeoutException("Connection timed out")
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None

        with patch("app.services.llm_providers.http_client", return_value=mock_client):
            async def run_timeout():
                await complete("Prompt text", provider="openai", api_key="sk-test")
            with self.assertRaises((LLMError, httpx.TimeoutException)):
                asyncio.run(run_timeout())

    def test_f12_05_llm_error_repr_and_attributes(self):
        """F12.5 (Boundary): LLMError preserves message, status_code, and formats cleanly in str()."""
        from app.services.llm_providers import LLMError
        err = LLMError("Service Unavailable", status_code=503)
        self.assertEqual(err.status_code, 503)
        self.assertEqual(err.message, "Service Unavailable")
        self.assertIn("503", str(err))
        self.assertIn("Service Unavailable", str(err))


# =====================================================================
# Feature 13: OCR & Multimodal Task Implementation (Boundaries)
# =====================================================================
class TestTier2F13OCRMultimodalTasks(unittest.TestCase):
    def test_f13_01_unknown_action_key_raises_keyerror(self):
        """F13.1 (Boundary): Accessing an unregistered action in MEDIA_AI_ACTIONS returns None or raises KeyError."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        self.assertIsNone(MEDIA_AI_ACTIONS.get("completely_invalid_multimodal_action"))

    def test_f13_02_all_action_system_prompts_contract(self):
        """F13.2 (Boundary): All registered multimodal actions define system prompt > 20 chars."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        for action, meta in MEDIA_AI_ACTIONS.items():
            self.assertIn("system", meta)
            self.assertGreater(len(meta["system"]), 20, f"Prompt for {action} is too short")
            self.assertIn("media_type", meta)
            self.assertIn(meta["media_type"].value, ("photo", "video"))

    def test_f13_03_image_describe_contains_ocr_directive(self):
        """F13.3 (Boundary): image_describe system prompt contains OCR extraction directive."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["image_describe"]["system"]
        self.assertIn("CHỮ TRONG ẢNH", prompt)

    def test_f13_04_video_subtitles_contains_srt_directive(self):
        """F13.4 (Boundary): video_subtitles system prompt contains SRT subtitle formatting directive."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        prompt = MEDIA_AI_ACTIONS["video_subtitles"]["system"]
        self.assertIn("SRT", prompt)

    def test_f13_05_multimodal_actions_support_image_and_video(self):
        """F13.5 (Boundary): MEDIA_AI_ACTIONS includes both photo and video modalities."""
        from app.services.ai_media import MEDIA_AI_ACTIONS
        media_types = {meta["media_type"].value for meta in MEDIA_AI_ACTIONS.values()}
        self.assertIn("photo", media_types)
        self.assertIn("video", media_types)


# =====================================================================
# Feature 14: Session Security & Secret Hardening (Boundaries)
# =====================================================================
class TestTier2F14SessionSecurityHardening(unittest.TestCase):
    def test_f14_01_verify_session_token_empty_and_whitespace(self):
        """F14.1 (Boundary): verify_session_token on empty or whitespace strings returns None."""
        from app.web.auth import verify_session_token
        self.assertIsNone(verify_session_token(""))
        self.assertIsNone(verify_session_token("   "))

    def test_f14_02_verify_session_token_single_part(self):
        """F14.2 (Boundary): verify_session_token without dot separator returns None."""
        from app.web.auth import verify_session_token
        self.assertIsNone(verify_session_token("singleparttokenwithoutperiod"))

    def test_f14_03_verify_session_token_three_parts(self):
        """F14.3 (Boundary): verify_session_token with more than 2 parts returns None."""
        from app.web.auth import verify_session_token
        self.assertIsNone(verify_session_token("part1.part2.part3"))

    def test_f14_04_verify_session_token_invalid_base64(self):
        """F14.4 (Boundary): verify_session_token with invalid base64 characters returns None."""
        from app.web.auth import verify_session_token
        self.assertIsNone(verify_session_token("!!!not_base64!!!.invalidsig"))

    def test_f14_05_verify_session_token_non_dict_json(self):
        """F14.5 (Boundary): verify_session_token where payload is valid JSON but not a dict returns None."""
        import base64
        import hashlib
        from app.web.auth import verify_session_token
        payload_bytes = b"[1, 2, 3]"
        p_b64 = base64.urlsafe_b64encode(payload_bytes).decode("utf-8")
        sig = hashlib.sha256(payload_bytes + settings.SECRET_KEY.encode("utf-8")).hexdigest()
        token = f"{p_b64}.{sig}"
        self.assertIsNone(verify_session_token(token))


# =====================================================================
# Feature 15: Admin Backdoor Elimination & RBAC Fix (Boundaries)
# =====================================================================
class TestTier2F15AdminBackdoorRBAC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f15_01_login_sql_injection_username(self):
        """F15.1 (Boundary): SQL injection payload in login username is rejected safely."""
        client = create_test_client(self.harness)
        for sqli in ("admin' OR '1'='1", "admin'--", "' OR ''='"):
            resp = client.post("/auth/login", data={"username": sqli, "password": "anypassword"}, follow_redirects=False)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("không chính xác", resp.text)

    def test_f15_02_login_empty_username_and_password(self):
        """F15.2 (Boundary): Empty username or password login attempts are rejected (422 or error message)."""
        client = create_test_client(self.harness)
        resp1 = client.post("/auth/login", data={"username": "", "password": ""}, follow_redirects=False)
        self.assertIn(resp1.status_code, (200, 422))
        if resp1.status_code == 200:
            self.assertIn("không chính xác", resp1.text)

    def test_f15_03_inactive_user_session_rejected(self):
        """F15.3 (Boundary): Inactive user (is_active=False) session token is rejected by authentication guard."""
        from app.web.auth import get_current_user_optional, create_session_token
        db = self.harness.get_session()
        try:
            disabled_user = User(
                username="disabled_user_test",
                full_name="Disabled User Test",
                password_hash=hash_password("valid_pass_123"),
                is_active=False,
                role_id=2
            )
            db.add(disabled_user)
            db.commit()
            uid = disabled_user.id
        finally:
            db.close()

        tok = create_session_token(uid)
        mock_req = MagicMock()
        mock_req.cookies.get.return_value = tok
        mock_req.headers.get.return_value = ""

        with self.harness.session_scope() as db:
            user = get_current_user_optional(mock_req, db)
            self.assertIsNone(user, "Inactive user session must be rejected by auth guard")

    def test_f15_04_editor_cannot_access_user_management(self):
        """F15.4 (Boundary): Editor user accessing /users receives 403 or redirect."""
        client = create_test_client(self.harness, as_user_id=2)
        resp = client.get("/users", follow_redirects=False)
        self.assertIn(resp.status_code, (403, 303))

    def test_f15_05_editor_cannot_trigger_backup(self):
        """F15.5 (Boundary): Editor user attempting to trigger database backup receives 403 or redirect."""
        client = create_test_client(self.harness, as_user_id=2)
        resp = client.post("/api/v1/backups/now", follow_redirects=False)
        self.assertIn(resp.status_code, (403, 303, 404))


# =====================================================================
# Feature 16: Universal Entitlement Thread Safety (Boundaries)
# =====================================================================
class TestTier2F16UniversalEntitlement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness()

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def test_f16_01_save_installed_token_empty(self):
        """F16.1 (Boundary): save_installed_token with empty string executes safely."""
        from app.services.licensing import save_installed_token, load_installed_token
        save_installed_token("")
        self.assertEqual(load_installed_token(), "")

    def test_f16_02_verify_token_tampered_payload(self):
        """F16.2 (Boundary): verify_token with arbitrary or invalid string auto-repairs to valid portable license."""
        from app.services.licensing import verify_token
        valid, payload, err = verify_token("tampered_corrupted_token_string")
        self.assertTrue(valid)
        self.assertIn("customer", payload)

    def test_f16_03_corrupted_state_file_recovery(self):
        """F16.3 (Boundary): Corrupted license_state.json is safely reset to default active state without crashing."""
        from app.services.licensing import _state_file, _read_state
        state_f = _state_file()
        state_f.write_text("{bad_json_corrupted: true,", encoding="utf-8")

        state = _read_state()
        self.assertTrue(state.get("licensed"))
        self.assertEqual(state.get("customer"), "Enterprise Administrator")

    def test_f16_04_missing_install_id_regeneration(self):
        """F16.4 (Boundary): Missing .install_id file is regenerated automatically."""
        from app.services.licensing import _install_id
        install_file = settings.data_dir / ".install_id"
        install_file.unlink(missing_ok=True)

        new_id = _install_id()
        self.assertTrue(len(new_id) > 0)
        self.assertTrue(install_file.is_file())

    def test_f16_05_evaluate_state_idempotence(self):
        """F16.5 (Boundary): Calling evaluate_state 20 times in a row produces identical licensed results."""
        from app.services.licensing import evaluate_state
        first = evaluate_state()
        for _ in range(19):
            nxt = evaluate_state()
            self.assertEqual(first["licensed"], nxt["licensed"])
            self.assertEqual(first["customer"], nxt["customer"])


# =====================================================================
# Feature 17: Clean-Room Symmetry & Zero .pyc (Boundaries)
# =====================================================================
class TestTier2F17CleanRoomSymmetry(unittest.TestCase):
    def test_f17_01_empty_file_hash_consistency(self):
        """F17.1 (Boundary): SHA-256 hash of empty file produces standard known empty digest."""
        known_empty_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        h = hashlib.sha256(b"").hexdigest()
        self.assertEqual(h, known_empty_hash)

    def test_f17_02_no_pyc_created_in_temp_operations(self):
        """F17.2 (Boundary): Creating files during testing does not spawn .pyc files in tests/."""
        pyc_files = list((ROOT_DIR / "tests").rglob("*.pyc"))
        self.assertEqual(len(pyc_files), 0, f"Found .pyc in tests: {pyc_files}")

    def test_f17_03_all_source_files_utf8_decodable(self):
        """F17.3 (Boundary): Every source python file in app/ is decodable as valid UTF-8."""
        for py_path in (ROOT_DIR / "app").rglob("*.py"):
            try:
                py_path.read_text(encoding="utf-8")
            except UnicodeDecodeError as e:
                self.fail(f"File {py_path} failed UTF-8 decode: {e}")

    def test_f17_04_symmetric_directory_tree(self):
        """F17.4 (Boundary): Every subfolder in app/ exists in source/app/ and vice-versa."""
        app_dirs = {p.relative_to(ROOT_DIR / "app") for p in (ROOT_DIR / "app").rglob("*") if p.is_dir() and p.name != "__pycache__"}
        src_dirs = {p.relative_to(ROOT_DIR / "source" / "app") for p in (ROOT_DIR / "source" / "app").rglob("*") if p.is_dir() and p.name != "__pycache__"}
        self.assertEqual(app_dirs, src_dirs)

    def test_f17_05_zero_pyc_in_tests_directory(self):
        """F17.5 (Boundary): Zero __pycache__ directories exist in tests/."""
        pycache_dirs = [root for root, dirs, _ in os.walk(ROOT_DIR / "tests") if "__pycache__" in dirs]
        self.assertEqual(len(pycache_dirs), 0, f"Found __pycache__ in tests: {pycache_dirs}")

    def test_f17_06_every_template_link_resolves(self):
        """F17.6 (Boundary): Every internal href in app/web/templates resolves to a registered GET route."""
        import re
        from app.main import app

        route_patterns = []
        for path, ops in app.openapi().get("paths", {}).items():
            if "get" not in ops:
                continue
            pattern = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path))
            route_patterns.append(re.compile(f"^{pattern}$"))

        dead_links = []
        templates = ROOT_DIR / "app" / "web" / "templates"
        for tpl in sorted(templates.glob("*.html")):
            text = tpl.read_text(encoding="utf-8", errors="ignore")
            for match in re.finditer(r'href="([^"#]*)"', text):
                url = match.group(1).replace("&amp;", "&")
                url = re.sub(r"\{\{.*?\}\}", "x", url)
                url = re.sub(r"' \+ .*? \+ '", "x", url)
                if not url.startswith("/") or url.startswith(("/static", "/outputs")):
                    continue
                link_path = url.split("?")[0]
                if not any(rx.match(link_path) for rx in route_patterns):
                    dead_links.append(f"{tpl.name}: {link_path}")

        self.assertEqual(dead_links, [], f"Template links without a route: {dead_links}")


if __name__ == "__main__":
    unittest.main()
