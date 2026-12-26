"""Real snapshot regression for source topic filtering and unlimited quota."""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[2]
    data = Path(tempfile.mkdtemp(prefix="inew-source-filter-qa-"))
    primary = root / "data" / "ak_news.db"
    with sqlite3.connect(f"file:{primary.as_posix()}?mode=ro", uri=True) as src, sqlite3.connect(data / "ak_news.db") as dst:
        src.backup(dst)
    for name in (".secret_key", "license.json", "license_state.json"):
        src_file = root / "data" / name
        if src_file.is_file():
            shutil.copy2(src_file, data / name)
    os.environ.update(
        DATABASE_URL=f"sqlite:///{(data / 'ak_news.db').as_posix()}",
        DATA_ROOT_PATH=str(data),
        LICENSE_ENFORCE="false",
        PYTHONDONTWRITEBYTECODE="1",
    )
    sys.path.insert(0, str(root))
    from app.database import SessionLocal
    from app.models import SourceChannel, Topic, TopicSource, User
    from app.web.routes.sources import sources_view, update_source_quota
    from starlette.requests import Request

    def request(query: str):
        return Request({
            "type": "http", "method": "GET", "path": "/sources",
            "query_string": query.encode(), "headers": [], "scheme": "http",
            "server": ("testserver", 80), "client": ("testclient", 1),
        })

    with SessionLocal() as db:
        topic = db.query(Topic).order_by(Topic.id).first()
        assert topic is not None, "Snapshot requires a saved topic"
        expected_ids = {row.source_channel_id for row in db.query(TopicSource).filter_by(topic_id=topic.id).all()}
        admin = next((row for row in db.query(User).all() if row.role_slug == "admin"), None)
        assert admin is not None, "Snapshot requires an administrator"

        response = sources_view(request(f"topic_id={topic.id}"), admin, db, topic_id=str(topic.id))
        actual_ids = {row.id for row in response.context["sources"]}
        print(json.dumps({"check": "topic_filter", "topic_id": topic.id,
                          "expected_ids": sorted(expected_ids), "actual_ids": sorted(actual_ids)}))
        assert actual_ids == expected_ids

        source = db.query(SourceChannel).order_by(SourceChannel.id).first()
        assert source is not None
        update_source_quota(source.id, quota_mb=0, user=admin, db=db)
        db.refresh(source)
        print(json.dumps({"check": "unlimited_quota", "source_id": source.id,
                          "saved_quota_mb": source.storage_quota_mb}))
        assert source.storage_quota_mb == 0

    print(json.dumps({"passed": True, "snapshot": str(data)}))


if __name__ == "__main__":
    main()
