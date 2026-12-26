"""Reconciled local availability used by paginated source-media queries.

This is disposable metadata: original media paths remain authoritative. Remote
URLs are classified without disk access, while local paths are checked again
after a short interval so changes outside the app become visible as well.
"""
from datetime import datetime, timedelta, timezone
import threading

from sqlalchemy import Boolean, Column, DateTime, Integer, Text, or_
from sqlalchemy.schema import CreateTable, CreateIndex

from app.config import resolve_media_path
from app.database import Base
from app.models import MediaItem


class MediaAvailability(Base):
    __tablename__ = "media_availability"
    media_id = Column(Integer, primary_key=True)
    raw_path = Column(Text, nullable=False)
    available = Column(Boolean, nullable=False, index=True)
    checked_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)


_catalog_lock = threading.RLock()


def refresh_availability(db):
    """Reconcile changed/new/expired paths, then let callers filter in SQL."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with _catalog_lock:
        # SQLite IF NOT EXISTS is atomic across processes; check-then-create is not.
        db.execute(CreateTable(MediaAvailability.__table__, if_not_exists=True))
        for index in MediaAvailability.__table__.indexes:
            db.execute(CreateIndex(index, if_not_exists=True))
        stale = (
            db.query(MediaItem.id, MediaItem.file_path)
            .outerjoin(MediaAvailability, MediaAvailability.media_id == MediaItem.id)
            .filter(or_(MediaAvailability.media_id.is_(None),
                        MediaAvailability.raw_path != MediaItem.file_path,
                        MediaAvailability.expires_at <= now))
            .all()
        )
        rows = []
        for media_id, raw_path in stale:
            raw_path = str(raw_path or "")
            remote = raw_path.lstrip().lower().startswith(("http://", "https://"))
            available = False if remote else resolve_media_path(raw_path, media_only=True) is not None
            rows.append(dict(media_id=media_id, raw_path=raw_path, available=available,
                             checked_at=now, expires_at=now + timedelta(seconds=3600 if remote else 5)))
        if rows and db.get_bind().dialect.name == 'sqlite':
            from sqlalchemy.dialects.sqlite import insert
            # A single parameterized upsert uses executemany without building
            # a statement per file or hitting SQLite's bind parameter limit.
            table = MediaAvailability.__table__
            statement = insert(table)
            db.execute(statement.on_conflict_do_update(
                index_elements=[table.c.media_id],
                set_={c.name: statement.excluded[c.name] for c in table.c if not c.primary_key},
            ), rows)
        else:
            for values in rows:
                db.merge(MediaAvailability(**values))
        # Remove disposable entries left behind by library deletion.
        db.query(MediaAvailability).filter(
            ~MediaAvailability.media_id.in_(db.query(MediaItem.id))
        ).delete(synchronize_session=False)
        db.commit()
    return len(stale)
