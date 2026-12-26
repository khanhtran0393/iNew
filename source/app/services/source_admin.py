import logging
from typing import Optional, Dict, Any
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import SourceChannel
from app.services.integrity_migration import is_historical_placeholder
from sqlalchemy import inspect, text

logger = logging.getLogger("ak_news.source_admin")


def _set_state(db, source, active, deleted):
    # Keep original and adapted schemas coherent without changing article rows.
    columns = {c["name"] for c in inspect(db.get_bind()).get_columns("source_channels")}
    values = {key: bool(active) for key in ("enabled", "is_active") if key in columns}
    if "is_deleted" in columns:
        values["is_deleted"] = bool(deleted)
    db.execute(text("UPDATE source_channels SET " + ",".join(f'"{key}"=:{key}' for key in values) + " WHERE id=:source_id"), {**values, "source_id": source.id})
    db.expire(source)


def remove_source(source_id: int, *, db: Optional[Session] = None) -> bool:
    owned_session = db is None
    db = db or SessionLocal()
    try:
        sc = db.query(SourceChannel).filter(SourceChannel.id == source_id).first()
        if sc:
            _set_state(db, sc, active=False, deleted=True)
            db.commit()
            logger.info(f"Source channel #{source_id} archived; all articles/media/history retained.")
            return True
        return False
    finally:
        if owned_session:
            db.close()


def restore_if_deleted(db: Session, source_id: int) -> bool:
    sc = db.query(SourceChannel).filter(SourceChannel.id == source_id).first()
    if sc and not sc.is_active:
        if is_historical_placeholder(db, "source_channels", source_id):
            raise ValueError("Nguồn lưu trữ không còn thông tin gốc. Hãy thêm nguồn mới có địa chỉ đã xác minh.")
        _set_state(db, sc, active=True, deleted=False)
        db.commit()
        logger.info(f"Source channel #{source_id} ({sc.title}) restored to active state.")
        return True
    return False


def toggle_source(db: Session, source_id: int) -> Optional[bool]:
    sc = db.query(SourceChannel).filter(SourceChannel.id == source_id).first()
    if sc:
        if is_historical_placeholder(db, "source_channels", source_id):
            raise ValueError("Bản ghi này chỉ giữ liên kết lịch sử, không phải nguồn có thể bật lại. Hãy thêm nguồn mới.")
        _set_state(db, sc, active=not sc.is_active, deleted=False)
        db.commit()
        logger.info(f"Source channel #{source_id} toggled to is_active={sc.is_active}")
        return sc.is_active
    return None


def set_source_priority(db: Session, source_id: int, priority: str) -> bool:
    sc = db.query(SourceChannel).filter(SourceChannel.id == source_id).first()
    if sc:
        sc.priority = priority.upper()
        db.commit()
        return True
    return False
