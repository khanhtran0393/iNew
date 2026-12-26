#!/usr/bin/env python3
# tests/test_milestone1_lifecycle_concurrency.py
"""
Unit and integration tests for Milestone 1: Lifecycle & Concurrency Hardening.
Verifies:
- F1: Launcher graceful exit (server.should_exit, stop_event, tray shutdown, no os._exit)
- F2: Database context rollback on exception & commit on success; Decoupled article fetch HTTP I/O
- F3: Thread-safe disk alert outbox queueing; Ghost DB records elimination
- F4: Subprocess cancellation termination kill; Backup timeout 60s & temp_raw cleanup in finally
- F5: SystemMetric telemetry retention pruning
"""
import os
import sys

# Prevent bytecode generation unconditionally
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import time
import shutil
import tempfile
import sqlite3
import threading
import asyncio
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.database import Base, get_db_context
from app.models import (
    AppSetting, SystemMetric, OutboxNotification, MediaItem,
    GeneratedVideo, RawPost, User, Role, WorkflowStatus
)
import app.services.maintenance_service as maintenance_service
import app.services.benchmark_service as benchmark_service
import app.services.article_fetcher as article_fetcher
import app.services.backup_service as backup_service
import app.services.proc as proc
import app.launcher as launcher


class TestMilestone1LifecycleConcurrency(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.mkdtemp(prefix="inew_test_m1_")
        cls.test_db_path = Path(cls.temp_dir) / "test_m1.db"
        cls.test_engine = create_engine(
            f"sqlite:///{cls.test_db_path}",
            connect_args={"check_same_thread": False, "timeout": 60}
        )
        cls.TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.test_engine)
        Base.metadata.create_all(bind=cls.test_engine)

        db = cls.TestSessionLocal()
        try:
            admin_role = Role(name="Quản trị viên", slug="admin")
            db.add(admin_role)
            db.commit()
            admin_user = User(
                username="admin_test",
                password_hash="test_hash",
                full_name="Admin Test",
                role_id=admin_role.id,
                telegram_id=987654321,
                is_active=True
            )
            db.add(admin_user)
            db.commit()
        finally:
            db.close()

        cls.patches = [
            patch("app.database.SessionLocal", cls.TestSessionLocal),
            patch("app.services.maintenance_service.SessionLocal", cls.TestSessionLocal),
            patch("app.services.benchmark_service.SessionLocal", cls.TestSessionLocal),
            patch("app.services.article_fetcher.SessionLocal", cls.TestSessionLocal),
        ]
        for p in cls.patches:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls.patches):
            p.stop()
        cls.test_engine.dispose()
        shutil.rmtree(cls.temp_dir, ignore_errors=True)

    def test_1_launcher_graceful_exit(self):
        """F1: Launcher graceful exit loại bỏ os._exit và kích hoạt should_exit=True qua tray menu"""
        launcher_src = (ROOT_DIR / "app" / "launcher.py").read_text(encoding="utf-8")
        self.assertNotIn("os._exit", launcher_src, "app/launcher.py vẫn còn chứa lệnh os._exit!")

        stop_event = threading.Event()
        mock_server = MagicMock()
        mock_server.should_exit = False
        launcher._server_instance = mock_server

        with patch("pystray.Icon") as mock_icon_cls, patch("os._exit") as mock_os_exit:
            captured_menu = []
            def fake_init(name, img, title, menu):
                captured_menu.append(menu)
                return MagicMock()
            mock_icon_cls.side_effect = fake_init

            launcher._make_tray(stop_event)

            self.assertGreaterEqual(len(captured_menu), 1, "Menu tray không được khởi tạo")
            menu = captured_menu[0]
            exit_items = [item for item in menu.items if str(getattr(item, "text", "")) == "Thoát"]
            self.assertEqual(len(exit_items), 1, "Không tìm thấy menu item 'Thoát'")
            exit_item = exit_items[0]

            fake_icon = MagicMock()
            exit_item(fake_icon)

            self.assertTrue(fake_icon.stop.called, "Icon khay hệ thống phải được gọi stop()")
            self.assertTrue(stop_event.is_set(), "stop_event phải được set()")
            self.assertTrue(mock_server.should_exit, "server.should_exit phải là True để Uvicorn shutdown êm ái")
            mock_os_exit.assert_not_called()

        print("  [✓] Test 1 (F1): launcher graceful exit loại bỏ os._exit và kích hoạt should_exit=True.")

    def test_2_db_context_commit_and_rollback(self):
        """F2: Xác minh get_db_context commit tự động khi thành công và rollback khi gặp exception"""
        # 1. Success path: changes are committed
        with get_db_context() as db:
            s1 = AppSetting(key="test_m1_setting_ok", value="val_ok")
            db.add(s1)

        verify_db = self.TestSessionLocal()
        try:
            found = verify_db.query(AppSetting).filter_by(key="test_m1_setting_ok").first()
            self.assertIsNotNone(found, "get_db_context không commit bản ghi khi block kết thúc thành công!")
            self.assertEqual(found.value, "val_ok")
        finally:
            verify_db.close()

        # 2. Failure path: rollback on exception
        with self.assertRaises(RuntimeError):
            with get_db_context() as db:
                s2 = AppSetting(key="test_m1_setting_fail", value="val_fail")
                db.add(s2)
                raise RuntimeError("Simulated DB exception")

        verify_db = self.TestSessionLocal()
        try:
            found_fail = verify_db.query(AppSetting).filter_by(key="test_m1_setting_fail").first()
            self.assertIsNone(found_fail, "get_db_context không rollback khi có lỗi ném ra!")
        finally:
            verify_db.close()

        print("  [✓] Test 2 (F2): get_db_context commit và rollback hoạt động chuẩn xác.")

    async def test_3_decoupled_article_fetch(self):
        """F2: Xác minh fetch_for_post tách rời đọc DB, gọi HTTP và ghi DB, không giữ khóa session"""
        db = self.TestSessionLocal()
        post = RawPost(
            title="Bài viết test decoupled fetch",
            source_url="https://vnexpress.net/bai-viet-test-m1-decoupled-12345.html",
            status="new"
        )
        db.add(post)
        db.commit()
        post_id = post.id
        db.close()

        mock_details = {
            "text": "Nội dung bài viết chi tiết được trích xuất hoàn hảo dài hơn một trăm ký tự " * 5,
            "title": "Tiêu đề bài viết từ trang báo",
            "image": "https://test.com/img.jpg"
        }

        with patch("app.services.article_fetcher.fetch_article_details", new_callable=AsyncMock) as mock_fetch:
            mock_fetch.return_value = (True, mock_details, "")
            success = await article_fetcher.fetch_for_post(post_id)
            self.assertTrue(success, "fetch_for_post trả về False dù fetch_article_details thành công!")

        db = self.TestSessionLocal()
        try:
            updated_post = db.query(RawPost).filter_by(id=post_id).first()
            self.assertEqual(updated_post.article_status, "ok")
            self.assertEqual(updated_post.article_text, mock_details["text"])
            self.assertIsNotNone(updated_post.article_fetched_at)
        finally:
            db.close()

        # Test failure path
        with patch("app.services.article_fetcher.fetch_article_details", new_callable=AsyncMock) as mock_fetch_fail:
            mock_fetch_fail.return_value = (False, {}, "Timeout hoặc trang báo bị lỗi")
            fail_result = await article_fetcher.fetch_for_post(post_id)
            self.assertFalse(fail_result)

        db = self.TestSessionLocal()
        try:
            failed_post = db.query(RawPost).filter_by(id=post_id).first()
            self.assertEqual(failed_post.article_status, "failed")
        finally:
            db.close()

        print("  [✓] Test 3 (F2): fetch_for_post giải phóng DB khi gọi I/O và cập nhật chuẩn xác.")

    def test_4_disk_alert_outbox_queueing(self):
        """F3: Xác minh send_disk_alert ghi nhận OutboxNotification đồng bộ thay vì asyncio.create_task"""
        maintenance_service._last_disk_alert = None
        db = self.TestSessionLocal()
        try:
            disk_info = {
                "used_percent": 93.4,
                "free_bytes": 2 * (1024 ** 3),
                "path": "D:\\"
            }
            maintenance_service.send_disk_alert(disk_info, db)

            notif = db.query(OutboxNotification).filter(
                OutboxNotification.target_chat_id == 987654321
            ).order_by(OutboxNotification.id.desc()).first()

            self.assertIsNotNone(notif, "send_disk_alert không tạo OutboxNotification trong DB!")
            self.assertEqual(notif.status, "pending")
            self.assertIn("CẢNH BÁO DUNG LƯỢNG Ổ ĐĨA", notif.text)
            self.assertIsNotNone(maintenance_service._last_disk_alert, "_last_disk_alert không được cập nhật!")
        finally:
            db.close()

        print("  [✓] Test 4 (F3): send_disk_alert xếp hàng OutboxNotification vào DB an toàn đa luồng.")

    def test_5_maintenance_ghost_records_cleanup(self):
        """F3: Xác minh run_maintenance_once dọn dẹp sạch ghost DB records của MediaItem và GeneratedVideo"""
        managed_data_root = Path(self.temp_dir) / "managed_data"
        output_dir = managed_data_root / "outputs"
        output_dir.mkdir(parents=True)
        temp_file = output_dir / "test_old_media.jpg"
        temp_file.write_bytes(b"test media owned by the temporary data root")

        # Exercise the cleanup ownership rule using a root owned by this test.
        with patch.object(maintenance_service.settings, "DATA_ROOT_PATH", managed_data_root):
            db = self.TestSessionLocal()
            now = datetime.now(timezone.utc)
            post = RawPost(title="Post test maintenance", status="new", workflow_status=WorkflowStatus.COMPLETED.value)
            db.add(post)
            db.commit()

            old_media = MediaItem(
                raw_post_id=post.id,
                file_path=str(temp_file),
                created_at=now - timedelta(days=45)
            )
            ghost_media = MediaItem(
                raw_post_id=post.id,
                file_path=str(output_dir / "non_existent_ghost.jpg"),
                created_at=now - timedelta(days=45)
            )
            old_video = GeneratedVideo(
                raw_post_id=post.id,
                title="Old Video",
                output_path=str(output_dir / "non_existent_video.mp4"),
                created_at=now - timedelta(days=20)
            )
            db.add_all([old_media, ghost_media, old_video])
            db.commit()
            media_id, ghost_id, video_id = old_media.id, ghost_media.id, old_video.id
            db.close()

            res = maintenance_service.run_maintenance_once(media_days=30, video_days=14)
            self.assertNotIn("error", res)

            db = self.TestSessionLocal()
            try:
                self.assertIsNone(db.query(MediaItem).filter_by(id=media_id).first(), "old_media DB record chưa bị xóa!")
                self.assertIsNone(db.query(MediaItem).filter_by(id=ghost_id).first(), "ghost_media DB record chưa bị xóa!")
                self.assertIsNone(db.query(GeneratedVideo).filter_by(id=video_id).first(), "old_video DB record chưa bị xóa!")
                self.assertFalse(temp_file.exists(), "Tệp media tạm đã hết hạn vẫn còn trên đĩa!")
            finally:
                db.close()

        print("  [✓] Test 5 (F3): run_maintenance_once dọn sạch ghost DB records và file hết hạn.")

    async def test_6_subprocess_cancellation_and_backup_resilience(self):
        """F4: run_process_async tiêu diệt child process khi bị hủy & backup timeout 60s dọn dẹp temp_raw"""
        cmd = [sys.executable, "-B", "-c", "import time; time.sleep(15)"]
        task = asyncio.create_task(proc.run_process_async(cmd, timeout=30.0))

        await asyncio.sleep(0.3)
        self.assertFalse(task.done(), "Tiến trình chưa kịp chạy!")

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        # Kiểm tra tính bền bỉ của sao lưu SQLite: timeout 60s và dọn sạch .raw trong finally
        with tempfile.TemporaryDirectory() as bkp_tmpdir:
            bkp_path = Path(bkp_tmpdir)
            db_file = bkp_path / "test_app.db"
            db_file.write_text("fake sqlite content")

            with patch("app.services.backup_service._sqlite_path", return_value=db_file), \
                 patch("sqlite3.connect") as mock_connect, \
                 patch("app.services.backup_service.settings") as mock_settings:

                mock_settings.backup_dir = bkp_path / "backup"
                mock_settings.BACKUP_KEEP_DAYS = 7
                mock_src = MagicMock()
                mock_dst = MagicMock()
                mock_connect.side_effect = [mock_src, mock_dst]
                mock_src.backup.side_effect = sqlite3.OperationalError("database is locked")

                with self.assertRaises(sqlite3.OperationalError):
                    backup_service.backup_sqlite_now()

                for call in mock_connect.call_args_list:
                    self.assertEqual(call[1].get("timeout"), 60.0, "sqlite3.connect phải có timeout=60.0")
                raw_files = list((bkp_path / "backup").glob("*.raw"))
                self.assertEqual(len(raw_files), 0, "Không được để lại tệp .raw khi sao lưu gặp lỗi")

        print("  [✓] Test 6 (F4): run_process_async diệt tiến trình khi hủy & backup timeout 60s dọn dẹp temp_raw.")

    def test_7_benchmark_prune_old_metrics(self):
        """F5: Xác minh prune_old_metrics cắt tỉa đúng các SystemMetric cũ hơn retention_days (7 ngày)"""
        db = self.TestSessionLocal()
        now = datetime.now(timezone.utc)
        old_metric = SystemMetric(
            metric_name="cpu_percent",
            metric_value=45.0,
            created_at=now - timedelta(days=10)
        )
        recent_metric = SystemMetric(
            metric_name="cpu_percent",
            metric_value=20.0,
            created_at=now - timedelta(days=2)
        )
        db.add_all([old_metric, recent_metric])
        db.commit()
        old_id, recent_id = old_metric.id, recent_metric.id
        db.close()

        deleted = benchmark_service.prune_old_metrics(retention_days=7)
        self.assertGreaterEqual(deleted, 1, "prune_old_metrics không xóa bản ghi metric 10 ngày tuổi!")

        db = self.TestSessionLocal()
        try:
            self.assertIsNone(db.query(SystemMetric).filter_by(id=old_id).first(), "Metric cũ chưa bị cắt tỉa!")
            self.assertIsNotNone(db.query(SystemMetric).filter_by(id=recent_id).first(), "Metric mới bị xóa nhầm!")
        finally:
            db.close()

        print("  [✓] Test 7 (F5): prune_old_metrics cắt tỉa metrics cũ hơn 7 ngày thành công.")


if __name__ == "__main__":
    unittest.main()
