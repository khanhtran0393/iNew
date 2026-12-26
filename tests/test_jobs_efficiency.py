import json
import sqlite3
import time
from pathlib import Path

from app.config import settings
from app.services import job_registry
from unittest.mock import patch


def _with_data_root(tmp_path):
    previous = settings.DATA_ROOT_PATH
    settings.DATA_ROOT_PATH = Path(tmp_path)
    return previous


def test_list_jobs_incremental_refresh_includes_new_terminal_statuses(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        old_key = job_registry.register("voice", "old-job", user_id=7, title="Old", status="done")
        time.sleep(0.01)
        active_key = job_registry.register("voice", "active-job", user_id=7, title="Active", status="queued")
        time.sleep(0.01)
        terminal_key = job_registry.register("voice", "terminal-job", user_id=7, title="Terminal", status="failed")

        old = job_registry.get(old_key)
        active = job_registry.get(active_key)
        terminal = job_registry.get(terminal_key)
        result = job_registry.list_jobs(7, limit=50, updated_since=old["updated_at"],
                                       updated_key=old["key"], active_only=True)

        assert [row["key"] for row in result["jobs"]] == [active_key, terminal_key]
        assert result["cursor"] >= active["updated_at"]
        assert result["incremental"] is True
        assert terminal["status"] == "failed"
    finally:
        settings.DATA_ROOT_PATH = previous


def test_job_registry_schema_has_reservation_and_status_indexes(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        job_registry.register("voice", "schema-job", user_id=1, title="Schema")
        path = Path(tmp_path) / "jobs.sqlite3"
        with sqlite3.connect(path) as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(jobs)")}
        assert "ix_jobs_reservation" in indexes
        assert "ix_jobs_user_status_updated" in indexes
    finally:
        settings.DATA_ROOT_PATH = previous


def test_history_sync_due_is_debounced_per_database(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        assert job_registry.history_sync_due(min_interval=60) is True
        assert job_registry.history_sync_due(min_interval=60) is True
        job_registry.mark_history_sync_completed()
        assert job_registry.history_sync_due(min_interval=60) is False
    finally:
        settings.DATA_ROOT_PATH = previous


def test_startup_sync_completion_starts_the_maintenance_interval(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        job_registry.mark_history_sync_completed()
        assert job_registry.history_sync_due(min_interval=60) is False
    finally:
        settings.DATA_ROOT_PATH = previous


def test_updated_since_cursor_includes_same_timestamp_rows_after_key(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        first = job_registry.register("voice", "cursor-a", user_id=4, title="A")
        second = job_registry.register("voice", "cursor-b", user_id=4, title="B")
        with job_registry.connection(True) as db:
            db.execute("UPDATE jobs SET updated_at=1234 WHERE key IN (?,?)", (first, second))
        result = job_registry.list_jobs(4, updated_since=1234, updated_key=first)
        assert [row["key"] for row in result["jobs"]] == [second]
        assert result["cursor"] == 1234
        assert result["cursor_key"] == second
    finally:
        settings.DATA_ROOT_PATH = previous


def test_incremental_cursor_is_oldest_first_and_does_not_skip_pages(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        keys = [job_registry.register("voice", f"batch-{index:03d}", user_id=8, title="Batch")
                for index in range(120)]
        with job_registry.connection(True) as db:
            db.executemany("UPDATE jobs SET updated_at=? WHERE key=?",
                           [(1000 + index, key) for index, key in enumerate(keys)])
        first = job_registry.list_jobs(8, limit=50, updated_since=0)
        second = job_registry.list_jobs(8, limit=50, updated_since=first["cursor"],
                                        updated_key=first["cursor_key"])
        third = job_registry.list_jobs(8, limit=50, updated_since=second["cursor"],
                                       updated_key=second["cursor_key"])
        assert len(first["jobs"]) == 50
        assert len(second["jobs"]) == 50
        assert len(third["jobs"]) == 20
        received = [row["key"] for page in (first, second, third) for row in page["jobs"]]
        assert len(received) == 120
        assert len(set(received)) == 120
    finally:
        settings.DATA_ROOT_PATH = previous


def test_incremental_refresh_returns_rows_that_leave_the_selected_status(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        key = job_registry.register("voice", "status-shift", user_id=6, title="Shift", status="running")
        with job_registry.connection(True) as db:
            db.execute("UPDATE jobs SET updated_at=50 WHERE key=?", (key,))
        with job_registry.connection(True) as db:
            db.execute("UPDATE jobs SET status='done',updated_at=100 WHERE key=?", (key,))
        result = job_registry.list_jobs(6, status="running", updated_since=50, updated_key=key)
        assert result["total"] == 0
        assert result["jobs"][0]["key"] == key
        assert result["jobs"][0]["status"] == "done"
    finally:
        settings.DATA_ROOT_PATH = previous


def test_terminal_rows_skip_expensive_owner_process_checks(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        key = job_registry.register("voice", "terminal-no-probe", user_id=5, title="Done", status="done")
        with job_registry.connection(True) as db:
            db.execute("UPDATE jobs SET owner_pid=?,owner_birth=? WHERE key=?", (123, 456.0, key))
        with patch.object(job_registry, "process_alive", side_effect=AssertionError("terminal owner must not be probed")):
            result = job_registry.list_jobs(5)
        assert result["jobs"][0]["ownership"] == "none"
        assert result["jobs"][0]["can_cancel"] is False
    finally:
        settings.DATA_ROOT_PATH = previous


def test_queue_depth_and_position_are_limited_to_the_calling_user(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        one = job_registry.register("voice", "queue-own-a", user_id=11, title="Own A")
        two = job_registry.register("voice", "queue-own-b", user_id=11, title="Own B")
        job_registry.register("voice", "queue-other", user_id=12, title="Other")
        with job_registry.connection(True) as db:
            db.execute("UPDATE jobs SET created_at=100 WHERE key=?", (one,))
            db.execute("UPDATE jobs SET created_at=200 WHERE key=?", (two,))
        result = job_registry.list_jobs(11)
        assert result["queue_depth"] == 2
        by_key = {row["key"]: row for row in result["jobs"]}
        assert by_key[one]["queue_position"] == 1
        assert by_key[two]["queue_position"] == 2
    finally:
        settings.DATA_ROOT_PATH = previous


def test_resume_is_shown_only_when_manifest_has_reusable_completed_outputs(tmp_path):
    previous = _with_data_root(tmp_path)
    try:
        run_id = "a" * 32
        key = job_registry.register("one_click", run_id, user_id=21, post_id=51,
                                    title="Resume", status="failed")
        base = Path(tmp_path) / "outputs" / "one_click" / run_id
        base.mkdir(parents=True)
        completed = base / "01-script.txt"
        completed.write_text("saved script", encoding="utf-8")
        stages = [
            {"key": "script", "status": "done", "outputs": {"script": str(completed)}},
            {"key": "voice", "status": "failed", "outputs": {}},
        ]
        (base / "manifest.json").write_text(
            json.dumps({"id": run_id, "user_id": 21, "stages": stages}), encoding="utf-8")

        result = job_registry.list_jobs(21)
        assert next(row for row in result["jobs"] if row["key"] == key)["can_resume"] is True

        completed.unlink()
        result = job_registry.list_jobs(21)
        assert next(row for row in result["jobs"] if row["key"] == key)["can_resume"] is False
    finally:
        settings.DATA_ROOT_PATH = previous


def test_jobs_route_does_not_reconcile_on_every_read():
    route = Path("app/web/routes/jobs.py").read_text(encoding="utf-8")
    body = route.split('@router.get("/api/jobs")', 1)[1].split('@router.post', 1)[0]
    assert "recover_dead_owners" not in body
    assert "sync_history" not in body


def test_jobs_route_forwards_timestamp_cursor_and_preserves_user_scope(monkeypatch):
    from types import SimpleNamespace
    from app.services import job_registry
    from app.web.routes import jobs

    captured = {}
    def capture(user_id, privileged, limit, offset, status, **kwargs):
        captured.update(user_id=user_id, privileged=privileged, limit=limit, offset=offset,
                        status=status, **kwargs)
        return {"jobs": [], "total": 0, "offset": offset, "limit": limit}

    monkeypatch.setattr(job_registry, "list_jobs", capture)
    monkeypatch.setattr(job_registry, "recover_dead_owners", lambda: (_ for _ in ()).throw(AssertionError("read path must not recover")))
    monkeypatch.setattr(job_registry, "sync_history", lambda *_: (_ for _ in ()).throw(AssertionError("read path must not reconcile")))
    user = SimpleNamespace(id=9, role=SimpleNamespace(slug="editor"))

    jobs.jobs_list(user=user, limit=20, offset=40, status="running", since=123.5,
                   since_key="voice:previous", active_only=True)

    assert captured == {"user_id": 9, "privileged": False, "limit": 20, "offset": 40,
                        "status": "running", "updated_since": 123.5,
                        "updated_key": "voice:previous", "active_only": True}


def test_jobs_ui_uses_incremental_adaptive_polling():
    script = Path("app/web/static/js/jobs.js").read_text(encoding="utf-8")
    assert "setInterval" not in script
    assert "setTimeout" in script
    assert "params.set('since'" in script
    assert "params.set('since_key'" in script
    assert "data.jobs.length" in script
