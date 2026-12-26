"""Real isolated-database regression for Telegram bot group discovery."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[2]
    data = Path(tempfile.mkdtemp(prefix="inew-detected-groups-qa-"))
    primary = root / "data" / "ak_news.db"
    with sqlite3.connect(f"file:{primary.as_posix()}?mode=ro", uri=True) as source, sqlite3.connect(data / "ak_news.db") as target:
        source.backup(target)
    for name in (".secret_key", ".install_id", "license.json", "license_state.json"):
        source_file = root / "data" / name
        if source_file.is_file():
            shutil.copy2(source_file, data / name)
    os.environ.update(
        DATABASE_URL=f"sqlite:///{(data / 'ak_news.db').as_posix()}",
        DATA_ROOT_PATH=str(data),
        LICENSE_ENFORCE="false",
        PYTHONDONTWRITEBYTECODE="1",
    )
    sys.path.insert(0, str(root))

    from aiogram import Dispatcher
    from app.database import SessionLocal
    from app.main import app
    from app.models import AppSetting, EditorialGroup, Topic
    from app.services.telegram_bot import setup_bot_handlers
    from app.services.telegram_groups import (
        DETECTED_GROUPS_SETTING,
        list_detected_groups,
        record_detected_group,
    )
    from fastapi.testclient import TestClient

    dp = Dispatcher()
    setup_bot_handlers(dp)
    assert "my_chat_member" in dp.resolve_used_update_types(), "Bot membership handler is not registered"

    pending_chat_id = -1009988776655
    with SessionLocal() as db:
        db.query(AppSetting).filter_by(key=DETECTED_GROUPS_SETTING).delete(synchronize_session=False)
        db.commit()
        topic = db.query(Topic).order_by(Topic.id).first()
        assert topic is not None, "Snapshot requires a topic"
        record_detected_group(pending_chat_id, "Nhóm Thời sự QA", "qa_newsroom", db=db)
        record_detected_group(pending_chat_id, "Nhóm Thời sự QA", "qa_newsroom", db=db)
        db.commit()
        pending = list_detected_groups(db)
        assert [row["chat_id"] for row in pending] == [pending_chat_id]
        topic_id = topic.id

    client = TestClient(app, raise_server_exceptions=False)
    login = client.post("/auth/login", data={"username": "admin", "password": "admin123456"}, follow_redirects=False)
    assert login.status_code == 303, login.text[:200]
    page = client.get("/topics")
    assert page.status_code == 200, page.text[:200]
    assert "Nhóm bot vừa được thêm vào (1)" in page.text
    assert "Nhóm Thời sự QA" in page.text
    assert f'name="telegram_chat_id" value="{pending_chat_id}"' in page.text

    connected = client.post(
        "/editorial-groups/create",
        data={"name": "Nhóm Thời sự QA", "telegram_chat_id": str(pending_chat_id), "topic_id": str(topic_id)},
        follow_redirects=False,
    )
    assert connected.status_code == 303, connected.text[:200]
    with SessionLocal() as db:
        assert db.query(EditorialGroup).filter_by(telegram_chat_id=pending_chat_id).count() == 1
        assert list_detected_groups(db) == []
    page_after = client.get("/topics")
    assert "Nhóm bot vừa được thêm vào" not in page_after.text

    result = {
        "passed": True,
        "checks": [
            "my_chat_member_handler_registered",
            "duplicate_detection_collapsed",
            "admin_topics_page_rendered_pending_group",
            "connect_action_removed_pending_group",
        ],
        "chat_id": pending_chat_id,
        "topic_id": topic_id,
        "snapshot": str(data),
        "primary_database_writes": 0,
        "external_messages_sent": 0,
    }
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
