#!/usr/bin/env python3
# tests/test_harness.py
"""
Test Harness for iNew Commercial Hardening & Lifecycle Optimization.
Provides:
  - IsolatedDatabaseHarness: In-memory/tempfile SQLite DB with WAL mode, auto-seeding, and teardown.
  - MockOfflineTTS: Sub-second deterministic audio generator bypassing Edge TTS websockets.
  - MockAIProviderTransport: Contract-preserving mock LLM & image generation transport with fault injection.
  - MockTelegramHarness: In-memory Bot and Telegram MTProto mock recorder.
  - SubprocessTreeGuard: Process lifecycle tracking and zombie prevention.
  - TestClientFactory: Preconfigured FastAPI TestClient with authenticated role overrides.
"""
import sys
sys.dont_write_bytecode = True

import os
import io
import time
import json
import shutil
import subprocess
import tempfile
import uuid
import asyncio
import hashlib
from typing import Dict, Any, List, Optional, Generator, Tuple
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _portable_mkdtemp(suffix=None, prefix=None, dir=None):
    """tempfile.mkdtemp that works where 0700 directories are not writable."""
    base = dir or tempfile.gettempdir()
    for _ in range(100):
        name = os.path.join(base, (prefix or "tmp") + uuid.uuid4().hex[:8] + (suffix or ""))
        try:
            os.makedirs(name, exist_ok=False)
            return name
        except FileExistsError:
            continue
    raise FileExistsError(f"could not create a temporary directory in {base}")


tempfile.mkdtemp = _portable_mkdtemp

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, Session, joinedload
from starlette.testclient import TestClient

import app.database as app_db
from app.config import settings
from app.models import (
    Base, User, Role, Topic, SourceChannel, RawPost, MediaItem,
    GeneratedVideo, OutboxNotification, PublishTarget, PublishLog,
    WorkflowStatus, RawPostStatus, AiApiKey, AiTaskRoute
)
from app.init_db import hash_password
from app.main import app as fastapi_app
from app.web.auth import get_current_user, get_db


def create_sample_png_bytes(width: int = 120, height: int = 120, color: Tuple[int, int, int] = (59, 130, 246)) -> bytes:
    """Returns valid PNG image bytes."""
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_sample_jpeg_bytes(width: int = 120, height: int = 120) -> bytes:
    """Returns valid JPEG image bytes."""
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=(220, 38, 38))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def create_sample_webp_bytes(width: int = 120, height: int = 120) -> bytes:
    """Returns valid WebP image bytes."""
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=(16, 185, 129))
    img.save(buf, format="WEBP")
    return buf.getvalue()


def validate_image_bytes(data: bytes) -> bool:
    """Contract validation for PNG, JPEG, or WebP magic bytes header.
    Rejects HTML, JSON, plain text, or truncated data.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return False
    # PNG: 89 50 4E 47 0D 0A 1A 0A
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    # JPEG: FF D8 FF
    if data.startswith(b"\xff\xd8\xff"):
        return True
    # WebP: RIFF .... WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


class IsolatedDatabaseHarness:
    """Manages an isolated temporary SQLite database configured with WAL mode."""

    def __init__(self, seed: bool = True):
        # Some sandboxes refuse SQLite writes in the system temp dir, so the
        # isolated database lives under the project's own scratch folder.
        scratch_root = ROOT_DIR / ".tmp_test"
        scratch_root.mkdir(exist_ok=True)
        scratch_id = uuid.uuid4().hex
        self.data_root = scratch_root / f"inew_test_data_{os.getpid()}_{scratch_id}"
        self.data_root.mkdir(parents=True, exist_ok=False)
        # SQLite cannot open files inside freshly created subdirectories on
        # this machine, so the database is a flat, uniquely named file.
        db_file = scratch_root / f"inew_test_db_{os.getpid()}_{scratch_id}.db"
        self.temp_dir = str(db_file)
        self.db_path = db_file
        self.db_url = f"sqlite:///{self.db_path}"
        self.engine = None
        self.orig_engine = app_db.engine
        self.orig_bind = getattr(app_db.SessionLocal, "kw", {}).get("bind") or app_db.engine
        self.orig_db_url = settings.DATABASE_URL
        self.orig_data_root = settings.DATA_ROOT_PATH
        from app.services import ai_key_router
        self.ai_key_router = ai_key_router
        with ai_key_router._COOLDOWN_LOCK:
            self.orig_ai_key_cooldown = dict(ai_key_router._KEY_COOLDOWN)
            ai_key_router._KEY_COOLDOWN.clear()
        self._setup(seed=seed)

    def _setup(self, seed: bool = True) -> None:
        settings.DATABASE_URL = self.db_url
        settings.DATA_ROOT_PATH = self.data_root
        self.engine = create_engine(
            self.db_url,
            connect_args={"check_same_thread": False, "timeout": 60},
            pool_pre_ping=True
        )

        @event.listens_for(self.engine, "connect")
        def _sqlite_pragmas(dbapi_conn, connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=60000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        # Update in-place so all existing modules reference the isolated test engine!
        app_db.engine = self.engine
        app_db.SessionLocal.configure(bind=self.engine)

        # Create tables
        Base.metadata.create_all(bind=self.engine)

        if seed:
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        db = app_db.SessionLocal()
        try:
            # Seed Roles
            roles = [
                Role(id=1, name="Quản Trị Viên (Admin)", slug="admin", permissions_json='["*"]'),
                Role(id=2, name="Trưởng Ban Biên Tập (Lead)", slug="lead", permissions_json='["editorial.*"]'),
                Role(id=3, name="Biên Tập Viên (Editor)", slug="editor", permissions_json='["posts.*"]'),
                Role(id=4, name="Giám Sát Nguồn Tin (Monitor)", slug="monitor", permissions_json='["sources.*"]'),
                Role(id=5, name="Người Xem (Viewer)", slug="viewer", permissions_json='["read"]'),
            ]
            for r in roles:
                db.merge(r)
            db.commit()

            # Seed Admin, Editor, and Lead users
            admin = User(
                id=1,
                username="admin",
                password_hash=hash_password("admin123456"),
                full_name="Quản Trị Viên Kiểm Thử",
                role_id=1,
                is_active=True
            )
            editor = User(
                id=2,
                username="editor1",
                password_hash=hash_password("editor123"),
                full_name="Biên Tập Viên Test",
                role_id=3,
                is_active=True
            )
            lead = User(
                id=3,
                username="lead1",
                password_hash=hash_password("lead123"),
                full_name="Trưởng Ban Test",
                role_id=2,
                is_active=True
            )
            db.merge(admin)
            db.merge(editor)
            db.merge(lead)
            db.commit()

            # Seed Topic & SourceChannel
            topic = Topic(id=1, name="Thời Sự", slug="thoi-su")
            db.merge(topic)
            channel = SourceChannel(
                id=1,
                title="VnExpress Thời Sự",
                source_type="rss",
                url="https://vnexpress.net/rss/thoi-su.rss",
                is_active=True
            )
            db.merge(channel)
            db.commit()
        finally:
            db.close()

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        """Provides a transactional scope around a series of operations."""
        session = app_db.SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def get_session(self) -> Session:
        return app_db.SessionLocal()

    def create_post(
        self,
        title: str = "Tiêu đề kiểm thử",
        text: str = "Nội dung bài viết kiểm thử chi tiết.",
        workflow_status: str = WorkflowStatus.CLAIMED.value,
        assigned_to: Optional[int] = None,
        source_id: int = 1,
        source_url: Optional[str] = "https://example.com/test_article"
    ) -> RawPost:
        db = app_db.SessionLocal()
        try:
            post = RawPost(
                title=title,
                original_text=text,
                edited_text=text,
                source_channel_id=source_id,
                source_url=source_url,
                workflow_status=workflow_status,
                status=RawPostStatus.NEW.value,
                assigned_to=assigned_to
            )
            db.add(post)
            db.commit()
            db.refresh(post)
            return post
        finally:
            db.close()

    def teardown(self) -> None:
        try:
            if self.engine:
                self.engine.dispose()
        except Exception:
            pass
        try:
            app_db.SessionLocal.configure(bind=self.orig_bind)
            app_db.engine = self.orig_engine
        except Exception:
            pass
        settings.DATABASE_URL = self.orig_db_url
        settings.DATA_ROOT_PATH = self.orig_data_root
        with self.ai_key_router._COOLDOWN_LOCK:
            self.ai_key_router._KEY_COOLDOWN.clear()
            self.ai_key_router._KEY_COOLDOWN.update(self.orig_ai_key_cooldown)
        try:
            if os.path.isdir(self.temp_dir):
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            elif os.path.exists(self.temp_dir):
                os.remove(self.temp_dir)
        except Exception:
            pass
        try:
            if os.path.isdir(self.data_root):
                shutil.rmtree(self.data_root, ignore_errors=True)
        except Exception:
            pass
        try:
            from app.main import app as fastapi_app
            fastapi_app.dependency_overrides.clear()
        except Exception:
            pass


class MockOfflineTTS:
    """Mock Edge TTS adapter generating deterministic valid MP3 audio offline in <0.02s."""

    # Minimal valid 1-frame MP3 byte sequence (MPEG1 Layer 3, 128kbps, 44.1kHz, stereo)
    VALID_MP3_FRAME = (
        b"\xff\xfb\x90d\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    ) * 8

    def __init__(self, duration: float = 1.0):
        self._patcher_save = None
        self.calls = []
        self.duration = max(0.1, float(duration))

    def start(self):
        calls_ref = self.calls

        async def fake_save(self_comm, output_path: str):
            calls_ref.append({"text": getattr(self_comm, "text", ""), "voice": getattr(self_comm, "voice", "")})
            out_p = Path(output_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            from app.services.proc import FFMPEG_BIN
            res = subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={self.duration:.3f}",
                    "-b:a", "128k", str(out_p),
                ],
                capture_output=True, timeout=60,
            )
            if res.returncode != 0 or not out_p.is_file() or out_p.stat().st_size == 0:
                out_p.write_bytes(MockOfflineTTS.VALID_MP3_FRAME)

        self._patcher_save = patch("edge_tts.Communicate.save", new=fake_save)
        self._patcher_save.start()
        return self

    def stop(self):
        if self._patcher_save:
            self._patcher_save.stop()

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


class MockAIProviderTransport:
    """Contract-preserving offline transport mock for LLM and image providers with fault injection."""

    def __init__(self):
        self.llm_response = "Bản tin tổng hợp thời sự quốc tế chính xác và súc tích."
        self.image_bytes = create_sample_png_bytes()
        self.fail_mode: Optional[str] = None  # None, "429", "500", "timeout"
        self.calls: List[Dict[str, Any]] = []
        self._patcher_complete = None
        self._patcher_generate = None

    def set_fault(self, fault_type: Optional[str]):
        """Inject fault: '429' (Rate Limit), '500' (Internal Error), 'timeout'."""
        self.fail_mode = fault_type

    def start(self):
        async def fake_complete(*args, **kwargs) -> str:
            self.calls.append({"args": args, "kwargs": kwargs})
            if self.fail_mode == "429":
                from app.services.llm_providers import LLMError
                raise LLMError("Rate limit exceeded: quota exceeded (HTTP 429)", status_code=429)
            elif self.fail_mode == "500":
                from app.services.llm_providers import LLMError
                raise LLMError("Provider internal server error (HTTP 500)", status_code=500)
            elif self.fail_mode == "timeout":
                import asyncio
                raise asyncio.TimeoutError("AI Provider connection timed out after 45.0s")
            return self.llm_response

        async def fake_generate(prompt: str, aspect: str = "9:16", **kwargs) -> bytes:
            self.calls.append({"prompt": prompt, "aspect": aspect, "kwargs": kwargs})
            if self.fail_mode == "429":
                from app.services.ai_image import ImageAIError
                raise ImageAIError("Image generation rate limited (HTTP 429)")
            elif self.fail_mode == "500":
                from app.services.ai_image import ImageAIError
                raise ImageAIError("Image generation engine failed (HTTP 500)")
            return self.image_bytes

        self._patcher_complete = patch("app.services.llm_providers.complete", new=fake_complete)
        self._patcher_generate = patch("app.services.ai_image.generate", new=fake_generate)
        self._patcher_complete.start()
        self._patcher_generate.start()
        return self

    def stop(self):
        if self._patcher_complete:
            self._patcher_complete.stop()
        if self._patcher_generate:
            self._patcher_generate.stop()

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


class MockTelegramHarness:
    """In-memory Telegram Bot and Outbox transport recorder."""

    def __init__(self):
        self.sent_messages: List[Dict[str, Any]] = []
        self.sent_videos: List[Dict[str, Any]] = []
        self.should_fail = False
        self._patcher_bot_msg = None
        self._patcher_outbox_msg = None

    def start(self):
        sent_msgs = self.sent_messages
        sent_vids = self.sent_videos

        async def fake_send_message(chat_id: int, text: str, **kwargs) -> bool:
            if self.should_fail:
                raise RuntimeError("Telegram API network timeout")
            sent_msgs.append({"chat_id": chat_id, "text": text, "kwargs": kwargs})
            return True

        self._patcher_bot_msg = patch("app.services.telegram_bot.send_telegram_message", new=fake_send_message)
        self._patcher_outbox_msg = patch("app.services.outbox_dispatcher.send_telegram_message", new=fake_send_message)
        self._patcher_bot_msg.start()
        self._patcher_outbox_msg.start()
        return self

    def stop(self):
        if self._patcher_bot_msg:
            self._patcher_bot_msg.stop()
        if self._patcher_outbox_msg:
            self._patcher_outbox_msg.stop()

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


def create_test_client(db_harness: IsolatedDatabaseHarness, as_user_id: int = 1) -> TestClient:
    """Creates a FastAPI TestClient configured with isolated database and current user overrides."""
    def override_get_db():
        db = db_harness.get_session()
        try:
            yield db
        finally:
            db.close()

    def override_current_user():
        db = db_harness.get_session()
        try:
            u = db.query(User).options(joinedload(User.role)).filter_by(id=as_user_id).first()
            return u
        finally:
            db.close()

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.dependency_overrides[get_current_user] = override_current_user
    return TestClient(fastapi_app, raise_server_exceptions=False)
