"""Persist Telegram groups detected when the editorial bot is added."""

from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import AppSetting, EditorialGroup

logger = logging.getLogger("ak_news.telegram_groups")

DETECTED_GROUPS_SETTING = "telegram_detected_groups"


def _read(db: Session) -> List[Dict[str, Any]]:
    row = db.query(AppSetting).filter_by(key=DETECTED_GROUPS_SETTING).first()
    if not row or not row.value:
        return []
    try:
        raw = json.loads(row.value)
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []

    groups: List[Dict[str, Any]] = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            chat_id = int(item.get("chat_id"))
        except (TypeError, ValueError):
            continue
        if not chat_id or chat_id in seen:
            continue
        seen.add(chat_id)
        groups.append({
            "chat_id": chat_id,
            "title": str(item.get("title") or "").strip(),
            "username": str(item.get("username") or "").strip() or None,
            "detected_at": str(item.get("detected_at") or ""),
        })
    return groups


def _write(db: Session, groups: List[Dict[str, Any]]) -> None:
    encoded = json.dumps(groups, ensure_ascii=False)
    row = db.query(AppSetting).filter_by(key=DETECTED_GROUPS_SETTING).first()
    if row is None:
        db.add(AppSetting(key=DETECTED_GROUPS_SETTING, value=encoded))
    else:
        row.value = encoded


def list_detected_groups(db: Session) -> List[Dict[str, Any]]:
    """Return pending group chats that are not already configured."""
    configured = {
        int(chat_id)
        for (chat_id,) in db.query(EditorialGroup.telegram_chat_id).all()
        if chat_id is not None
    }
    groups = [item for item in _read(db) if item["chat_id"] not in configured]
    groups.sort(key=lambda item: item.get("detected_at") or "", reverse=True)
    return groups


def record_detected_group(
    chat_id: int,
    title: Optional[str] = None,
    username: Optional[str] = None,
    *,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Record a newly joined group using the existing AppSetting store."""
    own_db = db is None
    session = db or SessionLocal()
    try:
        normalized_id = int(chat_id)
        if not normalized_id:
            raise ValueError("Telegram chat ID không hợp lệ")
        groups = _read(session)
        configured = session.query(EditorialGroup.telegram_chat_id).filter(
            EditorialGroup.telegram_chat_id == normalized_id
        ).first()
        if configured:
            groups = [item for item in groups if item["chat_id"] != normalized_id]
            _write(session, groups)
            if own_db:
                session.commit()
            else:
                session.flush()
            return {
                "chat_id": normalized_id,
                "title": str(title or "").strip(),
                "username": str(username or "").strip() or None,
            }

        clean_title = str(title or "").strip()
        clean_username = str(username or "").strip().lstrip("@") or None
        found = next((item for item in groups if item["chat_id"] == normalized_id), None)
        if found is None:
            found = {
                "chat_id": normalized_id,
                "title": clean_title,
                "username": clean_username,
                "detected_at": datetime.now(timezone.utc).isoformat(),
            }
            groups.append(found)
        else:
            if clean_title:
                found["title"] = clean_title
            if clean_username:
                found["username"] = clean_username
        _write(session, groups)
        if own_db:
            session.commit()
        else:
            session.flush()
        return dict(found)
    except Exception:
        if own_db:
            session.rollback()
        raise
    finally:
        if own_db:
            session.close()


def discard_detected_group(chat_id: int, *, db: Session) -> None:
    """Remove a pending group after it is connected to a topic."""
    normalized_id = int(chat_id)
    groups = [item for item in _read(db) if item["chat_id"] != normalized_id]
    _write(db, groups)
    db.flush()
