import os
import json
from pathlib import Path
from datetime import datetime, timezone
from enum import Enum
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from sqlalchemy import (
    BigInteger, Boolean, DateTime, Float, ForeignKey,
    Integer, String, Text, UniqueConstraint, event as sa_event,
    select as sa_select, insert as sa_insert, update as sa_update, delete as sa_delete
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym, object_session
from sqlalchemy.ext.hybrid import hybrid_property
from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RawPostStatus(str, Enum):
    NEW = "new"
    DUPLICATE = "duplicate"
    READY = "ready"
    REJECTED = "rejected"


class WorkflowStatus(str, Enum):
    NEW = "new"
    CLAIMED = "claimed"
    VERIFYING = "verifying"
    EDITING = "editing"
    REVIEWING = "reviewing"
    APPROVED = "approved"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    ARCHIVED = "archived"
    REJECTED = "rejected"
    PENDING = "pending"


class RoleSlug(str, Enum):
    ADMIN = "admin"
    LEAD = "lead"
    EDITOR = "editor"
    MONITOR = "monitor"
    VIEWER = "viewer"


class MediaType(str, Enum):
    PHOTO = "photo"
    VIDEO = "video"
    DOCUMENT = "document"
    UNKNOWN = "unknown"


class MediaOrigin(str, Enum):
    SOURCE = "source"
    MANUAL = "manual"


class OutboxStatus(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class Role(Base):
    __tablename__ = "roles"

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    slug: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    permissions_json: Mapped[str] = mapped_column(Text, default="[]")
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    users: Mapped[List["User"]] = relationship("User", back_populates="role")

    def __eq__(self, other):
        if isinstance(other, str):
            return self.slug == other or self.name == other
        return super().__eq__(other)

    def __str__(self):
        return self.slug or self.name

    @property
    def permissions(self) -> List[str]:
        try:
            return json.loads(self.permissions_json or "[]")
        except Exception:
            return []


class User(Base):
    __tablename__ = "users"

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_id: Mapped[int] = mapped_column(Integer, ForeignKey("roles.id"), nullable=False)
    telegram_id: Mapped[Optional[int]] = mapped_column("telegram_user_id", BigInteger, unique=True, nullable=True)
    telegram_user_id = synonym("telegram_id")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_login: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    role: Mapped["Role"] = relationship("Role", back_populates="users")
    assigned_posts: Mapped[List["RawPost"]] = relationship("RawPost", back_populates="assigned_user")

    @property
    def role_slug(self) -> str:
        return self.role.slug if self.role else ""

    @property
    def is_admin(self) -> bool:
        return self.role_slug == "admin"

    @property
    def is_lead(self) -> bool:
        return self.role_slug in ("admin", "lead")

    @property
    def is_editor(self) -> bool:
        return self.role_slug in ("admin", "lead", "editor")


class Topic(Base):
    __tablename__ = "topics"

    color: Mapped[str] = mapped_column(String(16), default="#3b82f6")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    topic_sources: Mapped[List["TopicSource"]] = relationship("TopicSource", back_populates="topic", cascade="all, delete-orphan")


class SourceChannel(Base):
    __tablename__ = "source_channels"

    last_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    enabled = synonym("is_active")
    source_identifier = synonym("url")
    storage_quota_mb = synonym("quota_mb")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[str] = mapped_column(String(50), default="telegram")  # telegram, rss, web
    url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    rss_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    telegram_channel_id: Mapped[Optional[int]] = mapped_column(BigInteger, index=True, nullable=True)
    is_active: Mapped[bool] = mapped_column("enabled", Boolean, default=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    quota_mb: Mapped[Optional[int]] = mapped_column("storage_quota_mb", Integer, nullable=True)
    _stored_used_bytes: Mapped[int] = mapped_column("current_storage_bytes", BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    priority: Mapped[str] = mapped_column(String(50), default="NORMAL")
    last_fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    topic_sources: Mapped[List["TopicSource"]] = relationship("TopicSource", back_populates="source_channel", cascade="all, delete-orphan")
    posts: Mapped[List["RawPost"]] = relationship("RawPost", back_populates="source_channel")

    def __init__(self, *args, **kwargs):
        username = kwargs.get("username")
        if "used_storage_bytes" in kwargs:
            kwargs["_stored_used_bytes"] = kwargs.pop("used_storage_bytes")
        if username and not kwargs.get("url"):
            kwargs["url"] = f"https://t.me/{username.lstrip('@')}"
        elif not username and kwargs.get("url") and "t.me/" in kwargs.get("url"):
            parts = kwargs["url"].rstrip("/").split("/")
            if parts:
                kwargs["username"] = parts[-1].lstrip("@")
        super().__init__(*args, **kwargs)

    @property
    def used_storage_bytes(self) -> int:
        return int((self.used_mb or 0.0) * 1024 * 1024)

    @property
    def topics(self):
        return [ts.topic for ts in self.topic_sources if ts.topic]

    @hybrid_property
    def used_mb(self) -> float:
        return float(self._stored_used_bytes or 0) / (1024 * 1024)

    @used_mb.setter
    def used_mb(self, value: float) -> None:
        self._stored_used_bytes = int(float(value or 0) * 1024 * 1024)

    @used_mb.expression
    def used_mb(cls):
        return cls._stored_used_bytes / float(1024 * 1024)


class TopicSource(Base):
    __tablename__ = "topic_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    topic_id: Mapped[int] = mapped_column(Integer, ForeignKey("topics.id", ondelete="CASCADE"), nullable=False)
    source_channel_id: Mapped[int] = mapped_column(Integer, ForeignKey("source_channels.id", ondelete="CASCADE"), nullable=False)

    topic: Mapped["Topic"] = relationship("Topic", back_populates="topic_sources")
    source_channel: Mapped["SourceChannel"] = relationship("SourceChannel", back_populates="topic_sources")


class EditorialGroup(Base):
    __tablename__ = "editorial_groups"

    topic_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("topics.id"), nullable=True)

    name = synonym("title")
    enabled = synonym("is_active")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column("name", String(255), nullable=False)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    is_active: Mapped[bool] = mapped_column("enabled", Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class RawPost(Base):
    __tablename__ = "raw_posts"

    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    received_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    embedding: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    duplicate_of_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ai_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_translation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_video_script: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    _stored_has_media: Mapped[bool] = mapped_column("has_media", Boolean, default=False)
    _stored_media_count: Mapped[int] = mapped_column("media_count", Integer, default=0)
    _stored_source_deleted: Mapped[bool] = mapped_column("is_source_deleted", Boolean, default=False)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_channel_id: Mapped[Optional[int]] = mapped_column("source_id", Integer, ForeignKey("source_channels.id"), nullable=True)
    channel_message_id: Mapped[Optional[int]] = mapped_column("telegram_message_id", BigInteger, index=True, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    original_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    edited_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    text_hash: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    media_group_id: Mapped[Optional[str]] = mapped_column("telegram_grouped_id", String(100), index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default=RawPostStatus.NEW.value, index=True)
    workflow_status: Mapped[str] = mapped_column(String(50), default=WorkflowStatus.NEW.value, index=True)
    assigned_to: Mapped[Optional[int]] = mapped_column("assigned_user_id", Integer, ForeignKey("users.id"), nullable=True)
    article_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    article_fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    article_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    editorial_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    published_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    is_source_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    normalized_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    published_at_source: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ingest_method: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    assigned_user_id = synonym("assigned_to")
    source_id = synonym("source_channel_id")
    telegram_message_id = synonym("channel_message_id")
    cleaned_text = synonym("original_text")
    raw_text = synonym("original_text")
    original_url = synonym("source_url")
    source = synonym("source_channel")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    @property
    def workflow_display_status(self) -> str:
        """Expose unassigned legacy incoming posts as new without rewriting stored values."""
        if self.status == RawPostStatus.DUPLICATE.value:
            return RawPostStatus.DUPLICATE.value
        if self.workflow_status == WorkflowStatus.CLAIMED.value and self.assigned_to is None and self.status == RawPostStatus.NEW.value:
            return WorkflowStatus.NEW.value
        return self.workflow_status

    @hybrid_property
    def has_media(self) -> bool:
        return bool(self._stored_has_media or (self.media_items and len(self.media_items) > 0))

    @has_media.setter
    def has_media(self, val: bool):
        self._stored_has_media = bool(val)

    @has_media.expression
    def has_media(cls):
        # Legacy rows may have a NULL flag. The negative filter must include
        # those rows when there is no attachment, just as the Python getter does.
        return cls._stored_has_media.is_(True) | cls.media_items.any()

    @property
    def media_count(self) -> int:
        return max(self._stored_media_count or 0, len(self.media_items) if self.media_items else 0)

    @media_count.setter
    def media_count(self, val: int):
        self._stored_media_count = int(val or 0)

    @hybrid_property
    def is_source_deleted(self) -> bool:
        return bool(self._stored_source_deleted) or bool(self.source_channel and getattr(self.source_channel, "is_deleted", False)) or bool(self.deleted_at is not None)

    @is_source_deleted.setter
    def is_source_deleted(self, val: bool):
        self._stored_source_deleted = bool(val)

    @is_source_deleted.expression
    def is_source_deleted(cls):
        return (cls._stored_source_deleted == True) | cls.deleted_at.isnot(None)

    @property
    def topic_id(self) -> Optional[int]:
        if self.source_channel and getattr(self.source_channel, "topic_sources", None):
            return self.source_channel.topic_sources[0].topic_id
        return None

    @property
    def resolved_text(self) -> str:
        """Nội dung tối ưu nhất để xử lý (AI, Video, Tóm tắt):
        1. edited_text: Nếu đã được biên tập viên chỉnh sửa
        2. article_text: Nếu đã bóc tách toàn văn bài báo thành công
        3. original_text / cleaned_text: Nội dung gốc ban đầu (từ RSS/Telegram)
        """
        return (self.edited_text or self.article_text or self.original_text or "").strip()

    dedupe_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=0.0)

    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    source_channel: Mapped[Optional["SourceChannel"]] = relationship("SourceChannel", back_populates="posts")
    assigned_user: Mapped[Optional["User"]] = relationship("User", back_populates="assigned_posts")
    media_items: Mapped[List["MediaItem"]] = relationship("MediaItem", back_populates="raw_post", cascade="all, delete-orphan")
    edit_histories: Mapped[List["RawPostEditHistory"]] = relationship("RawPostEditHistory", back_populates="raw_post", cascade="all, delete-orphan")
    audit_logs: Mapped[List["WorkflowAuditLog"]] = relationship("WorkflowAuditLog", back_populates="raw_post", cascade="all, delete-orphan")
    generated_videos: Mapped[List["GeneratedVideo"]] = relationship("GeneratedVideo", back_populates="raw_post", cascade="all, delete-orphan")


class MediaItem(Base):
    __tablename__ = "media_items"

    telegram_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    mime_type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    local_path = synonym("file_path")
    post_id = synonym("raw_post_id")
    file_size = synonym("file_size_bytes")
    url = synonym("remote_url")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_post_id: Mapped[int] = mapped_column(Integer, ForeignKey("raw_posts.id", ondelete="CASCADE"), nullable=False)
    media_type: Mapped[str] = mapped_column(String(50), default=MediaType.PHOTO.value)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    file_sha256: Mapped[Optional[str]] = mapped_column("sha256", String(64), index=True, nullable=True)
    file_size_bytes: Mapped[int] = mapped_column("file_size", BigInteger, default=0)
    origin: Mapped[str] = mapped_column(String(50), default=MediaOrigin.SOURCE.value)
    duration_seconds: Mapped[Optional[float]] = mapped_column("duration", Float, nullable=True)
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    remote_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    raw_post: Mapped["RawPost"] = relationship("RawPost", back_populates="media_items")

    def __init__(self, *args, **kwargs):
        remote_url = kwargs.get("remote_url")
        kwargs.pop("is_downloaded", None)
        fname = kwargs.pop("file_name", None)
        dur = kwargs.pop("duration", None)
        if remote_url and not kwargs.get("file_path"):
            kwargs["file_path"] = remote_url
        elif fname and not kwargs.get("file_path"):
            kwargs["file_path"] = fname
        if dur is not None and "duration_seconds" not in kwargs:
            kwargs["duration_seconds"] = dur
        super().__init__(*args, **kwargs)

    @property
    def file_name(self) -> str:
        return Path(self.file_path).name if self.file_path else ""

    @file_name.setter
    def file_name(self, value: str) -> None:
        if not self.file_path and value:
            self.file_path = value

    @property
    def duration(self) -> Optional[float]:
        return self.duration_seconds

    @duration.setter
    def duration(self, value: Optional[float]) -> None:
        self.duration_seconds = value


class RawPostEditHistory(Base):
    __tablename__ = "raw_post_edit_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_post_id: Mapped[int] = mapped_column(Integer, ForeignKey("raw_posts.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    old_text: Mapped[Optional[str]] = mapped_column("previous_text", Text, nullable=True)
    new_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column("edited_at", DateTime, default=_utcnow)

    raw_post: Mapped["RawPost"] = relationship("RawPost", back_populates="edit_histories")


class WorkflowAuditLog(Base):
    __tablename__ = "workflow_audit_logs"

    notes = synonym("note")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_post_id: Mapped[int] = mapped_column(Integer, ForeignKey("raw_posts.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    from_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    to_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    note: Mapped[Optional[str]] = mapped_column("notes", Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    raw_post: Mapped["RawPost"] = relationship("RawPost", back_populates="audit_logs")


class OutboxNotification(Base):
    __tablename__ = "outbox_notifications"

    editorial_group_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("editorial_groups.id"), nullable=True)
    message_payload_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_telegram_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    raw_post_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("raw_posts.id"), nullable=True)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default=OutboxStatus.PENDING.value)
    retry_count: Mapped[int] = mapped_column("attempts", Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    key: Mapped[str] = mapped_column(String(150), primary_key=True, unique=True, nullable=False, index=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


def _parse_dt(val: Any) -> Optional[datetime]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        try:
            s = val.strip()
            if s.endswith("Z"):
                s = s[:-1]
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            return None
    return None


def _dt_to_iso(val: Any) -> Optional[str]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _find_app_setting_in_session(sess, meta_key: str) -> Optional["AppSetting"]:
    for obj in list(sess.new):
        if isinstance(obj, AppSetting) and obj.key == meta_key:
            return obj
    with sess.no_autoflush:
        return sess.query(AppSetting).filter_by(key=meta_key).first()


def _read_meta_dict(obj: Any, prefix: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
    data = dict(defaults)
    obj_id = getattr(obj, "id", None)
    if obj_id is not None:
        meta_key = f"{prefix}:{obj_id}"
        sess = object_session(obj)
        row_val = None
        try:
            if sess is not None:
                row = _find_app_setting_in_session(sess, meta_key)
                if row is not None:
                    row_val = row.value
            else:
                from app.database import SessionLocal
                tmp_db = SessionLocal()
                try:
                    row = tmp_db.query(AppSetting).filter_by(key=meta_key).first()
                    if row is not None:
                        row_val = row.value
                finally:
                    tmp_db.close()
        except Exception:
            row_val = None
        if row_val:
            try:
                parsed = json.loads(row_val)
                if isinstance(parsed, dict):
                    data.update(parsed)
            except Exception:
                pass
    pending = obj.__dict__.get("_pending_meta")
    if isinstance(pending, dict):
        data.update(pending)
    return data


def _write_meta_dict(obj: Any, prefix: str, updates: Dict[str, Any], defaults: Dict[str, Any]) -> None:
    obj_id = getattr(obj, "id", None)
    if obj_id is None:
        pending = obj.__dict__.setdefault("_pending_meta", {})
        pending.update(updates)
        return

    meta_key = f"{prefix}:{obj_id}"
    sess = object_session(obj)
    if sess is not None:
        try:
            row = _find_app_setting_in_session(sess, meta_key)
            current = dict(defaults)
            if row is not None and row.value:
                try:
                    parsed = json.loads(row.value)
                    if isinstance(parsed, dict):
                        current.update(parsed)
                except Exception:
                    pass
            current.update(updates)
            encoded = json.dumps(current, ensure_ascii=False)
            if row is None:
                sess.add(AppSetting(key=meta_key, value=encoded))
            else:
                row.value = encoded
            return
        except Exception:
            pass

    try:
        from app.database import SessionLocal
        tmp_db = SessionLocal()
        try:
            row = tmp_db.query(AppSetting).filter_by(key=meta_key).first()
            current = dict(defaults)
            if row is not None and row.value:
                try:
                    parsed = json.loads(row.value)
                    if isinstance(parsed, dict):
                        current.update(parsed)
                except Exception:
                    pass
            current.update(updates)
            encoded = json.dumps(current, ensure_ascii=False)
            if row is None:
                tmp_db.add(AppSetting(key=meta_key, value=encoded))
            else:
                row.value = encoded
            tmp_db.commit()
        except Exception:
            tmp_db.rollback()
        finally:
            tmp_db.close()
    except Exception:
        pass


def _flush_pending_meta_on_insert(connection, target: Any, prefix: str, defaults: Dict[str, Any]) -> None:
    pending = target.__dict__.pop("_pending_meta", None)
    if not pending or target.id is None:
        return
    meta_key = f"{prefix}:{target.id}"
    tbl = AppSetting.__table__
    try:
        existing = connection.execute(
            sa_select(tbl.c.id, tbl.c.value).where(tbl.c.key == meta_key)
        ).first()
        merged = dict(defaults)
        if existing and existing[1]:
            try:
                parsed = json.loads(existing[1])
                if isinstance(parsed, dict):
                    merged.update(parsed)
            except Exception:
                pass
        merged.update(pending)
        encoded = json.dumps(merged, ensure_ascii=False)
        now = _utcnow()
        if existing:
            connection.execute(
                sa_update(tbl).where(tbl.c.key == meta_key).values(value=encoded, updated_at=now)
            )
        else:
            connection.execute(
                sa_insert(tbl).values(key=meta_key, value=encoded, created_at=now, updated_at=now)
            )
    except Exception:
        pass


def _delete_meta_on_delete(connection, target: Any, prefix: str) -> None:
    if target.id is None:
        return
    meta_key = f"{prefix}:{target.id}"
    tbl = AppSetting.__table__
    try:
        connection.execute(sa_delete(tbl).where(tbl.c.key == meta_key))
    except Exception:
        pass


_AI_KEY_META_DEFAULTS: Dict[str, Any] = {
    "usage_count": 0,
    "priority": 1,
    "last_used_at": None,
    "last_test_status": None,
    "last_test_message": None,
    "topic_id": None,
    "custom_system_instruction": None,
}


class AiApiKey(Base):
    __tablename__ = "ai_api_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    label: Mapped[str] = mapped_column("name", String(128), nullable=False)
    name = synonym("label")
    api_key_encrypted: Mapped[str] = mapped_column("api_key", Text, nullable=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    purpose: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default="general")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failure_count: Mapped[int] = mapped_column(Integer, default=0)
    priority: Mapped[int] = mapped_column(Integer, default=1)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_test_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_test_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    topic_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("topics.id"), nullable=True)
    custom_system_instruction: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    topic: Mapped[Optional["Topic"]] = relationship("Topic")

    def __init__(self, *args, **kwargs):
        if "name" in kwargs and "label" not in kwargs:
            kwargs["label"] = kwargs.pop("name")
        else:
            kwargs.pop("name", None)
        if "topic" in kwargs:
            topic = kwargs.pop("topic")
            if topic is not None and "topic_id" not in kwargs:
                kwargs["topic_id"] = getattr(topic, "id", None)
        for name, value in _AI_KEY_META_DEFAULTS.items():
            kwargs.setdefault(name, value)
        kwargs["usage_count"] = int(kwargs["usage_count"] or 0)
        kwargs["priority"] = int(1 if kwargs["priority"] is None else kwargs["priority"])
        if kwargs.get("last_used_at") is not None:
            kwargs["last_used_at"] = _parse_dt(kwargs["last_used_at"])
        super().__init__(*args, **kwargs)


@sa_event.listens_for(AiApiKey, "after_insert")
def _ai_api_key_after_insert(mapper, connection, target):
    _flush_pending_meta_on_insert(connection, target, "ai_key_meta", _AI_KEY_META_DEFAULTS)


@sa_event.listens_for(AiApiKey, "after_delete")
def _ai_api_key_after_delete(mapper, connection, target):
    _delete_meta_on_delete(connection, target, "ai_key_meta")


class AiTaskRoute(Base):
    __tablename__ = "ai_task_routes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_code: Mapped[str] = mapped_column("task", String(100), nullable=False)
    task = synonym("task_code")
    ai_key_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("ai_api_keys.id", ondelete="CASCADE"), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=1)
    provider: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    custom_system_instruction: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


_AI_USAGE_META_DEFAULTS: Dict[str, Any] = {
    "raw_post_id": None,
    "media_item_id": None,
    "ai_key_id": None,
    "action": None,
    "status": "done",
    "success": True,
    "input_chars": 0,
    "output_chars": 0,
    "output_text": None,
    "error_message": None,
    "result_file": None,
}


class AiUsageLog(Base):
    __tablename__ = "ai_usage_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    provider: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    task: Mapped[str] = mapped_column(String(100), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    raw_post_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    media_item_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="done")
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    input_chars: Mapped[int] = mapped_column(Integer, default=0)
    output_chars: Mapped[int] = mapped_column(Integer, default=0)
    output_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_file: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)

    def __init__(self, *args, **kwargs):
        if "action" in kwargs and "task" not in kwargs:
            kwargs["task"] = kwargs["action"]
        elif "task" in kwargs and "action" not in kwargs:
            kwargs["action"] = kwargs["task"]
        for name, value in _AI_USAGE_META_DEFAULTS.items():
            if name != "action":
                kwargs.setdefault(name, value)
        kwargs["input_chars"] = int(kwargs["input_chars"] or 0)
        kwargs["output_chars"] = int(kwargs["output_chars"] or 0)
        kwargs["success"] = bool(kwargs["success"])
        super().__init__(*args, **kwargs)


@sa_event.listens_for(AiUsageLog, "after_insert")
def _ai_usage_log_after_insert(mapper, connection, target):
    _flush_pending_meta_on_insert(connection, target, "ai_usage_meta", _AI_USAGE_META_DEFAULTS)


@sa_event.listens_for(AiUsageLog, "after_delete")
def _ai_usage_log_after_delete(mapper, connection, target):
    _delete_meta_on_delete(connection, target, "ai_usage_meta")


class PublishTarget(Base):
    __tablename__ = "publish_targets"

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    access_token = synonym("access_token_encrypted")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(50), nullable=False)  # facebook, telegram, tiktok, youtube
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    target_id: Mapped[str] = mapped_column(String(255), nullable=False)
    access_token_encrypted: Mapped[Optional[str]] = mapped_column("access_token", Text, nullable=True)
    extra_config: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PublishLog(Base):
    __tablename__ = "publish_logs"

    platform_post_id = synonym("external_post_id")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    publish_target_id: Mapped[int] = mapped_column(Integer, ForeignKey("publish_targets.id"), nullable=False)
    raw_post_id: Mapped[int] = mapped_column(Integer, ForeignKey("raw_posts.id"), nullable=False)
    external_post_id: Mapped[Optional[str]] = mapped_column("platform_post_id", String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    published_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SystemMetric(Base):
    __tablename__ = "system_metrics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column("sampled_at", DateTime, default=_utcnow, index=True)
    sampled_at = synonym("created_at")
    cpu_percent: Mapped[float] = mapped_column(Float, default=0.0)
    rss_mb: Mapped[float] = mapped_column(Float, default=0.0)
    memory_rss_mb = synonym("rss_mb")
    read_iops: Mapped[float] = mapped_column(Float, default=0.0)
    write_iops: Mapped[float] = mapped_column(Float, default=0.0)
    disk_used_percent: Mapped[float] = mapped_column(Float, default=0.0)
    db_size_mb: Mapped[float] = mapped_column(Float, default=0.0)
    media_mb: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=0.0)
    posts_total: Mapped[int] = mapped_column(Integer, default=0)
    telegram_channels: Mapped[int] = mapped_column(Integer, default=0)
    telegram_connected: Mapped[bool] = mapped_column(Boolean, default=False)
    threads_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    metric_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    metric_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    def __init__(self, *args, **kwargs):
        if "metric_name" not in kwargs:
            for name in ("cpu_percent", "memory_rss_mb"):
                if name in kwargs:
                    kwargs["metric_name"] = name
                    kwargs["metric_value"] = float(kwargs[name] or 0.0)
                    break
        super().__init__(*args, **kwargs)


class ActionLog(Base):
    __tablename__ = "action_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    user: Mapped[Optional["User"]] = relationship("User")

    def __init__(self, *args, **kwargs):
        if "message" in kwargs and "details" not in kwargs:
            kwargs["details"] = kwargs.get("message")
        elif "details" in kwargs and "message" not in kwargs:
            kwargs["message"] = kwargs.get("details")
        super().__init__(*args, **kwargs)


class GeneratedVideo(Base):
    __tablename__ = "generated_videos"

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    file_path = synonym("output_path")
    hook_title = synonym("title")
    mode = synonym("video_type")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_post_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("raw_posts.id"), nullable=True)
    title: Mapped[str] = mapped_column("hook_title", String(255), nullable=False, default="Bản tin")
    output_path: Mapped[str] = mapped_column("file_path", String(500), nullable=False, default="")
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    voice_used: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="ready")
    video_type: Mapped[str] = mapped_column("mode", String(50), default="auto")
    script_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    raw_post: Mapped[Optional["RawPost"]] = relationship("RawPost", back_populates="generated_videos")


class VoiceProfile(Base):
    __tablename__ = "voice_profiles"

    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)



    name: Mapped[str] = mapped_column(String(150), nullable=False)

    created_by_user_id = synonym("created_by_id")

    ref_audio_path = synonym("reference_path")

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    speaker_name: Mapped[str] = mapped_column(String(150), nullable=False)
    gender: Mapped[str] = mapped_column(String(20), default="female")
    reference_path: Mapped[str] = mapped_column(String(500), nullable=False)
    reference_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    consent_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_shared: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def __init__(self, *args, **kwargs):
        if "name" in kwargs and "speaker_name" not in kwargs:
            kwargs["speaker_name"] = kwargs["name"]
        elif "speaker_name" in kwargs and "name" not in kwargs:
            kwargs["name"] = kwargs["speaker_name"]
        kwargs.setdefault("consent_note", "")
        super().__init__(*args, **kwargs)


class VoiceJob(Base):
    __tablename__ = "voice_jobs"



    audio_path = synonym("output_path")

    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    raw_post_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    progress: Mapped[Optional[int]] = mapped_column(Integer, default=0)

    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    voice_key: Mapped[str] = mapped_column(String(100), nullable=False)
    voice_label: Mapped[Optional[str]] = mapped_column(String(150), nullable=True, default="Giọng đọc")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    speed: Mapped[float] = mapped_column(Float, default=1.0)
    expressiveness: Mapped[float] = mapped_column(Float, default=1.0)
    status: Mapped[str] = mapped_column(String(50), default="queued")
    output_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    render_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class LipsyncJob(Base):
    __tablename__ = "lipsync_jobs"

    mode: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    raw_post_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    render_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_media_path: Mapped[str] = mapped_column(String(500), nullable=False)
    audio_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, default="")
    talking_photo: Mapped[bool] = mapped_column(Boolean, default=True)
    layout: Mapped[str] = mapped_column(String(50), default="pip_bottom_right")
    engine: Mapped[str] = mapped_column(String(50), default="local")
    status: Mapped[str] = mapped_column(String(50), default="queued")
    output_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

# Aliases for backward compatibility
RawPostMedia = MediaItem


# The 1.0.6 physical names are canonical. Keep source-era columns additive and
# synchronized for databases created by the reconstructed application.
_SCHEMA_106_ALIASES = {
    "users": {"telegram_user_id": "telegram_id"},
    "source_channels": {"enabled": "is_active", "storage_quota_mb": "quota_mb", "current_storage_bytes": "used_mb"},
    "editorial_groups": {"name": "title", "enabled": "is_active"},
    "raw_posts": {"source_id": "source_channel_id", "telegram_message_id": "channel_message_id", "telegram_grouped_id": "media_group_id", "assigned_user_id": "assigned_to"},
    "media_items": {"sha256": "file_sha256", "file_size": "file_size_bytes", "duration": "duration_seconds"},
    "raw_post_edit_history": {"previous_text": "old_text", "edited_at": "created_at"},
    "workflow_audit_logs": {"notes": "note"},
    "outbox_notifications": {"attempts": "retry_count"},
    "ai_api_keys": {"name": "label", "api_key": "api_key_encrypted"},
    "ai_task_routes": {"task": "task_code"},
    "publish_targets": {"access_token": "access_token_encrypted"},
    "publish_logs": {"platform_post_id": "external_post_id"},
    "system_metrics": {"sampled_at": "created_at"},
    "generated_videos": {"hook_title": "title", "file_path": "output_path", "mode": "video_type"},
}


def _sync_schema_106_aliases(mapper, connection, target):
    from sqlalchemy import inspect as sa_inspect
    state = sa_inspect(target)
    if state.pending:
        for prop in mapper.column_attrs:
            column = prop.columns[0]
            if getattr(target, prop.key, None) is None and column.default is not None:
                if column.default.is_scalar:
                    setattr(target, prop.key, column.default.arg)
                elif column.default.is_callable and isinstance(column.type, DateTime):
                    setattr(target, prop.key, _utcnow())
    if isinstance(target, RawPostEditHistory) and target.old_text is None:
        target.old_text = ""
    if isinstance(target, AiTaskRoute):
        if target.ai_key_id is None and target.custom_system_instruction:
            try:
                ref = json.loads(target.custom_system_instruction).get("primary_key_id")
                if ref is not None:
                    valid = connection.execute(sa_select(AiApiKey.id).where(AiApiKey.id == int(ref))).scalar_one_or_none()
                    if valid is not None:
                        target.ai_key_id = valid
            except (ValueError, TypeError, AttributeError):
                pass
        if target.ai_key_id is not None and target.provider is None:
            target.provider = connection.execute(sa_select(AiApiKey.provider).where(AiApiKey.id == target.ai_key_id)).scalar_one_or_none()
    if isinstance(target, LipsyncJob) and target.mode is None:
        target.mode = "talking_photo" if target.talking_photo else "video_lipsync"
    if isinstance(target, MediaItem) and target.telegram_message_id is None and target.raw_post_id is not None:
        target.telegram_message_id = connection.execute(sa_select(RawPost.channel_message_id).where(RawPost.id == target.raw_post_id)).scalar_one_or_none()
    if isinstance(target, OutboxNotification):
        if target.editorial_group_id is not None and target.target_chat_id is None:
            chat = connection.execute(sa_select(EditorialGroup.telegram_chat_id).where(EditorialGroup.id == target.editorial_group_id)).scalar_one_or_none()
            target.target_chat_id = chat
        if target.message_payload_json is None and isinstance(target.text, str):
            target.message_payload_json = json.dumps({"text": target.text}, ensure_ascii=False)
        elif target.message_payload_json:
            try:
                payload = json.loads(target.message_payload_json)
                if isinstance(payload, dict) and isinstance(payload.get("text"), str):
                    if target.text is None:
                        target.text = payload["text"]
                    elif state.attrs.text.history.has_changes():
                        payload["text"] = target.text
                        target.message_payload_json = json.dumps(payload, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
    if isinstance(target, SystemMetric) and target.metric_name:
        name = "rss_mb" if target.metric_name == "memory_rss_mb" else target.metric_name
        if name in {"cpu_percent", "rss_mb", "read_iops", "write_iops", "disk_used_percent", "db_size_mb", "media_mb", "posts_total", "telegram_channels", "threads_count"} and target.metric_value is not None:
            setattr(target, name, target.metric_value)
    for canonical, legacy in _SCHEMA_106_ALIASES.get(mapper.local_table.name, {}).items():
        prop = mapper.get_property_by_column(mapper.local_table.c[canonical])
        value = getattr(target, prop.key)
        if mapper.local_table.name == "source_channels" and canonical == "current_storage_bytes":
            value = float(value or 0) / (1024 * 1024)
        if state.pending or state.attrs[prop.key].history.has_changes():
            setattr(target, "_schema106_" + legacy, value)


for _model_mapper in list(Base.registry.mappers):
    _model_class = _model_mapper.class_
    for _canonical, _legacy in _SCHEMA_106_ALIASES.get(_model_mapper.local_table.name, {}).items():
        _type = _model_mapper.local_table.c[_canonical].type.copy()
        if _model_mapper.local_table.name == "source_channels" and _legacy == "used_mb":
            _type = Float()
        setattr(_model_class, "_schema106_" + _legacy, mapped_column(_legacy, _type, nullable=True))
    sa_event.listen(_model_class, "before_insert", _sync_schema_106_aliases)
    sa_event.listen(_model_class, "before_update", _sync_schema_106_aliases)


@sa_event.listens_for(User, "before_insert")
def _allocate_user_identity(mapper, connection, target):
    from app.services.user_accounts import reserve_user_id
    target.id = reserve_user_id(connection, allocate=True, requested_id=target.id)
