"""Real HTTP source controls against a copied original SQLite database."""
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time


def main():
    root = Path(__file__).resolve().parents[2]
    data = Path(tempfile.mkdtemp(prefix="inew-source-controls-http-"))
    with sqlite3.connect("file:" + (root / "data/ak_news.db").as_posix() + "?mode=ro", uri=True) as original, sqlite3.connect(data / "ak_news.db") as copied:
        original.backup(copied)
    for name in (".secret_key", ".install_id", "license.json", "license_state.json"):
        saved = root / "data" / name
        if saved.is_file():
            shutil.copy2(saved, data / name)
    os.environ.update(DATABASE_URL="sqlite:///" + (data / "ak_news.db").as_posix(), DATA_ROOT_PATH=str(data), PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True
    from app.database import SessionLocal
    from app.models import SourceChannel, Topic, TopicSource, User
    from app.web.auth import create_session_token
    import httpx

    with SessionLocal() as db:
        admin = next(row for row in db.query(User).all() if row.role_slug == "admin")
        token = create_session_token(admin.id, password_hash=admin.password_hash)
        source_id = db.query(SourceChannel).filter_by(source_type="rss", is_active=True).first().id
        topic = db.query(Topic).order_by(Topic.id).first()
        topic_id = topic.id
        expected_count = db.query(SourceChannel).filter(SourceChannel.topic_sources.any(TopicSource.topic_id == topic_id)).count()
        total_sources = db.query(SourceChannel).count()
        missing_id = max(row.id for row in db.query(SourceChannel).all()) + 1
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    log = open(data / "server.log", "w", encoding="utf-8")
    command = [sys.executable, "-c", f"import uvicorn; uvicorn.run('app.main:app',host='127.0.0.1',port={port},lifespan='off')"]
    process = subprocess.Popen(command, cwd=data, env=os.environ.copy(), stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    results = []

    def emit(name, passed, **details):
        row = {"check": name, "passed": bool(passed), **details}
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", cookies={"inew_session": token}, timeout=20) as client:
            for _ in range(100):
                try:
                    if client.get("/health/live").status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                if process.poll() is not None:
                    raise RuntimeError("Original app stopped during startup; inspect " + str(data / "server.log"))
                time.sleep(.1)
            page = client.get(f"/sources?topic_id={topic_id}")
            emit("source_topic_filter_matches_real_relationships", page.status_code == 200 and f"Danh Sách Kênh Nguồn ({expected_count})" in page.text,
                 http_status=page.status_code, expected_sources=expected_count)
            emit("selected_source_topic_survives_render", f'<option value="{topic_id}" selected>' in page.text)
            all_sources = client.get("/sources?topic_id=")
            emit("empty_topic_option_restores_all_sources", all_sources.status_code == 200 and f"Danh Sách Kênh Nguồn ({total_sources})" in all_sources.text,
                 http_status=all_sources.status_code, expected_sources=total_sources)
            invalid_topic = client.get("/sources?topic_id=invalid")
            emit("invalid_topic_id_returns_422", invalid_topic.status_code == 422, http_status=invalid_topic.status_code)
            for value, expected in ((0, 0), (50, 100), (1024, 1024)):
                response = client.post(f"/sources/{source_id}/quota", data={"quota_mb": value})
                with SessionLocal() as db:
                    stored = db.query(SourceChannel).filter_by(id=source_id).one().storage_quota_mb
                emit(f"quota_{value}_persists_{expected}", response.status_code == 303 and stored == expected,
                     http_status=response.status_code, stored_quota_mb=stored)
            before_negative = stored
            response = client.post(f"/sources/{source_id}/quota", data={"quota_mb": -1})
            with SessionLocal() as db:
                stored = db.query(SourceChannel).filter_by(id=source_id).one().storage_quota_mb
            emit("negative_quota_rejected_without_mutation", response.status_code == 422 and stored == before_negative,
                 http_status=response.status_code, stored_quota_mb=stored)
            response = client.post(f"/sources/{missing_id}/quota", data={"quota_mb": 1024})
            emit("missing_quota_source_returns_404", response.status_code == 404, http_status=response.status_code)
            response = client.post(f"/sources/{missing_id}/sync")
            emit("missing_sync_source_returns_404", response.status_code == 404, http_status=response.status_code)
    finally:
        process.terminate()
        process.wait(timeout=20)
        log.close()
    (data / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": sum(row["passed"] for row in results), "failed": sum(not row["passed"] for row in results), "snapshot": str(data), "primary_database_writes": 0, "external_messages_sent": 0}), flush=True)
    assert all(row["passed"] for row in results), "Source control regression failed"


if __name__ == "__main__":
    main()
