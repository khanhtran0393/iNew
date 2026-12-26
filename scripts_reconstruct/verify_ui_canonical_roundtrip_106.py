"""Exercise real settings/topic handlers on new backups of upgraded QA databases.

No app server, migration, provider, media, production DB, or production data root
is used. All created AI keys deliberately have blank credentials.
"""
from pathlib import Path
import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[1]
TASKS = ("rewrite", "verify", "auto_video", "smart_crop", "image_gen", "media_describe", "video_summary")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def worker(args):
    sys.path.insert(0, str(ROOT))
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from starlette.requests import Request
    from fastapi import HTTPException
    from app.database import engine
    from app.models import AiApiKey, AiTaskRoute, AppSetting, EditorialGroup, SourceChannel, Topic, TopicSource, User
    from app.services.ai_key_router import resolve_candidates
    from app.web.routes.settings_routes import ai_config_page, ai_routes_save
    from app.web.routes.topics import create_editorial_group, delete_topic
    from urllib.parse import urlencode

    @event.listens_for(engine, "connect")
    def foreign_keys(dbapi_conn, record):
        dbapi_conn.execute("PRAGMA foreign_keys=" + str(args.fk))

    engine.dispose()
    db = Session(engine)
    checks = []
    write_sql = {}

    @event.listens_for(engine, "before_cursor_execute")
    def capture_writes(conn, cursor, statement, parameters, context, executemany):
        import re
        match = re.match(r'\s*(INSERT INTO|UPDATE|DELETE FROM)\s+["`]?([A-Za-z_][A-Za-z0-9_]*)', statement, re.I)
        if match:
            name = match.group(2) + ":" + match.group(1).upper()
            write_sql[name] = write_sql.get(name, 0) + 1

    def check(name, passed, **evidence):
        checks.append({"name": name, "passed": bool(passed), **evidence})

    def request(form=None):
        raw = urlencode(form or {}).encode()
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": raw, "more_body": False}

        return Request({"type": "http", "method": "POST" if form is not None else "GET",
                        "scheme": "http", "server": ("127.0.0.1", 1), "client": ("127.0.0.1", 1),
                        "path": "/settings/ai", "root_path": "", "query_string": b"",
                        "headers": [(b"content-type", b"application/x-www-form-urlencoded")]}, receive)

    def project(code="rewrite"):
        response = ai_config_page(request(), user=user, db=db)
        return response.context["routes"].get(code, []), response

    def save(form):
        return asyncio.run(ai_routes_save(request(form), user=user, db=db))

    def route_state(route_id):
        db.expire_all()
        row = db.get(AiTaskRoute, route_id)
        return None if row is None else {column.key: getattr(row, column.key) for column in AiTaskRoute.__mapper__.column_attrs}

    def deletion_rejected(topic, kind, child_id, setting_key=None):
        try:
            response = delete_topic(topic.id, user=user, db=db)
            status, detail = response.status_code, None
        except HTTPException as exc:
            status, detail = exc.status_code, exc.detail
        except Exception as exc:
            status, detail = type(exc).__name__, str(getattr(exc, "orig", exc))[:250]
            db.rollback()
        db.expire_all()
        child_type = EditorialGroup if kind.startswith("editorial_group") else AiApiKey
        child = db.get(child_type, child_id)
        expected_topic_id = None if kind == "editorial_group_legacy_link" else topic.id
        check("topic_delete_blocks_" + kind, status == 409 and db.get(Topic, topic.id) is not None
              and child is not None and child.topic_id == expected_topic_id
              and (setting_key is None or db.get(AppSetting, setting_key) is not None),
              status=status, detail=detail, child_preserved=child is not None,
              setting_preserved=setting_key is None or db.get(AppSetting, setting_key) is not None)

    try:
        fk = db.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one()
        check("requested_foreign_key_mode", fk == args.fk, foreign_keys=fk)
        if Path(engine.url.database).resolve() != args.db.resolve():
            raise RuntimeError("QA engine did not bind the explicitly named disposable clone")
        priority_nullable = not next(row[3] for row in db.connection().exec_driver_sql("PRAGMA table_info(ai_task_routes)") if row[1] == "priority")
        legacy_topic_id_nullable = not next(row[3] for row in db.connection().exec_driver_sql("PRAGMA table_info(editorial_groups)") if row[1] == "topic_id")
        # QA setup mutates this disposable backup only, through the actual ORM.
        db.query(AiApiKey).update({AiApiKey.is_active: False})
        db.query(AiTaskRoute).filter(AiTaskRoute.task_code.in_(TASKS)).delete(synchronize_session=False)
        tag = uuid.uuid4().hex[:12]
        user = db.query(User).first()
        if user is None:
            raise RuntimeError("Upgraded QA database has no user for handler rendering")
        keys = []
        for name, priority in (("canonical", 1), ("legacy-conflict", 4), ("backup", 5), ("changed", 2), ("lower-priority", 3)):
            key = AiApiKey(provider="openai", label="UI QA " + name + " " + tag,
                           api_key_encrypted="", model="qa-" + name, purpose="general",
                           priority=priority, is_active=True)
            db.add(key)
            db.flush()
            keys.append(key)
        primary, legacy, backup, changed, lower = keys
        low = AiTaskRoute(task_code="rewrite", ai_key_id=lower.id, provider="openai", model="qa-lower-route", priority=2,
                          custom_system_instruction=json.dumps({"system_instruction": "Keep lower route guidance", "fallback_key_ids": [backup.id]}))
        db.add(low)
        db.flush()
        metadata = {"primary_key_id": legacy.id, "backup_key_id": backup.id, "backup_provider": "openai",
                    "backup_model": "qa-backup-route", "system_instruction": "Keep editorial guidance",
                    "fallback_key_ids": [lower.id], "future_option": {"retain": True}}
        high = AiTaskRoute(task_code="rewrite", ai_key_id=primary.id, provider="openai", model="qa-canonical-route", priority=1,
                           custom_system_instruction=json.dumps(metadata))
        db.add(high)
        db.flush()
        tie = AiTaskRoute(task_code="rewrite", ai_key_id=legacy.id, provider="openai", model="qa-tie-route", priority=1)
        null_priority = AiTaskRoute(task_code="rewrite", ai_key_id=backup.id, provider="openai", model="qa-null-route", priority=9)
        db.add_all([tie, null_priority])
        db.flush()
        if priority_nullable:
            null_priority.priority = None
        untouched = AiTaskRoute(task_code="verify", ai_key_id=primary.id, provider="openai", model="qa-untouched", priority=1,
                                custom_system_instruction="Keep plain text guidance")
        db.add(untouched)
        db.commit()
        ids = {"high": high.id, "low": low.id, "tie": tie.id, "null": null_priority.id, "untouched": untouched.id}
        preserved = {name: route_state(ids[name]) for name in ("low", "tie", "null", "untouched")}

        shown, response = project()
        actual = resolve_candidates("rewrite")[0]
        check("get_canonical_priority_matches_runtime", shown and shown[0]["ai_key_id"] == actual["key_id"] == primary.id
              and shown[0]["model"] == actual["model"] == "qa-canonical-route",
              shown=shown, runtime={"key_id": actual["key_id"], "model": actual["model"], "route_priority": actual["route_priority"]},
              rendered_html_bytes=len(response.body))
        check("get_legacy_conflict_does_not_override_fk", shown and shown[0]["ai_key_id"] != legacy.id,
              canonical_key_id=primary.id, conflicting_legacy_key_id=legacy.id)
        check("get_backup_compatible", len(shown) == 2 and shown[1]["ai_key_id"] == backup.id and shown[1]["model"] == "qa-backup-route")

        single = AiTaskRoute(task_code="image_gen", ai_key_id=primary.id, provider="openai", model="qa-single-canonical", priority=1,
                             custom_system_instruction=json.dumps({"primary_key_id": legacy.id}))
        db.add(single)
        db.commit()
        single_shown, _ = project("image_gen")
        check("get_canonical_fk_precedence_on_single_route", single_shown and single_shown[0]["ai_key_id"] == primary.id,
              shown=single_shown, canonical_key_id=primary.id, conflicting_legacy_key_id=legacy.id)

        result = save({"rewrite__key0": str(changed.id), "rewrite__model0": "qa-changed-route",
                       "rewrite__key1": str(backup.id), "rewrite__model1": "qa-changed-backup"})
        current = route_state(ids["high"])
        current_meta = json.loads(current["custom_system_instruction"])
        check("save_targets_highest_priority_route", result.status_code == 303 and current["ai_key_id"] == changed.id
              and current["model"] == "qa-changed-route" and current["priority"] == 1, route_id=ids["high"])
        for name in ("low", "tie", "null", "untouched"):
            check("save_preserves_" + name + "_route", route_state(ids[name]) == preserved[name], route_id=ids[name])
        check("save_preserves_routing_and_editorial_metadata", current_meta.get("system_instruction") == metadata["system_instruction"]
              and current_meta.get("fallback_key_ids") == metadata["fallback_key_ids"]
              and current_meta.get("future_option") == metadata["future_option"])
        shown, _ = project()
        actual = resolve_candidates("rewrite")[0]
        check("save_get_runtime_roundtrip", shown and shown[0]["ai_key_id"] == actual["key_id"] == changed.id
              and shown[0]["model"] == actual["model"] == "qa-changed-route",
              shown=shown, runtime={"key_id": actual["key_id"], "model": actual["model"]})

        save({"verify__key0": str(changed.id), "verify__model0": "qa-plain-guidance"})
        plain_meta = json.loads(route_state(ids["untouched"])["custom_system_instruction"])
        check("save_preserves_plain_instruction", plain_meta.get("system_instruction") == "Keep plain text guidance")
        save({"rewrite__key0": str(changed.id), "rewrite__model0": "qa-changed-route", "rewrite__key1": ""})
        without_backup = json.loads(route_state(ids["high"])["custom_system_instruction"])
        check("clear_backup_preserves_fallbacks", not any(key in without_backup for key in ("backup_key_id", "backup_provider", "backup_model"))
              and without_backup.get("fallback_key_ids") == [lower.id] and without_backup.get("system_instruction") == metadata["system_instruction"])

        before_unknown = route_state(ids["high"])
        try:
            save({"rewrite__key0": "2147483647", "rewrite__model0": "qa-unknown"})
            unknown_status = None
        except HTTPException as exc:
            unknown_status = exc.status_code
            db.rollback()
        check("unknown_key_rejected_without_reassignment", unknown_status == 422 and route_state(ids["high"]) == before_unknown,
              status=unknown_status)

        # Legacy primary metadata is used only while canonical FK is absent.
        legacy_row = AiTaskRoute(task_code="auto_video", ai_key_id=None, provider="openai", model="qa-legacy-route", priority=1,
                                 custom_system_instruction=json.dumps({"primary_key_id": legacy.id}))
        db.add(legacy_row)
        db.commit()
        legacy_shown, _ = project("auto_video")
        check("missing_fk_uses_legacy_primary", legacy_shown and legacy_shown[0]["ai_key_id"] == legacy.id)

        # An unavailable explicit FK is not silently replaced with a provider key.
        if not args.fk:
            missing = AiTaskRoute(task_code="smart_crop", ai_key_id=2147483646, provider="openai", model="qa-unavailable", priority=1,
                                  custom_system_instruction=json.dumps({"primary_key_id": legacy.id}))
            db.add(missing)
            db.commit()
            missing_shown, _ = project("smart_crop")
            check("unavailable_fk_not_reassigned", missing_shown and missing_shown[0]["ai_key_id"] == 2147483646)

        other_before = route_state(ids["untouched"])
        save({"rewrite__key0": "", "rewrite__key1": ""})
        shown, _ = project()
        check("automatic_clears_explicit_task_routes", not shown and db.query(AiTaskRoute).filter_by(task_code="rewrite").count() == 0,
              remaining_rows=db.query(AiTaskRoute).filter_by(task_code="rewrite").count())
        check("automatic_preserves_other_tasks", route_state(ids["untouched"]) == other_before)

        group_topic = Topic(name="UI QA group " + tag, slug="ui-qa-group-" + tag)
        key_topic = Topic(name="UI QA key " + tag, slug="ui-qa-key-" + tag)
        free_topic = Topic(name="UI QA free " + tag, slug="ui-qa-free-" + tag)
        db.add_all([group_topic, key_topic, free_topic])
        db.commit()
        create_editorial_group(title="UI QA group " + tag, name=None, telegram_chat_id=-int("8" + str(int(tag[:8], 16))),
                               topic_id=group_topic.id, user=user, db=db)
        group = db.query(EditorialGroup).filter_by(topic_id=group_topic.id).one()
        setting_key = "editorial_group_topic:" + str(group.id)
        scoped_key = AiApiKey(provider="openai", label="UI QA scoped " + tag, api_key_encrypted="", model="qa-scoped",
                              topic_id=key_topic.id, is_active=False)
        db.add(scoped_key)
        db.commit()
        deletion_rejected(group_topic, "editorial_group", group.id, setting_key)
        deletion_rejected(key_topic, "ai_api_key", scoped_key.id)

        legacy_topic = Topic(name="UI QA legacy link " + tag, slug="ui-qa-legacy-link-" + tag)
        db.add(legacy_topic)
        db.flush()
        if legacy_topic_id_nullable:
            legacy_group = EditorialGroup(title="UI QA legacy group " + tag,
                                          telegram_chat_id=-int("7" + str(int(tag[4:12], 16))))
            db.add(legacy_group)
            db.flush()
            legacy_link_key = "editorial_group_topic:" + str(legacy_group.id)
            db.add(AppSetting(key=legacy_link_key, value=str(legacy_topic.id)))
            db.commit()
            deletion_rejected(legacy_topic, "editorial_group_legacy_link", legacy_group.id, legacy_link_key)
        else:
            check("native_legacy_group_topic_is_not_null", True,
                  detail="The original physical schema cannot contain a group without its topic_id")

        source = SourceChannel(title="UI QA source " + tag, source_type="web", quota_mb=1024, url="http://127.0.0.1/ui-qa/" + tag)
        db.add(source)
        db.flush()
        association = TopicSource(topic_id=free_topic.id, source_channel_id=source.id)
        legacy_setting = AppSetting(key="editorial_group_topic:qa-" + tag, value=str(free_topic.id))
        db.add_all([association, legacy_setting])
        db.commit()
        free_id, source_id, association_id, legacy_setting_key = free_topic.id, source.id, association.id, legacy_setting.key
        response = delete_topic(free_id, user=user, db=db)
        db.expire_all()
        check("unreferenced_delete_preserves_topic_source_cleanup", response.status_code == 303 and db.get(Topic, free_id) is None
              and db.get(TopicSource, association_id) is None and db.get(SourceChannel, source_id) is not None
              and db.get(AppSetting, legacy_setting_key) is None)
        response = delete_topic(2147483645, user=user, db=db)
        check("missing_topic_delete_remains_idempotent", response.status_code == 303)
        check("qa_credentials_remain_blank", all(key.api_key_encrypted == "" for key in keys + [scoped_key]))
    except Exception as exc:
        db.rollback()
        checks.append({"name": "unexpected_error", "passed": False, "error": type(exc).__name__, "detail": str(exc)[:500], "traceback": traceback.format_exc()})
    finally:
        db.close()
        engine.dispose()
    report = {"database": str(args.db), "foreign_keys": args.fk, "checks": checks, "actual_orm_write_sql": write_sql,
              "passed": bool(checks) and all(item["passed"] for item in checks)}
    args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"database": args.db.name, "foreign_keys": args.fk, "passed": report["passed"],
                      "checks_passed": sum(item["passed"] for item in checks), "checks_total": len(checks),
                      "failed_checks": [item["name"] for item in checks if not item["passed"]]}, ensure_ascii=False))
    return 0 if report["passed"] else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, action="append")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--fk", type=int, choices=(0, 1))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.db:
        return worker(args)
    if not args.source or not args.output:
        parser.error("--source and --output are required")
    args.output.mkdir(parents=True, exist_ok=False)
    backups = args.output / "source-before"
    for relative in ("app/web/routes/settings_routes.py", "app/web/routes/topics.py",
                     "source/app/web/routes/settings_routes.py", "source/app/web/routes/topics.py"):
        target = backups / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    outcomes = []
    for source in args.source:
        source = source.resolve()
        for fk in (0, 1):
            db_path = (args.output / (source.stem.split("-routing-")[0] + "-ui-fk" + str(fk) + ".sqlite3")).resolve()
            with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original, sqlite3.connect(db_path) as backup:
                original.backup(backup)
            data_root = args.output.resolve() / (db_path.stem + "-data")
            data_root.mkdir()
            # Local config files prevent legacy Flow account/config migration.
            (data_root / "flow_config.json").write_text("{}", encoding="utf-8")
            (data_root / "flow_accounts.json").write_text('{"accounts": []}', encoding="utf-8")
            env = os.environ.copy()
            env.update({"DATABASE_URL": "sqlite:///" + db_path.as_posix(), "DATA_ROOT_PATH": str(data_root),
                        "PYTHONDONTWRITEBYTECODE": "1", "SECRET_KEY": "ui-qa-local-only", "APP_ENV": "test"})
            for key in ("AI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
                        "POLLINATIONS_API_KEY", "TELEGRAM_BOT_TOKEN", "BOT_TOKEN"):
                env[key] = ""
            report = args.output / (db_path.stem + "-report.json")
            command = [sys.executable, str(Path(__file__).resolve()), "--db", str(db_path), "--fk", str(fk), "--report", str(report.resolve())]
            result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            (args.output / (db_path.stem + "-stdout.log")).write_text(result.stdout, encoding="utf-8")
            (args.output / (db_path.stem + "-stderr.log")).write_text(result.stderr, encoding="utf-8")
            print(result.stdout.strip())
            if result.stderr:
                print(result.stderr.strip(), file=sys.stderr)
            outcomes.append({"source": str(source), "backup": str(db_path), "foreign_keys": fk,
                             "returncode": result.returncode, "report": str(report)})
    summary = {"outcomes": outcomes, "passed": all(row["returncode"] == 0 for row in outcomes),
               "code_sha256": {relative: sha256(ROOT / relative) for relative in ("app/web/routes/settings_routes.py", "app/web/routes/topics.py",
                   "source/app/web/routes/settings_routes.py", "source/app/web/routes/topics.py")}}
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
