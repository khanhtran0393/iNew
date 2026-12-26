"""Conservative SQLite 1.0.6 schema adapter.
Preserves old columns/rows and opaque credentials. No seeding or network work.
"""
from pathlib import Path
from datetime import datetime, timezone
import re
import sqlite3
from sqlalchemy import inspect, text


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _columns(conn, table):
    return {row[1]: row for row in conn.exec_driver_sql('PRAGMA table_info(' + _q(table) + ')')}


def _copy_if_available(conn, table, target, source, added, report, expression=None):
    columns = _columns(conn, table)
    if target not in columns or source not in columns:
        return
    predicate = '1=1' if (table, target) in added else _q(target) + ' IS NULL'
    value = expression or _q(source)
    changed = conn.exec_driver_sql('UPDATE ' + _q(table) + ' SET ' + _q(target) + '=' + value + ' WHERE (' + predicate + ') AND ' + _q(source) + ' IS NOT NULL').rowcount
    if changed:
        report['backfills'].append({'table': table, 'target': target, 'source': source, 'rows': changed})


def _backup_database(engine):
    database = engine.url.database
    if database and database != ":memory:":
        original = Path(database).resolve()
        folder = original.parent / "schema106-backups"
    else:
        from app.config import settings
        original = None
        folder = settings.data_dir / "schema106-backups"
    folder.mkdir(parents=True, exist_ok=True)
    backup = folder / ("before-upgrade-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".sqlite3")
    destination = sqlite3.connect(backup)
    source = None
    raw = None
    try:
        if original is not None:
            source = sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)
        else:
            raw = engine.raw_connection()
            source = raw.driver_connection
        source.backup(destination)
        if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Pre-upgrade backup integrity check failed.")
    finally:
        destination.close()
        if raw is not None:
            raw.close()
        elif source is not None:
            source.close()
    return str(backup)


def _route_unique_indexes(conn):
    result = []
    for row in conn.exec_driver_sql("PRAGMA index_list(ai_task_routes)"):
        if row[2]:
            columns = [item[2] for item in conn.exec_driver_sql("PRAGMA index_info(" + _q(row[1]) + ")")]
            if columns in (["task"], ["task_code"]):
                result.append({"name": row[1], "origin": row[3], "column": columns[0]})
    return result


def _upgrade_needed(engine, metadata):
    with engine.connect() as conn:
        tables = {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if not tables:
            return False, False
        from app.models import _SCHEMA_106_ALIASES
        for name, table in metadata.tables.items():
            if name not in tables or any(column.name not in _columns(conn, name) for column in table.columns):
                return True, True
        outbox = _columns(conn, "outbox_notifications")
        if outbox.get("editorial_group_id", (None,) * 4)[3] or _route_unique_indexes(conn):
            return True, True
        for table, aliases in _SCHEMA_106_ALIASES.items():
            for canonical, legacy in aliases.items():
                for target, source in [(canonical, legacy), (legacy, canonical)]:
                    count = conn.exec_driver_sql("SELECT COUNT(*) FROM " + _q(table) + " WHERE " + _q(target) + " IS NULL AND " + _q(source) + " IS NOT NULL").scalar_one()
                    if count:
                        return True, True
        for table, target, source in [("ai_usage_logs","action","task"), ("ai_usage_logs","task","action"), ("voice_profiles","name","speaker_name"), ("action_logs","details","message")]:
            if conn.exec_driver_sql("SELECT COUNT(*) FROM " + _q(table) + " WHERE " + _q(target) + " IS NULL AND " + _q(source) + " IS NOT NULL").scalar_one():
                return True, True
        if "raw_post_edit_histories" in tables:
            count = conn.exec_driver_sql("SELECT COUNT(*) FROM raw_post_edit_histories l WHERE NOT EXISTS(SELECT 1 FROM raw_post_edit_history c WHERE c.id=l.id)").scalar_one()
            if count:
                return True, True
        return True, False


def _rebuild_leaf(engine, table, transform, report):
    with engine.connect() as conn:
        names = [row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")]
        inbound = [(name, row[3]) for name in names for row in conn.exec_driver_sql("PRAGMA foreign_key_list(" + _q(name) + ")") if row[2] == table]
        if inbound:
            raise RuntimeError("Leaf rebuild blocked by inbound foreign keys: " + table)
        original_sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).scalar_one()
        objects = conn.exec_driver_sql("SELECT type,name,sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL", (table,)).all()
        old_sequence = None
        if "sqlite_sequence" in names:
            old_sequence = conn.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).scalar_one_or_none()
    modified, excluded_indexes = transform(original_sql)
    temporary = table + "_upgrade106_new"
    retained = table + "_pre106"
    modified, count = re.subn(r"^(CREATE\s+TABLE\s+)(?:[\"`\[]?" + re.escape(table) + r"[\"`\]]?)(?=\s*\()", lambda match: match.group(1) + _q(temporary), modified, count=1, flags=re.I)
    if count != 1:
        raise RuntimeError("Unsupported table DDL for leaf rebuild: " + table)
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        existing = {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")}
        if retained in existing or temporary in existing:
            raise RuntimeError("Retained/temporary leaf-upgrade table already exists: " + table)
        columns = ",".join(_q(name) for name in _columns(conn, table))
        conn.exec_driver_sql(modified)
        conn.exec_driver_sql("INSERT INTO " + _q(temporary) + "(" + columns + ") SELECT " + columns + " FROM " + _q(table))
        for left, right in [(table, temporary), (temporary, table)]:
            different = conn.exec_driver_sql("SELECT COUNT(*) FROM (SELECT " + columns + " FROM " + _q(left) + " EXCEPT SELECT " + columns + " FROM " + _q(right) + ")").scalar_one()
            if different:
                raise RuntimeError("Leaf rows differ before swap: " + table)
        conn.exec_driver_sql("ALTER TABLE " + _q(table) + " RENAME TO " + _q(retained))
        for kind, name, sql in objects:
            conn.exec_driver_sql("DROP " + kind.upper() + " " + _q(name))
        conn.exec_driver_sql("ALTER TABLE " + _q(temporary) + " RENAME TO " + _q(table))
        for kind, name, sql in objects:
            if name not in excluded_indexes:
                conn.exec_driver_sql(sql)
        if old_sequence is not None:
            current = conn.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).scalar_one_or_none()
            if current is None:
                conn.exec_driver_sql("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (table, old_sequence))
            elif current < old_sequence:
                conn.exec_driver_sql("UPDATE sqlite_sequence SET seq=? WHERE name=?", (old_sequence, table))
        report.setdefault("leaf_rebuilds", []).append({"table": table, "retained_table": retained, "rows": conn.exec_driver_sql("SELECT COUNT(*) FROM " + _q(table)).scalar_one(), "inbound_foreign_keys": 0, "preserved_objects": len(objects) - len(excluded_indexes), "sequence_highwater_preserved": old_sequence})


def _outbox_nullable_group(engine, report):
    with engine.connect() as conn:
        columns = _columns(conn, "outbox_notifications")
        required = columns.get("editorial_group_id", (None,) * 4)[3]
    if not required:
        return
    def transform(sql):
        sql, count = re.subn(r'((?:"editorial_group_id"|`editorial_group_id`|\[editorial_group_id\]|\beditorial_group_id\b)\s+INTEGER)\s+NOT\s+NULL', r'\1', sql, count=1, flags=re.I)
        if count != 1:
            raise RuntimeError("Unsupported editorial_group_id DDL; original remains backed up.")
        return sql, set()
    _rebuild_leaf(engine, "outbox_notifications", transform, report)


def _allow_task_route_priorities(engine, report):
    with engine.connect() as conn:
        unique = _route_unique_indexes(conn)
    if not unique:
        return
    explicit = {item["name"] for item in unique if item["origin"] == "c"}
    constrained = [item for item in unique if item["origin"] != "c"]
    if constrained:
        def transform(sql):
            for item in constrained:
                column = re.escape(item["column"])
                sql, count = re.subn(r',\s*(?:CONSTRAINT\s+[^\s,]+\s+)?UNIQUE\s*\(\s*["`\[]?' + column + r'["`\]]?\s*\)', '', sql, flags=re.I)
                if not count:
                    raise RuntimeError("Unsupported inline task uniqueness; backed-up original is retained.")
            return sql, explicit
        _rebuild_leaf(engine, "ai_task_routes", transform, report)
    elif explicit:
        with engine.begin() as conn:
            for name in explicit:
                conn.exec_driver_sql("DROP INDEX " + _q(name))
    report["obsolete_single_task_unique_indexes_removed"] = [item["name"] for item in unique]


def upgrade_schema_106(engine, metadata):
    """Add required adapter columns; retain canonical 1.0.6 values on conflicts."""
    report = {'added_columns': [], 'backfills': [], 'history': {}, 'unresolved': []}
    if engine.dialect.name != 'sqlite':
        raise RuntimeError('The 1.0.6 schema adapter currently supports SQLite only.')
    from app.models import _SCHEMA_106_ALIASES
    existing, needed = _upgrade_needed(engine, metadata)
    if existing and needed:
        report['preupgrade_backup'] = _backup_database(engine)
    _outbox_nullable_group(engine, report)
    _allow_task_route_priorities(engine, report)
    # A missing canonical history table is a new table; the legacy plural table is kept.
    metadata.create_all(bind=engine)
    added = set()
    with engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        existing = {x[0] for x in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")}
        for name, table in metadata.tables.items():
            if name not in existing:
                continue
            columns = _columns(conn, name)
            for column in table.columns:
                if column.name not in columns:
                    typename = column.type.compile(dialect=engine.dialect)
                    references = ''
                    if len(column.foreign_keys) == 1:
                        foreign_key = next(iter(column.foreign_keys))
                        references = ' REFERENCES ' + _q(foreign_key.column.table.name) + '(' + _q(foreign_key.column.name) + ')'
                        if foreign_key.ondelete:
                            references += ' ON DELETE ' + foreign_key.ondelete
                        if foreign_key.onupdate:
                            references += ' ON UPDATE ' + foreign_key.onupdate
                    conn.exec_driver_sql('ALTER TABLE ' + _q(name) + ' ADD COLUMN ' + _q(column.name) + ' ' + typename + references)
                    added.add((name, column.name))
                    report['added_columns'].append({'table': name, 'column': column.name})
        # create_all skips existing tables. Build these only after the physical
        # 1.0.6 columns exist, for both upgrades and clean installations.
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_media_items_raw_post_id ON media_items(raw_post_id)")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_raw_posts_source_created ON raw_posts(source_id, created_at)")
        # Keep created_at and the tie-breaker first after the equality filter.
        # The remaining fields cover the feed counts and dashboard aggregates.
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_raw_posts_feed "
            "ON raw_posts(deleted_at, created_at, id, has_media, workflow_status, status, assigned_user_id)"
        )
        for table, aliases in _SCHEMA_106_ALIASES.items():
            if table not in existing:
                continue
            for canonical, legacy in aliases.items():
                expr = None
                reverse = None
                if table == 'source_channels' and canonical == 'current_storage_bytes':
                    expr = 'CAST(' + _q(legacy) + ' * 1048576 AS INTEGER)'
                    reverse = _q(canonical) + ' / 1048576.0'
                _copy_if_available(conn, table, canonical, legacy, added, report, expr)
                _copy_if_available(conn, table, legacy, canonical, added, report, reverse)
        _copy_if_available(conn, 'ai_usage_logs', 'action', 'task', added, report)
        _copy_if_available(conn, 'ai_usage_logs', 'task', 'action', added, report)
        _copy_if_available(conn, 'voice_profiles', 'name', 'speaker_name', added, report)
        _copy_if_available(conn, 'action_logs', 'details', 'message', added, report)
        # Migrate only documented non-secret metadata fields into newly added native columns.
        for table, prefix, fields in [
            ('ai_api_keys', 'ai_key_meta:', ['usage_count','priority','last_used_at','last_test_status','last_test_message','topic_id','custom_system_instruction']),
            ('ai_usage_logs', 'ai_usage_meta:', ['raw_post_id','media_item_id','ai_key_id','action','status','success','input_chars','output_chars','output_text','error_message','result_file']),
        ]:
            for field in fields:
                if (table, field) not in added:
                    continue
                changed = conn.exec_driver_sql('UPDATE ' + _q(table) + ' SET ' + _q(field) + '=(SELECT json_extract(value,\'$."' + field + '"\') FROM app_settings WHERE key=\'' + prefix + "' || " + _q(table) + '.id AND json_valid(value)) WHERE EXISTS (SELECT 1 FROM app_settings WHERE key=\'' + prefix + "' || " + _q(table) + '.id AND json_valid(value) AND json_type(value,\'$."' + field + '"\') IS NOT NULL)').rowcount
                if changed:
                    report['backfills'].append({'table': table, 'target': field, 'source': 'retained metadata', 'rows': changed})
        if ('editorial_groups', 'topic_id') in added:
            conn.exec_driver_sql("UPDATE editorial_groups SET topic_id=(SELECT CAST(value AS INTEGER) FROM app_settings WHERE key='editorial_group_topic:' || editorial_groups.id AND value NOT GLOB '*[^0-9]*' AND CAST(value AS INTEGER) IN (SELECT id FROM topics))")
        if ('ai_task_routes', 'ai_key_id') in added:
            conn.exec_driver_sql("UPDATE ai_task_routes SET ai_key_id=json_extract(custom_system_instruction,'$.primary_key_id') WHERE json_valid(custom_system_instruction) AND json_extract(custom_system_instruction,'$.primary_key_id') IN (SELECT id FROM ai_api_keys)")
        if ('ai_task_routes', 'provider') in added:
            conn.exec_driver_sql('UPDATE ai_task_routes SET provider=(SELECT provider FROM ai_api_keys WHERE id=ai_task_routes.ai_key_id)')
        if ('outbox_notifications', 'target_chat_id') in added:
            conn.exec_driver_sql('UPDATE outbox_notifications SET target_chat_id=(SELECT telegram_chat_id FROM editorial_groups WHERE id=outbox_notifications.editorial_group_id)')
        if ('outbox_notifications', 'text') in added:
            conn.exec_driver_sql("UPDATE outbox_notifications SET text=json_extract(message_payload_json,'$.text') WHERE json_valid(message_payload_json) AND json_type(message_payload_json,'$.text')='text'")
        if ('outbox_notifications', 'message_payload_json') in added:
            conn.exec_driver_sql("UPDATE outbox_notifications SET message_payload_json=json_object('text',text) WHERE text IS NOT NULL")
        # Preserve wide metric snapshots; only aliases/timestamps are copied, never collapsed.
        if 'raw_post_edit_histories' in existing:
            src = _columns(conn, 'raw_post_edit_histories')
            if {'id','raw_post_id','old_text','new_text','created_at'}.issubset(src):
                conflicts = [x[0] for x in conn.exec_driver_sql("SELECT l.id FROM raw_post_edit_histories l JOIN raw_post_edit_history c ON c.id=l.id WHERE NOT(c.raw_post_id IS l.raw_post_id AND c.previous_text IS COALESCE(l.old_text,'') AND c.edited_at IS l.created_at AND c.new_text IS l.new_text)")]
                count = conn.exec_driver_sql("INSERT INTO raw_post_edit_history(id,raw_post_id,previous_text,edited_at,user_id,new_text,old_text,created_at) SELECT id,raw_post_id,COALESCE(old_text,''),created_at,user_id,new_text,COALESCE(old_text,''),created_at FROM raw_post_edit_histories l WHERE NOT EXISTS(SELECT 1 FROM raw_post_edit_history c WHERE c.id=l.id)").rowcount
                report['history'] = {'copied_rows': count, 'conflicting_ids_retained_in_legacy_table': conflicts, 'legacy_table_retained': True}
        # Identity remains the original key, including databases whose old source-era id remains present.
        for table, column in [('editorial_groups','topic_id'),('ai_task_routes','ai_key_id')]:
            count = conn.exec_driver_sql('SELECT COUNT(*) FROM ' + _q(table) + ' WHERE ' + _q(column) + ' IS NULL').scalar_one()
            if count:
                report['unresolved'].append({'table': table, 'column': column, 'null_existing_rows': count})
    return report
