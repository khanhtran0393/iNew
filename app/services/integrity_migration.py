"""Non-destructive reconciliation of historical missing source/target parents.

Missing parents become explicitly unknown, inactive archival records at the
original referenced IDs. Child rows and audit/publishing history stay unchanged.
SQLite guards prevent new broken references even on legacy FK-disabled clients.
"""
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text

logger = logging.getLogger("inew.integrity_migration")
MIGRATION = "historical-reference-archives-v1"
PARENTS = {"source_channels", "publish_targets"}


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _backup(engine, directory):
    source = Path(engine.url.database).resolve()
    folder = Path(directory) if directory else source.parent / "integrity-backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("before-integrity-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".sqlite3")
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Bản sao trước đối chiếu dữ liệu không đạt integrity.")
    finally:
        src.close()
        dst.close()
    return str(target)


def _issues(conn):
    return [{"table": r[0], "rowid": r[1], "parent": r[2], "fk_index": r[3]}
            for r in conn.exec_driver_sql("PRAGMA foreign_key_check")]


def _columns(conn, table):
    return {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(" + _q(table) + ")")}


def _placeholder(conn, table, entity_id, stamp):
    if table == "source_channels":
        values = {"id": entity_id, "title": f"Nguồn lưu trữ #{entity_id} (không còn thông tin gốc)",
                  "source_type": "archived", "enabled": 0, "is_active": 0, "is_deleted": 1,
                  "used_mb": 0, "current_storage_bytes": 0, "created_at": stamp, "updated_at": stamp,
                  "priority": "NORMAL", "error_count": 0}
    else:
        values = {"id": entity_id, "name": f"Kênh lưu trữ #{entity_id} (không còn thông tin gốc)",
                  "platform": "unknown", "target_id": "", "is_active": 0, "created_at": stamp, "updated_at": stamp,
                  "extra_config": json.dumps({"archived": True, "historical_placeholder": True,
                      "original_identity": "unknown", "reason": "missing_parent_observed", "observed_at": stamp})}
    columns = _columns(conn, table)
    values = {k: v for k, v in values.items() if k in columns}
    unsupported = [name for name, row in columns.items() if row[3] and row[4] is None and name not in values]
    if unsupported:
        raise ValueError(f"Không đủ cấu trúc để tạo bản ghi lưu trữ an toàn cho {table}: {unsupported}")
    names = list(values)
    conn.exec_driver_sql("INSERT INTO " + _q(table) + "(" + ",".join(_q(x) for x in names) + ") VALUES(" + ",".join("?" for _ in names) + ")", tuple(values[n] for n in names))


def _install_guards(conn):
    tables = [r[0] for r in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    guarded = []
    for child in tables:
        for fk in conn.exec_driver_sql("PRAGMA foreign_key_list(" + _q(child) + ")"):
            if fk[2] not in PARENTS or fk[1] != 0 or fk[4] != "id":
                continue
            index, parent, column = fk[0], fk[2], fk[3]
            suffix = child + "_" + str(index)
            valid = f"NEW.{_q(column)} IS NOT NULL AND NOT EXISTS(SELECT 1 FROM {_q(parent)} WHERE id=NEW.{_q(column)})"
            for operation in ("INSERT", "UPDATE OF " + _q(column)):
                name = "integrity_ref_" + ("insert_" if operation == "INSERT" else "update_") + suffix
                conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {_q(name)} BEFORE {operation} ON {_q(child)} WHEN {valid} BEGIN SELECT RAISE(ABORT,'Nguon hoac kenh tham chieu khong ton tai; lich su duoc giu nguyen'); END")
            name = "integrity_ref_delete_" + suffix
            conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {_q(name)} BEFORE DELETE ON {_q(parent)} WHEN EXISTS(SELECT 1 FROM {_q(child)} WHERE {_q(column)}=OLD.id) BEGIN SELECT RAISE(ABORT,'Khong xoa vat ly nguon/kenh dang co lich su; hay luu tru'); END")
            name = "integrity_ref_identity_" + suffix
            conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {_q(name)} BEFORE UPDATE OF id ON {_q(parent)} WHEN NEW.id!=OLD.id AND EXISTS(SELECT 1 FROM {_q(child)} WHERE {_q(column)}=OLD.id) BEGIN SELECT RAISE(ABORT,'Khong doi ID nguon/kenh dang co lich su'); END")
            guarded.append({"child": child, "column": column, "parent": parent})
    for parent in sorted(PARENTS & set(tables)):
        active_columns = [c for c in ("is_active", "enabled") if c in _columns(conn, parent)]
        for column in active_columns:
            name = "integrity_archive_activate_" + parent + "_" + column
            conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {_q(name)} BEFORE UPDATE OF {_q(column)} ON {_q(parent)} WHEN NEW.{_q(column)}=1 AND EXISTS(SELECT 1 FROM integrity_archives WHERE entity_table='{parent}' AND entity_id=OLD.id AND record_kind='missing_parent_placeholder') BEGIN SELECT RAISE(ABORT,'Ban ghi lich su khong co thong tin goc; can tao nguon/kenh moi'); END")
        name = "integrity_archive_delete_" + parent
        conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {_q(name)} BEFORE DELETE ON {_q(parent)} WHEN EXISTS(SELECT 1 FROM integrity_archives WHERE entity_table='{parent}' AND entity_id=OLD.id AND record_kind='missing_parent_placeholder') BEGIN SELECT RAISE(ABORT,'Ban ghi luu tru lich su can duoc giu nguyen'); END")
    return guarded


def migrate_historical_references(engine, *, backup_directory=None):
    if engine.dialect.name != "sqlite":
        return {"status": "not_applicable", "reason": "SQLite-specific historical migration"}
    with engine.connect() as conn:
        observed = _issues(conn)
    backup = _backup(engine, backup_directory) if observed else None
    stamp = datetime.now(timezone.utc).isoformat()
    report = {"migration": MIGRATION, "observed_at": stamp, "before": observed,
              "backup": backup, "created_archival_records": [], "child_rows_changed": 0,
              "note": "Bản ghi lưu trữ chỉ xác nhận ID đang được lịch sử tham chiếu. Tên gốc, tài khoản, nền tảng và nguyên nhân không còn thông tin chưa được xác định."}
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS integrity_archives (entity_table TEXT NOT NULL, entity_id INTEGER NOT NULL, record_kind TEXT NOT NULL, observed_at TEXT NOT NULL, evidence_json TEXT NOT NULL, PRIMARY KEY(entity_table,entity_id))")
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS integrity_migration_reports (id TEXT PRIMARY KEY, migration TEXT NOT NULL, created_at TEXT NOT NULL, report_json TEXT NOT NULL)")
        # Re-read within the write transaction; another process may have already
        # repaired the same IDs between the snapshot and acquiring the lock.
        grouped = {}
        for issue in _issues(conn):
            if issue["parent"] not in PARENTS:
                continue
            foreign = next((r for r in conn.exec_driver_sql("PRAGMA foreign_key_list(" + _q(issue["table"]) + ")") if r[0] == issue["fk_index"] and r[1] == 0 and r[4] == "id"), None)
            if foreign is None:
                continue
            value = conn.exec_driver_sql(f"SELECT {_q(foreign[3])} FROM {_q(issue['table'])} WHERE rowid=?", (issue["rowid"],)).scalar_one()
            grouped.setdefault((issue["parent"], value), []).append({**issue, "column": foreign[3], "original_parent_id": value})
        for (parent, entity_id), evidence in sorted(grouped.items()):
            if conn.exec_driver_sql("SELECT 1 FROM " + _q(parent) + " WHERE id=?", (entity_id,)).first():
                continue
            _placeholder(conn, parent, entity_id, stamp)
            conn.exec_driver_sql("INSERT INTO integrity_archives(entity_table,entity_id,record_kind,observed_at,evidence_json) VALUES(?,?,?,?,?)", (parent, entity_id, "missing_parent_placeholder", stamp, json.dumps(evidence, ensure_ascii=False)))
            report["created_archival_records"].append({"entity_table": parent, "entity_id": entity_id, "referencing_violations": len(evidence), "original_identity": "unknown"})
        report["guards"] = _install_guards(conn)
        report["after"] = _issues(conn)
        report["status"] = "needs_review" if report["after"] else "reconciled"
        if report["created_archival_records"] or not conn.exec_driver_sql("SELECT 1 FROM integrity_migration_reports WHERE migration=? LIMIT 1", (MIGRATION,)).first():
            conn.exec_driver_sql("INSERT INTO integrity_migration_reports(id,migration,created_at,report_json) VALUES(?,?,?,?)", (uuid.uuid4().hex, MIGRATION, stamp, json.dumps(report, ensure_ascii=False)))
    logger.info("Historical reference migration: before=%d after=%d archived=%d; child rows changed=0", len(observed), len(report["after"]), len(report["created_archival_records"]))
    return report


def is_historical_placeholder(db, entity_table, entity_id):
    if db.get_bind().dialect.name != "sqlite":
        return False
    exists = db.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='integrity_archives'")).first()
    return bool(exists and db.execute(text("SELECT 1 FROM integrity_archives WHERE entity_table=:table AND entity_id=:id AND record_kind='missing_parent_placeholder'"), {"table": entity_table, "id": entity_id}).first())


def archive_publish_target(db, target):
    """Archive every target atomically; in-flight publications retain their FK.

    Never a check-then-physical-delete race, including targets with no log yet.
    The caller owns commit/rollback and the existing origin/administrator checks.
    """
    from app.services.publish_platforms import target_options
    options = target_options(target)
    options["archived"] = True
    options.setdefault("archived_at", datetime.now(timezone.utc).isoformat())
    target.extra_config = json.dumps(options, ensure_ascii=False)
    target.is_active = False
    db.flush()
    return {"status": "archived", "target_id": target.id, "history_preserved": True}
