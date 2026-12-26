"""Run from the project root against an isolated copy of the installed SQLite DB."""
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import statistics
import sys
import tempfile
import threading
import time

import httpx
from sqlalchemy import event
import uvicorn


def check_pages(snapshot):
    from app.database import SessionLocal, engine
    from app.init_db import ensure_schema_columns
    from app.main import app
    from app.models import User
    from app.services.runtime_config import apply_saved_config
    from app.config import settings
    from app.web.auth import create_session_token

    logging.getLogger("httpx").setLevel(logging.WARNING)
    ensure_schema_columns(engine)
    apply_saved_config()
    with SessionLocal() as db:
        admin = next(u for u in db.query(User).filter_by(is_active=True) if u.role_slug == "admin")
        token = create_session_token(admin.id, password_hash=admin.password_hash)

    queries = []

    @event.listens_for(engine, "before_cursor_execute")
    def count_selects(conn, cursor, statement, params, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, params))

    failures = []
    config = uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False,
                              cookies={"inew_session": token}) as client:
                for path, budget in [
                    ("/sources", 9), ("/dashboard", 18), ("/feed", 12),
                    ("/feed?media=yes", 12), ("/feed?media=no", 12),
                    ("/videos?tab=source", 10), ("/videos", 10),
                ]:
                    samples = []
                    for _ in range(4):
                        queries.clear()
                        start = time.perf_counter()
                        response = client.get(path)
                        samples.append(1000 * (time.perf_counter() - start))
                        assert response.status_code == 200, (path, response.status_code)
                    print(f"{path} selects={len(queries)} median_ms={statistics.median(samples[1:]):.1f}", flush=True)
                    if len(queries) > budget:
                        failures.append(f"{path} exceeded {budget} SELECTs")
                    if path == "/dashboard" and settings.TELEGRAM_BOT_TOKEN and "Chưa có token" in response.text:
                        failures.append("configured bot displayed as missing token")
                    if path == "/sources":
                        for (used,) in snapshot.execute("SELECT current_storage_bytes FROM source_channels "
                                                       "WHERE current_storage_bytes > 0"):
                            if f">{round(used / 1048576, 1)} / " not in response.text:
                                failures.append("missing source storage usage")
                                break
                    if path.startswith("/feed?media="):
                        for sql, params in queries:
                            plan = snapshot.execute("EXPLAIN QUERY PLAN " + sql, params)
                            for *_, detail in plan:
                                if "SCAN media_items" in detail or "TEMP B-TREE FOR ORDER BY" in detail:
                                    failures.append(f"feed query plan: {detail}")
                        all_posts, attached = snapshot.execute(
                            "SELECT count(*), count(CASE WHEN has_media=1 OR id IN "
                            "(SELECT raw_post_id FROM media_items) THEN 1 END) "
                            "FROM raw_posts WHERE deleted_at IS NULL"
                        ).fetchone()
                        choice = path.split("=")[-1]
                        total = attached if choice == "yes" else all_posts - attached
                        assert f"{total} tin khớp bộ lọc" in response.text
                        options = re.search(r'<select name="media".*?</select>', response.text, re.S)[0]
                        assert re.search(fr'<option value="{choice}"\s+selected', options)

                sid = snapshot.execute(
                    "SELECT id FROM source_channels WHERE enabled AND NOT is_deleted "
                    "AND EXISTS (SELECT 1 FROM raw_posts WHERE source_id=source_channels.id "
                    "AND deleted_at IS NULL) ORDER BY id LIMIT 1"
                ).fetchone()[0]
                html = client.get("/feed", params={"source_id": sid}).text
                for field, value in [("source_id", sid), ("status", "all")]:
                    options = re.search(fr'<select name="{field}".*?</select>', html, re.S)[0]
                    if not re.search(fr'<option value="{value}"\s+selected', options):
                        failures.append(f"missing selection for {field}={value}")
                for term in ("%", "_"):
                    expected = snapshot.execute(
                        "SELECT count(*) FROM raw_posts WHERE deleted_at IS NULL AND ("
                        "instr(title,?1) OR instr(original_text,?1) OR instr(edited_text,?1) "
                        "OR instr(ai_translation,?1) OR instr(article_text,?1) OR instr(source_url,?1))",
                        (term,),
                    ).fetchone()[0]
                    html = client.get("/feed", params={"q": term}).text
                    actual = int(re.search(r"(\d+) tin khớp bộ lọc", html)[1])
                    print(f"search {term} expected={expected} actual={actual}")
                    if actual != expected:
                        failures.append(f"literal {term} search")
                count = snapshot.execute("SELECT count(*) FROM raw_posts WHERE deleted_at IS NULL").fetchone()[0]
                for page in (0, 1, 2, 10**20):
                    actual_page = min(max(1, page), max(1, (count + 24) // 25))
                    html = client.get("/feed", params={"page": page}).text
                    context = json.loads(re.search(r'id="feed-context-config"[^>]*>(.*?)</script>', html, re.S)[1])
                    expected = [row[0] for row in snapshot.execute(
                        "SELECT id FROM raw_posts WHERE deleted_at IS NULL "
                        "ORDER BY created_at DESC, id DESC LIMIT 25 OFFSET ?", ((actual_page - 1) * 25,),
                    )]
                    if context["postIds"] != expected or f"Trang {actual_page}</span>" not in html:
                        failures.append(f"page {page}")
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            event.remove(engine, "before_cursor_execute", count_selects)
            engine.dispose()
    from app.services.media_storage import recompute_source_usage, add_source_usage
    with SessionLocal() as db:
        recompute_source_usage(db)
        for sid, stored, actual in snapshot.execute(
            "SELECT s.id, s.current_storage_bytes, sum(m.file_size) FROM source_channels s "
            "JOIN raw_posts p ON p.source_id=s.id JOIN media_items m ON m.raw_post_id=p.id GROUP BY s.id"
        ):
            if stored != (actual or 0):
                failures.append(f"storage total for source {sid}: {stored} != {actual}")
        sample = snapshot.execute(
            "SELECT p.source_id, m.file_size FROM raw_posts p JOIN media_items m ON m.raw_post_id=p.id "
            "WHERE p.source_id IS NOT NULL AND m.file_size>0 ORDER BY m.file_size LIMIT 1"
        ).fetchone()
        if sample:
            sid, size = sample
            sql = "SELECT current_storage_bytes FROM source_channels WHERE id=?"
            before = snapshot.execute(sql, (sid,)).fetchone()[0]
            add_source_usage(db, sid, size)
            delta = snapshot.execute(sql, (sid,)).fetchone()[0] - before
            print(f"storage file_bytes={size} delta_bytes={delta}")
            if delta != size:
                failures.append("rounded file size")
    engine.dispose()
    assert not failures, failures
    print("PASS HTTP query budgets, selections, literal searches, pagination and storage")


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    with tempfile.TemporaryDirectory(prefix="inew-news-qa-") as tmp:
        data = Path(tmp)
        db_path = data / "ak_news.db"
        snapshot = sqlite3.connect(db_path)
        try:
            original = sqlite3.connect((root / "data/ak_news.db").as_uri() + "?mode=ro", uri=True)
            try:
                original.backup(snapshot)
            finally:
                original.close()
            for name in (".install_id", "license.json", "license_state.json"):
                if (root / "data" / name).is_file():
                    shutil.copyfile(root / "data" / name, data / name)
            os.environ.update(DATABASE_URL="sqlite:///" + db_path.as_posix(), DATA_ROOT_PATH=tmp)
            check_pages(snapshot)
        finally:
            snapshot.close()


if __name__ == "__main__":
    main()
