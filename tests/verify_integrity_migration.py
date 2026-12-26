"""Real original SQLite snapshot migration and deletion endpoint verification."""
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings
from app.services.full_backup import snapshot_sqlite, sha256_file
from app.services.data_integrity import database_summary, build_integrity_report


def fingerprints(path, tables):
    with sqlite3.connect(path) as conn:
        return {table: hashlib.sha256(json.dumps(conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall(), ensure_ascii=False, default=str).encode()).hexdigest() for table in tables}


def archival_keys(path):
    with sqlite3.connect(path) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='integrity_archives'").fetchone():
            return set()
        return {(table, int(entity_id)) for table, entity_id in conn.execute(
            "SELECT entity_table, entity_id FROM integrity_archives WHERE record_kind='missing_parent_placeholder'"
        )}


def placeholder_ids(path):
    with sqlite3.connect(path) as conn:
        source = conn.execute(
            "SELECT id FROM source_channels WHERE source_type='archived' AND is_active=0 ORDER BY id LIMIT 1"
        ).fetchone()
        target = None
        for entity_id, extra_config in conn.execute("SELECT id, extra_config FROM publish_targets WHERE is_active=0"):
            try:
                config = json.loads(extra_config or "{}")
            except (TypeError, ValueError):
                config = {}
            if config.get("historical_placeholder"):
                target = (entity_id,)
                break
        return (source[0] if source else None, target[0] if target else None)


def main():
    evidence = Path("output/productivity-repair/backup").resolve() / datetime.now(timezone.utc).strftime("migration-%Y%m%d-%H%M%S-%f")
    evidence.mkdir(parents=True, exist_ok=False)
    original = Path(settings.DATABASE_URL.removeprefix("sqlite:///")).resolve()
    snapshot = evidence / "migration-snapshot.db"
    snapshot_sqlite(original, snapshot)
    settings.DATABASE_URL = "sqlite:///" + snapshot.as_posix()
    settings.DATA_ROOT_PATH = evidence / "isolated-data"
    before = database_summary(snapshot)
    before_database_hash = sha256_file(snapshot)
    archives_before = archival_keys(snapshot)
    tables = [table for table in before["table_counts"] if table not in {"source_channels", "publish_targets"}]
    original_rows = fingerprints(snapshot, tables)
    from app.database import engine, SessionLocal
    from app.services.integrity_migration import migrate_historical_references
    result = migrate_historical_references(engine, backup_directory=evidence / "before-migration")
    assert result["after"] == [], result
    assert result["child_rows_changed"] == 0
    assert fingerprints(snapshot, tables) == original_rows
    if result["before"]:
        assert result["backup"], result
        assert sha256_file(result["backup"]) == before_database_hash
        assert database_summary(result["backup"]) == before
    else:
        assert result["backup"] is None
        assert result["created_archival_records"] == []
    created_keys = {(r["entity_table"], r["entity_id"]) for r in result["created_archival_records"]}
    assert archival_keys(snapshot) == archives_before | created_keys
    reconciled = build_integrity_report(snapshot)
    expected_archive_count = len(archives_before | created_keys)
    assert len(reconciled["historical_archives"]) == expected_archive_count
    assert reconciled["status"] == ("needs_review" if expected_archive_count else "checked")
    print(f"PASS migration: {len(result['before'])} original FK violations -> {len(result['after'])}; {len(created_keys)} new archival parents; every original child/log/post row unchanged", flush=True)
    first_state = fingerprints(snapshot, list(database_summary(snapshot)["table_counts"]))
    second = migrate_historical_references(engine, backup_directory=evidence / "before-migration")
    assert second["created_archival_records"] == [] and second["after"] == []
    assert fingerprints(snapshot, list(first_state)) == first_state
    print("PASS rerunnable migration: no duplicate archives/reports or data changes", flush=True)

    # Exercise the original startup integration, then actual routes/authentication.
    from app.init_db import init_db
    init_db()
    assert database_summary(snapshot)["foreign_key_violations"] == []
    from app.models import User, Role, SourceChannel, PublishTarget
    from app.web.auth import create_session_token
    from app.web.routes import sources, settings_routes
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(sources.router)
    app.include_router(settings_routes.router)
    with SessionLocal() as db:
        admin = db.query(User).join(Role).filter(Role.slug == "admin", User.is_active.is_(True)).first()
        viewer = db.query(User).join(Role).filter(Role.slug != "admin", User.is_active.is_(True)).first()
        source_id = db.query(SourceChannel.id).filter(SourceChannel.source_type != "archived").first()[0]
        # Every actual saved target currently has historical logs. Use that real
        # configuration; do not manufacture a target or delete history for QA.
        _, placeholder_target_id = placeholder_ids(snapshot)
        target_query = db.query(PublishTarget.id)
        if placeholder_target_id is not None:
            target_query = target_query.filter(PublishTarget.id != placeholder_target_id)
        target_id = target_query.first()[0]
        admin_token = create_session_token(admin.id, password_hash=admin.password_hash)
        viewer_token = create_session_token(viewer.id, password_hash=viewer.password_hash)
    preserved = fingerprints(snapshot, ["publish_logs", "raw_posts", "media_items", "action_logs", "workflow_audit_logs"])
    with TestClient(app) as client:
        client.cookies.set("inew_session", viewer_token)
        denied = client.post(f"/sources/{source_id}/delete", follow_redirects=False)
        assert denied.status_code == 403, denied.text
        client.cookies.set("inew_session", admin_token)
        denied_origin = client.post(f"/sources/{source_id}/delete", headers={"Origin":"https://other.example"}, follow_redirects=False)
        assert denied_origin.status_code == 403, denied_origin.text
        removed = client.post(f"/sources/{source_id}/delete", follow_redirects=False)
        assert removed.status_code == 303, removed.text
        archived = client.post(f"/settings/publish-targets/{target_id}/delete", follow_redirects=False)
        assert archived.status_code == 303, archived.text
        assert fingerprints(snapshot, list(preserved)) == preserved
        with SessionLocal() as db:
            source = db.get(SourceChannel, source_id)
            assert source and source.is_deleted and not source.is_active
            target = db.get(PublishTarget, target_id)
            assert target and not target.is_active and json.loads(target.extra_config)["archived"]
        placeholder_source_id, _ = placeholder_ids(snapshot)
        if placeholder_source_id is not None:
            blocked = client.post(f"/sources/{placeholder_source_id}/toggle", follow_redirects=False)
            assert blocked.status_code == 303 and "error=" in blocked.headers["location"], blocked.text
        page = client.get("/sources")
        assert page.status_code == 200 and "Chỉ giữ liên kết lịch sử" in page.text and "Toàn bộ bài" in page.text
    assert database_summary(snapshot)["foreign_key_violations"] == []
    print("PASS original startup + authenticated source/publish deletion endpoints: soft archive, all posts/media/audit/publish history retained, FK=0; viewer/origin denied; placeholder activation blocked", flush=True)

    # Guard actual existing rows using raw SQLite with FK enforcement OFF, just
    # as legacy clients use. Roll back every intentional negative mutation.
    checks = []
    with sqlite3.connect(snapshot) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        original_post = conn.execute("SELECT id FROM raw_posts ORDER BY id LIMIT 1").fetchone()[0]
        original_log = conn.execute("SELECT id FROM publish_logs ORDER BY id LIMIT 1").fetchone()[0]
        placeholder_source_id, placeholder_target_id = placeholder_ids(snapshot)
        operations = [
            ("update source FK", "UPDATE raw_posts SET source_id=987654321 WHERE id=?", (original_post,)),
            ("update legacy source FK", "UPDATE raw_posts SET source_channel_id=987654321 WHERE id=?", (original_post,)),
            ("update target FK", "UPDATE publish_logs SET publish_target_id=987654321 WHERE id=?", (original_log,)),
            ("change referenced source identity", "UPDATE source_channels SET id=987654321 WHERE id=45", ()),
            ("change referenced target identity", "UPDATE publish_targets SET id=987654321 WHERE id=1", ()),
            ("reactivate unknown source", "UPDATE source_channels SET enabled=1 WHERE id=45", ()),
        ]
        if placeholder_source_id is not None:
            operations.extend([
                ("delete referenced source", "DELETE FROM source_channels WHERE id=?", (placeholder_source_id,)),
                ("change referenced source identity", "UPDATE source_channels SET id=987654321 WHERE id=?", (placeholder_source_id,)),
                ("reactivate unknown source", "UPDATE source_channels SET enabled=1 WHERE id=?", (placeholder_source_id,)),
            ])
        if placeholder_target_id is not None:
            operations.extend([
                ("delete referenced publish target", "DELETE FROM publish_targets WHERE id=?", (placeholder_target_id,)),
                ("change referenced target identity", "UPDATE publish_targets SET id=987654321 WHERE id=?", (placeholder_target_id,)),
                ("reactivate unknown target", "UPDATE publish_targets SET is_active=1 WHERE id=?", (placeholder_target_id,)),
            ])
        # Negative INSERTs copy complete original rows; only the deliberately
        # invalid FK changes. They must fail before any row is persisted.
        for table, column, original_id in (("raw_posts", "source_id", original_post),
                                            ("raw_posts", "source_channel_id", original_post),
                                            ("publish_logs", "publish_target_id", original_log)):
            names = [r[1] for r in conn.execute('PRAGMA table_info("' + table + '")')]
            quoted = lambda name: '"' + name.replace('"', '""') + '"'
            expressions = ["NULL" if name == "id" else ("?" if name == column else quoted(name)) for name in names]
            sql = 'INSERT INTO "' + table + '" (' + ','.join(quoted(name) for name in names) + ') SELECT ' + ','.join(expressions) + ' FROM "' + table + '" WHERE id=?'
            operations.append(("insert missing parent " + table + "." + column, sql, (987654321, original_id)))
        for name, sql, params in operations:
            try:
                conn.execute(sql, params)
            except sqlite3.IntegrityError:
                conn.rollback()
                checks.append(name)
            else:
                conn.rollback()
                raise AssertionError("Unsafe legacy mutation accepted: " + name)
    assert database_summary(snapshot)["foreign_key_violations"] == []
    assert fingerprints(snapshot, list(preserved)) == preserved
    print(f"PASS {len(checks)} actual SQLite negative mutations rejected with foreign_keys=OFF; FK=0, retained data unchanged", flush=True)
    (evidence / "migration-report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (evidence / "verification-result.json").write_text(json.dumps({"source_database": str(original), "snapshot": str(snapshot),
        "before": before, "after": database_summary(snapshot), "unchanged_original_child_table_hashes": original_rows,
        "preserved_after_deletion": preserved, "legacy_guard_negative_checks": checks,
        "primary_database_modified": False, "network_calls": False, "workers_started": False}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Evidence: {evidence}", flush=True)


if __name__ == "__main__":
    main()
