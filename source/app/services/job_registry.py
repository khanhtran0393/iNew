"""Durable local job ownership and controls, independent of browser page lifetime.

SQLite transactions arbitrate claims between app processes. A stale heartbeat by
itself never proves a live worker stopped; PID creation time prevents PID reuse.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

import psutil
from app.config import settings

ACTIVE = {"queued", "pending", "processing", "running", "rendering", "cancel_requested"}
TERMINAL = {"done", "completed", "ready", "failed", "cancelled", "interrupted"}
LEASE_SECONDS = 30
# Legacy jobs created before process identity was persisted cannot be proven live.
# Recover only the narrow one-click shape with no output after this conservative TTL.
LEGACY_UNKNOWN_ONE_CLICK_TTL_SECONDS = 60 * 60
_PROCESS_BIRTH = psutil.Process(os.getpid()).create_time()
_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY = set()
_HISTORY_SYNC_AT = {}
_PROCESS_ALIVE_CACHE = {}
_PROCESS_ALIVE_CACHE_TTL = 2.0


class JobConflict(ValueError):
    pass


def job_key(kind, ref):
    key = f"{kind}:{ref}"
    if not re.fullmatch(r"[a-z_]+:[a-zA-Z0-9_-]{1,80}", key):
        raise ValueError("Mã tác vụ không hợp lệ")
    return key


def _schema_path():
    return (settings.data_dir / "jobs.sqlite3").resolve()


def _ensure_schema(path):
    """Create/migrate the registry once per database path in this process."""
    key = str(path)
    with _SCHEMA_LOCK:
        if key in _SCHEMA_READY:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=10)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                key TEXT PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL,
                user_id INTEGER, post_id INTEGER, title TEXT NOT NULL,
                status TEXT NOT NULL, progress INTEGER NOT NULL DEFAULT 0,
                error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                owner_pid INTEGER, owner_birth REAL, lease_until REAL,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                resume_count INTEGER NOT NULL DEFAULT 0, checkpoint TEXT, output_path TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS ix_jobs_history ON jobs(user_id,updated_at DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS ix_jobs_reservation ON jobs(kind,user_id,post_id,status)")
            db.execute("CREATE INDEX IF NOT EXISTS ix_jobs_user_status_updated ON jobs(user_id,status,updated_at DESC)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            for name in ("historical_status", "current_status", "availability_note"):
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
            # A reservation is created before the async worker can claim ownership.
            # Keep its process identity so a crash in that small window is recoverable.
            for name, sql_type in (("reservation_pid", "INTEGER"), ("reservation_birth", "REAL"), ("reservation_until", "REAL")):
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {sql_type}")
            db.commit()
            _SCHEMA_READY.add(key)
        finally:
            db.close()


@contextmanager
def connection(write=False):
    path = _schema_path()
    _ensure_schema(path)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=10000")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def process_alive(row):
    """True/False for a known owner; None for an unidentifiable legacy worker."""
    if not row or not row.get("owner_pid") or not row.get("owner_birth"):
        return None
    try:
        worker = psutil.Process(int(row["owner_pid"]))
        return worker.is_running() and abs(worker.create_time()-float(row["owner_birth"])) < .01
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError, ValueError):
        return None


def _cached_process_alive(row):
    """Short-lived liveness cache for list rendering; recovery stays uncached."""
    pid, birth = row.get("owner_pid"), row.get("owner_birth")
    if not pid or not birth:
        return None
    key = (int(pid), float(birth))
    now = time.monotonic()
    cached = _PROCESS_ALIVE_CACHE.get(key)
    if cached and now - cached[0] < _PROCESS_ALIVE_CACHE_TTL:
        return cached[1]
    value = process_alive(row)
    _PROCESS_ALIVE_CACHE[key] = (now, value)
    if len(_PROCESS_ALIVE_CACHE) > 256:
        cutoff = now - _PROCESS_ALIVE_CACHE_TTL
        for item, (stamp, _) in list(_PROCESS_ALIVE_CACHE.items()):
            if stamp < cutoff:
                _PROCESS_ALIVE_CACHE.pop(item, None)
    return value


def reservation_alive(row):
    """True/False for a reservation owner; None for legacy rows without proof."""
    return process_alive({
        "owner_pid": row.get("reservation_pid"),
        "owner_birth": row.get("reservation_birth"),
    })


def get(key):
    with connection() as db:
        row = db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None


def register(kind, ref, user_id=None, post_id=None, title=None, status="queued", created_at=None):
    key = job_key(kind, ref)
    now = time.time()
    with connection(True) as db:
        db.execute("""INSERT OR IGNORE INTO jobs
            (key,kind,ref,user_id,post_id,title,status,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)""", (key, kind, str(ref), user_id, post_id,
            str(title or kind)[:200], status, created_at or now, now))
    return key


def reserve_one_click(ref, user_id, post_id):
    """Reserve before generating a manifest/provider request, including other processes."""
    key = job_key("one_click", ref)
    now = time.time()
    with connection(True) as db:
        other = db.execute("""SELECT * FROM jobs WHERE kind='one_click' AND user_id=? AND post_id=?
            AND status IN ('running','rendering','prepared','queued','cancel_requested') LIMIT 1""",
            (user_id, post_id)).fetchone()
        if other:
            existing = dict(other)
            # A reservation belongs to the process that is about to spawn the
            # worker. If that process is already gone, release the stale gate
            # immediately; waiting for its lease would block the post for 30s.
            if existing.get("reservation_pid") and reservation_alive(existing) is False:
                terminal = "cancelled" if existing.get("cancel_requested") else "interrupted"
                db.execute("""UPDATE jobs SET status=?,error=?,updated_at=?,
                    owner_pid=NULL,owner_birth=NULL,lease_until=NULL,
                    reservation_pid=NULL,reservation_birth=NULL,reservation_until=NULL
                    WHERE key=?""", (terminal,
                    "Tiến trình tạo lượt chạy đã dừng trước khi bắt đầu xử lý", now, existing["key"]))
            else:
                raise JobConflict("Bài viết đã có lượt xử lý đang hoạt động; hãy mở Danh sách tác vụ để tiếp tục")
        db.execute("""INSERT INTO jobs(key,kind,ref,user_id,post_id,title,status,created_at,updated_at,
            reservation_pid,reservation_birth,reservation_until)
            VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?)""", (key, "one_click", ref, user_id, post_id,
            "Tạo video từ bài viết", now, now, os.getpid(), _PROCESS_BIRTH, now + LEASE_SECONDS))
    return key


def claim(key, *, resume=False):
    now = time.time()
    with connection(True) as db:
        raw = db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if not raw:
            raise JobConflict("Không tìm thấy tác vụ để nhận xử lý")
        row = dict(raw)
        alive = process_alive(row)
        if row["status"] in ACTIVE and row.get("owner_pid"):
            if alive is not False or float(row.get("lease_until") or 0) > now:
                raise JobConflict("Tác vụ vẫn do một tiến trình đang hoạt động xử lý")
        reservation_pid = row.get("reservation_pid")
        if row["status"] in ACTIVE and reservation_pid and reservation_pid != os.getpid():
            reservation_state = reservation_alive(row)
            if reservation_state is not False:
                raise JobConflict("Lượt chạy đang được một tiến trình khác khởi tạo")
        if resume and row["resume_count"] >= 3:
            raise JobConflict("Đã tiếp tục ba lần; hãy kiểm tra nguyên nhân trước khi tạo tác vụ mới")
        if resume and row["status"] not in {"failed", "interrupted", "cancelled"}:
            raise JobConflict("Chỉ tiếp tục tác vụ đã dừng")
        db.execute("""UPDATE jobs SET owner_pid=?,owner_birth=?,lease_until=?,
            reservation_pid=NULL,reservation_birth=NULL,reservation_until=NULL,
            status='running',cancel_requested=0,updated_at=?,resume_count=resume_count+?,error=NULL WHERE key=?""",
            (os.getpid(), _PROCESS_BIRTH, now+LEASE_SECONDS, now, int(resume), key))


def rollback_claim(key, previous):
    """Undo ownership when a task could not be submitted to an event loop."""
    if not previous:
        return False
    now = time.time()
    was_active = previous.get("status") in ACTIVE
    status = "interrupted" if was_active else previous.get("status", "queued")
    error = ("Tác vụ chưa được đưa vào hàng đợi xử lý; hãy thử lại"
             if status == "interrupted" else previous.get("error"))
    with connection(True) as db:
        result = db.execute("""UPDATE jobs SET status=?,error=?,updated_at=?,
            resume_count=?,
            owner_pid=NULL,owner_birth=NULL,lease_until=NULL,
            reservation_pid=NULL,reservation_birth=NULL,reservation_until=NULL
            WHERE key=? AND (
              (status IN ('queued','pending','processing','running','rendering','cancel_requested')
               AND ((owner_pid=? AND owner_birth=?)
                    OR (reservation_pid=? AND reservation_birth=?)
                    OR (owner_pid IS NULL AND reservation_pid IS NULL)))
              OR (status='interrupted' AND error=? AND owner_pid IS NULL AND reservation_pid IS NULL)
            )""",
            (status, error, now, int(previous.get("resume_count") or 0), key,
             os.getpid(), _PROCESS_BIRTH, os.getpid(), _PROCESS_BIRTH,
             "Tác vụ chưa được đưa vào hàng đợi xử lý; hãy thử lại"))
        return result.rowcount == 1


def observe(key, *, status=None, progress=None, error=None, checkpoint=None, output_path=None):
    with connection(True) as db:
        raw = db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if not raw:
            return
        row = dict(raw)
        if row.get("owner_pid") and (row["owner_pid"] != os.getpid() or abs(row["owner_birth"]-_PROCESS_BIRTH) > .01):
            if process_alive(row) is not False:
                return
        updates = {"updated_at": time.time()}
        if status is not None:
            updates["status"] = "cancel_requested" if row["cancel_requested"] and status in ACTIVE else status
            if status not in ACTIVE:
                updates.update(owner_pid=None, owner_birth=None, lease_until=None,
                               reservation_pid=None, reservation_birth=None, reservation_until=None)
        if progress is not None:
            updates["progress"] = max(0, min(100, int(progress)))
        if error is not None:
            updates["error"] = str(error)[:1500]
        if checkpoint is not None:
            updates["checkpoint"] = str(checkpoint)[:300]
        if output_path is not None:
            updates["output_path"] = str(output_path)
        db.execute("UPDATE jobs SET "+",".join(f"{name}=?" for name in updates)+" WHERE key=?",
                   (*updates.values(), key))


def heartbeat(key):
    with connection(True) as db:
        db.execute("UPDATE jobs SET lease_until=?,updated_at=? WHERE key=? AND owner_pid=? AND owner_birth=?",
                   (time.time()+LEASE_SECONDS, time.time(), key, os.getpid(), _PROCESS_BIRTH))
        row = db.execute("SELECT cancel_requested FROM jobs WHERE key=?", (key,)).fetchone()
        return bool(row and row[0])


def request_cancel(key):
    with connection(True) as db:
        raw = db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if not raw:
            raise JobConflict("Không tìm thấy tác vụ")
        row = dict(raw)
        if row["status"] not in ACTIVE | {"prepared"}:
            raise JobConflict("Tác vụ đã dừng")
        if row["status"] in ACTIVE and process_alive(row) is None:
            raise JobConflict("Tác vụ cũ chưa có thông tin tiến trình; hãy kiểm tra tại trang gốc trước khi dừng")
        status = "cancelled" if row["status"] == "prepared" or process_alive(row) is False else "cancel_requested"
        db.execute("UPDATE jobs SET status=?,cancel_requested=1,updated_at=? WHERE key=?",
                   (status, time.time(), key))
    return get(key)


def may_recover(key):
    row = get(key)
    return bool(row and row["status"] in ACTIVE and process_alive(row) is False
                and float(row.get("lease_until") or 0) <= time.time())


def _recover_legacy_unknown_one_click(db, now):
    """Recover only stale, output-less legacy one-click rows in this transaction."""
    cutoff = now - LEGACY_UNKNOWN_ONE_CLICK_TTL_SECONDS
    legacy_rows = db.execute("""SELECT key FROM jobs
        WHERE kind='one_click'
          AND status IN ('queued','pending','processing','running','rendering','cancel_requested')
          AND owner_pid IS NULL AND owner_birth IS NULL AND lease_until IS NULL
          AND reservation_pid IS NULL AND reservation_birth IS NULL AND reservation_until IS NULL
          AND output_path IS NULL
          AND updated_at <= ?""", (cutoff,)).fetchall()
    count = 0
    for raw in legacy_rows:
        result = db.execute("""UPDATE jobs SET status='interrupted', error=?, updated_at=?
            WHERE key=? AND status IN ('queued','pending','processing','running','rendering','cancel_requested')""",
                           ("Legacy one-click task was stale with no owner or output; resume from saved history", now, raw["key"]))
        if result.rowcount == 1:
            count += 1
    return count


def recover_legacy_unknown_jobs():
    """Safely recover only proven stale legacy one-click rows."""
    with connection(True) as db:
        return _recover_legacy_unknown_one_click(db, time.time())


def recover_dead_owners():
    with connection(True) as db:
        rows = db.execute("""SELECT * FROM jobs
            WHERE owner_pid IS NOT NULL OR reservation_pid IS NOT NULL""").fetchall()
        count = 0
        now = time.time()
        for raw in rows:
            row = dict(raw)
            if row["status"] not in ACTIVE:
                continue
            owner_dead = bool(row.get("owner_pid")) and process_alive(row) is False                 and float(row.get("lease_until") or 0) <= now
            reservation_dead = bool(row.get("reservation_pid")) and reservation_alive(row) is False
            if owner_dead or reservation_dead:
                status = "cancelled" if row["cancel_requested"] else "interrupted"
                db.execute("""UPDATE jobs SET status=?,error=?,updated_at=?,
                    owner_pid=NULL,owner_birth=NULL,lease_until=NULL,
                    reservation_pid=NULL,reservation_birth=NULL,reservation_until=NULL WHERE key=?""",
                           (status, "Tiến trình đã dừng; đầu ra được giữ để kiểm tra và tiếp tục", now, row["key"]))
                count += 1
        return count + _recover_legacy_unknown_one_click(db, now)


def interrupted(key):
    row = get(key)
    return bool(row and (row["status"] == "interrupted" or may_recover(key)))


def recover_source_states():
    """Reflect proven stopped owners into original rows, preserving unknown owners."""
    from app.database import SessionLocal
    from app.models import VoiceJob, LipsyncJob, GeneratedVideo, AiUsageLog
    models = {"voice": VoiceJob, "lipsync": LipsyncJob, "video": GeneratedVideo, "media": AiUsageLog}
    with connection() as store:
        rows = [dict(row) for row in store.execute("SELECT * FROM jobs WHERE status IN ('interrupted','cancelled')")]
    with SessionLocal() as db:
        for state in rows:
            model = models.get(state["kind"])
            if model is None or not state["ref"].isdecimal():
                continue
            row = db.query(model).filter_by(id=int(state["ref"])).first()
            if row and row.status in ACTIVE:
                row.status = state["status"]
                row.error_message = state["error"] or "Tiến trình đã dừng"
                if hasattr(row, "finished_at"):
                    row.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()


def _stamp(value):
    if not value:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp()


def sync_history(db):
    """Index original histories in one transaction; legacy owners remain unknown."""
    from app.models import VoiceJob, LipsyncJob, GeneratedVideo, AiUsageLog
    from app.services.one_click_video import RunStore
    from app.services.data_integrity import reconcile_run_availability
    video_ids = {row[0] for row in db.query(GeneratedVideo.id).all()}
    records = []
    availability = []
    for path in RunStore().root.glob("*/manifest.json"):
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
            stamp = _stamp(run.get("created_at") or run.get("updated_at")) or path.stat().st_mtime
            records.append((job_key("one_click", run["id"]), "one_click", run["id"], run.get("user_id"),
                run.get("post_id"), "Tạo video từ bài viết", run.get("status", "unknown"), 0,
                run.get("error"), stamp, _stamp(run.get("updated_at")) or stamp,
                next((stage["label"] for stage in run.get("stages", []) if stage["status"] in {"failed", "running"}), ""),
                (run.get("result") or {}).get("file_path")))
            observed = reconcile_run_availability(run, video_ids=video_ids)
            availability.append((observed["historical_status"], observed["current_status"],
                                 observed["availability_note"], job_key("one_click", run["id"])))
        except (OSError, ValueError, KeyError):
            continue
    models = [("voice", VoiceJob, "Giọng đọc"), ("lipsync", LipsyncJob, "Ghép giọng vào video"),
              ("video", GeneratedVideo, "Tạo video"), ("media", AiUsageLog, "AI hình ảnh/video")]
    for kind, model, label in models:
        query = db.query(model)
        if kind == "media":
            from app.services.ai_media import MEDIA_AI_ACTIONS
            query = query.filter(AiUsageLog.action.in_(tuple(MEDIA_AI_ACTIONS)))
        for row in query.order_by(model.id.desc()).yield_per(250):
            stamp = _stamp(getattr(row, "created_at", None)) or time.time()
            records.append((job_key(kind, row.id), kind, str(row.id), getattr(row, "user_id", None),
                getattr(row, "raw_post_id", None), label, row.status or "unknown", getattr(row, "progress", 0) or 0,
                getattr(row, "error_message", None), stamp, _stamp(getattr(row, "finished_at", None)) or stamp, "",
                getattr(row, "output_path", None) or getattr(row, "file_path", None) or getattr(row, "result_file", None)))
    with connection(True) as store:
        for record in records:
            store.execute("""INSERT INTO jobs(key,kind,ref,user_id,post_id,title,status,progress,error,created_at,updated_at,checkpoint,output_path)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                status=excluded.status,progress=excluded.progress,error=excluded.error,
                checkpoint=excluded.checkpoint,output_path=excluded.output_path
                WHERE jobs.owner_pid IS NULL AND jobs.status NOT IN ('cancel_requested','cancelled','interrupted')
                AND (jobs.status!=excluded.status OR jobs.output_path IS NOT excluded.output_path OR jobs.error IS NOT excluded.error)""", record)
        store.executemany("UPDATE jobs SET historical_status=?,current_status=?,availability_note=? WHERE key=?", availability)


def history_sync_due(min_interval=30.0):
    """Return true once per database window so maintenance can reconcile history."""
    key = str(_schema_path())
    now = time.monotonic()
    with _SCHEMA_LOCK:
        previous = _HISTORY_SYNC_AT.get(key, 0.0)
        if now - previous < max(0.0, float(min_interval)):
            return False
        return True


def mark_history_sync_completed():
    """Record a successful startup/maintenance reconciliation for this DB."""
    with _SCHEMA_LOCK:
        _HISTORY_SYNC_AT[str(_schema_path())] = time.monotonic()


def _resume_checkpoint_available(row):
    """Require a readable manifest and at least one complete, reusable stage."""
    if row.get("kind") != "one_click" or row.get("resume_count", 0) >= 3:
        return False
    try:
        from app.services.one_click_video import RunStore
        run = RunStore().read(row["ref"], row["user_id"])
        stages = run.get("stages")
        if not isinstance(stages, list) or not stages:
            return False
        stopped_at = next((index for index, stage in enumerate(stages)
                           if stage.get("status") in {"failed", "running"}), None)
        if stopped_at is None:
            return False
        completed = [stage for stage in stages[:stopped_at] if stage.get("status") == "done"]
        if not completed:
            return False
        for stage in completed:
            outputs = stage.get("outputs")
            if not isinstance(outputs, dict) or not outputs:
                return False
            if any(not isinstance(value, str) or not Path(value).is_file() for value in outputs.values()):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, PermissionError):
        return False


def list_jobs(user_id, privileged=False, limit=100, offset=0, status=None,
              updated_since=None, updated_key=None, active_only=False):
    scope_params = []
    scope_clauses = []
    if not privileged:
        scope_clauses.append("user_id=?")
        scope_params.append(user_id)
    count_clauses, count_params = list(scope_clauses), list(scope_params)
    if status:
        count_clauses.append("status=?")
        count_params.append(status)
    if active_only:
        placeholders = ",".join("?" for _ in ACTIVE)
        count_clauses.append(f"status IN ({placeholders})")
        count_params.extend(sorted(ACTIVE))

    # Incremental refresh must include status transitions out of the selected
    # filter; the client then removes rows that no longer match.
    clauses, params = list(scope_clauses), list(scope_params)
    if updated_since is None:
        if status:
            clauses.append("status=?")
            params.append(status)
        if active_only:
            placeholders = ",".join("?" for _ in ACTIVE)
            clauses.append(f"status IN ({placeholders})")
            params.extend(sorted(ACTIVE))
    if updated_since is not None:
        if updated_key:
            clauses.append("(updated_at > ? OR (updated_at = ? AND key > ?))")
            params.extend((float(updated_since), float(updated_since), str(updated_key)))
        else:
            clauses.append("updated_at >= ?")
            params.append(float(updated_since))
    where = " WHERE "+" AND ".join(clauses) if clauses else ""
    count_where = " WHERE "+" AND ".join(count_clauses) if count_clauses else ""
    order = " ORDER BY updated_at ASC,key" if updated_since is not None else " ORDER BY updated_at DESC,key"
    with connection() as db:
        total = db.execute("SELECT count(*) FROM jobs"+count_where, count_params).fetchone()[0]
        rows = [dict(row) for row in db.execute("SELECT * FROM jobs"+where+order+" LIMIT ? OFFSET ?", (*params, limit, offset))]
        queue_where = "status IN ('queued','pending')"
        queue_params = []
        if not privileged:
            queue_where += " AND user_id=?"
            queue_params.append(user_id)
        queue_depth = int(db.execute("SELECT count(*) FROM jobs WHERE "+queue_where, queue_params).fetchone()[0])
        for row in rows:
            row["queue_position"] = None
            if row["status"] in {"queued", "pending"}:
                before_where = queue_where + " AND (created_at < ? OR (created_at = ? AND key <= ?))"
                before_params = [*queue_params, row["created_at"], row["created_at"], row["key"]]
                row["queue_position"] = int(db.execute(
                    "SELECT count(*) FROM jobs WHERE "+before_where, before_params).fetchone()[0])
    for row in rows:
        alive = _cached_process_alive(row) if row["status"] in ACTIVE else None
        row["ownership"] = ("live" if alive else ("unknown" if alive is None else "stopped")) if row["status"] in ACTIVE else "none"
        row["can_cancel"] = row["status"] == "prepared" or (row["status"] in ACTIVE and alive is not None)
        row["can_resume"] = (row["status"] in {"failed", "cancelled", "interrupted"}
                             and _resume_checkpoint_available(row))
        row["updated_label"] = datetime.fromtimestamp(row["updated_at"], timezone.utc).astimezone().strftime("%d/%m/%Y %H:%M:%S")
        row["queue_depth"] = queue_depth
        row["detail_url"] = (f"/editor/video?post_id={row['post_id']}&run={row['ref']}" if row["kind"] == "one_click"
                             else "/voice" if row["kind"] == "voice" else "/videos")
        row["created_label"] = datetime.fromtimestamp(row["created_at"], timezone.utc).astimezone().strftime("%d/%m/%Y %H:%M")
        # Never return internal owner/process identifiers or raw input text.
        for name in ("owner_pid", "owner_birth", "lease_until", "reservation_pid",
                     "reservation_birth", "reservation_until", "cancel_requested"):
            row.pop(name, None)
    cursor = max((float(row["updated_at"]) for row in rows), default=float(updated_since or 0.0))
    cursor_key = max((row["key"] for row in rows if float(row["updated_at"]) == cursor),
                     default=str(updated_key or ""))
    return {"jobs": rows, "total": total, "offset": offset, "limit": limit,
            "cursor": cursor, "cursor_key": cursor_key,
            "incremental": updated_since is not None, "queue_depth": queue_depth}
