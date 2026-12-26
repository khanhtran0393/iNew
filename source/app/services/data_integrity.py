"""Read-only reconciliation of SQLite, local assets and durable job history.

Availability is a present observation; missing files do not establish why they
disappeared. No row, job manifest or audit log is repaired by this module.
"""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from app.config import settings, PROJECT_ROOT, LEGACY_DATA_ROOT, ALLOWED_MEDIA_EXTENSIONS


@contextmanager
def readonly_connection(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()


def quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def database_summary(path):
    with readonly_connection(path) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: conn.execute(f"SELECT count(*) FROM {quote_identifier(t)}").fetchone()[0] for t in tables}
        issues = [dict(table=r[0], rowid=r[1], parent=r[2], fk_index=r[3]) for r in conn.execute("PRAGMA foreign_key_check")]
        return {"integrity": [r[0] for r in conn.execute("PRAGMA integrity_check")], "table_counts": counts,
                "foreign_key_violations": issues}


def data_roots(root=None):
    roots = [Path(root).resolve()] if root is not None else [settings.data_dir.resolve(), (PROJECT_ROOT / "data").resolve(), LEGACY_DATA_ROOT.resolve()]
    return list(dict.fromkeys(roots))


def local_reference(value):
    """Return a local path from a saved path or the app's media URL."""
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        return None
    value = value.strip()
    if value.startswith(("/api/media/download?", "/media/download?")):
        value = parse_qs(urlparse(value).query).get("path", [""])[0]
    elif value.startswith(("/outputs/", "/voices/", "/raw_media/", "/studio/", "/lipsync/", "/final_outputs/", "/avatars/", "/edited_media/")):
        value = value[1:]
    elif value.startswith(("http://", "https://", "data:", "blob:", "/static/")):
        return None
    value = unquote(value)
    if "\x00" in value or ".." in value.replace("\\", "/").split("/"):
        return None
    if Path(value).suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS | {".json", ".txt", ".md"}:
        return None
    return value


def resolve_reference(value, roots=None):
    value = local_reference(value)
    if not value:
        return None
    roots = roots or data_roots()
    path = Path(value)
    variants = [value.replace("\\", "/")]
    if variants[0].lower().startswith("data/"):
        variants.append(variants[0][5:])
    candidates = [path] if path.is_absolute() else [r / v for r in roots for v in variants]
    for candidate in candidates:
        candidate = candidate.resolve()
        if any(candidate.is_relative_to(r) for r in roots) and candidate.is_file():
            return candidate
    return None


def strings_in(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from strings_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings_in(item)
    elif isinstance(value, str):
        yield value


def database_references(path):
    """Inspect path fields and structured project metadata, never secret fields."""
    with readonly_connection(path) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({quote_identifier(table)})")]
            selected = [c for c in columns if c.endswith(("_path", "_file", "_json")) or c == "checkpoint" or (table == "app_settings" and c == "value")]
            for column in selected:
                for row in conn.execute(f"SELECT rowid, {quote_identifier(column)} FROM {quote_identifier(table)} WHERE {quote_identifier(column)} IS NOT NULL"):
                    raw = row[1]
                    try:
                        values = strings_in(json.loads(raw)) if isinstance(raw, str) and raw.lstrip().startswith(("{", "[")) else [raw]
                        for value in values:
                            ref = local_reference(value)
                            if ref:
                                yield {"table": table, "rowid": row[0], "column": column, "reference": ref}
                    except (ValueError, TypeError):
                        continue


_OUTPUT_REFERENCE_COLUMNS = {
    "generated_videos": "file_path",
    "voice_jobs": "output_path",
    "lipsync_jobs": "audio_path",
}
_TERMINAL_WITHOUT_OUTPUT = {"failed", "cancelled", "interrupted", "error", "cancel_requested"}


def _missing_references(path, roots):
    """Return missing paths that the owning row still promises to provide.

    Failed/cancelled workers commonly persist their planned output path before
    they start rendering. That path is not an integrity defect when the worker
    has explicitly ended without an output. Completed rows remain strict: a
    missing output is still reported so recovery can be offered.
    """
    missing = []
    with readonly_connection(path) as conn:
        for reference in database_references(path):
            if resolve_reference(reference["reference"], roots):
                continue
            output_column = _OUTPUT_REFERENCE_COLUMNS.get(reference["table"])
            if output_column == reference["column"]:
                row = conn.execute(
                    f"SELECT status FROM {quote_identifier(reference['table'])} WHERE rowid = ?",
                    (reference["rowid"],),
                ).fetchone()
                if row and str(row[0] or "").strip().lower() in _TERMINAL_WITHOUT_OUTPUT:
                    continue
            missing.append(reference)
    return missing


def _audio_observation(path):
    from app.services.proc import FFMPEG_BIN, run
    try:
        result = run([FFMPEG_BIN, "-nostdin", "-v", "info", "-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"], timeout=90)
        match = re.search(r"max_volume:\s*(-?inf|-?[\d.]+) dB", result.stderr)
        maximum = float(match.group(1)) if match else None
        status = "invalid_audio" if result.returncode or maximum is None else ("needs_audio_review" if maximum < -60 else "signal_detected")
        return {"status": status, "max_volume_db": maximum if maximum is not None and maximum != float("-inf") else None,
                "exit_code": result.returncode, "evidence": "\n".join(line.strip() for line in result.stderr.splitlines() if "volume:" in line)}
    except Exception as exc:
        return {"status": "not_verified", "error": str(exc)}


def reconcile_run_availability(run, *, database_path=None, roots=None, video_ids=None):
    """Present-tense status for a historical manifest; never persists changes.

    Jobs/history views should display current_status alongside historical_status.
    Callers listing many runs can provide video_ids from their existing DB query.
    """
    roots = roots or data_roots()
    result = run.get("result") or {}
    historical = run.get("status")
    if video_ids is None:
        path = Path(database_path) if database_path else Path(settings.DATABASE_URL.removeprefix("sqlite:///"))
        with readonly_connection(path) as conn:
            video_ids = {r[0] for r in conn.execute("SELECT id FROM generated_videos")}
    file_ok = bool(resolve_reference(result.get("file_path", ""), roots))
    row_ok = result.get("video_id") in video_ids
    current = ("available" if file_ok and row_ok else "output_unavailable") if historical == "done" else historical
    return {"id": run.get("id"), "post_id": run.get("post_id"), "historical_status": historical,
            "current_status": current, "video_id": result.get("video_id"), "file_available": file_ok,
            "database_record_available": row_ok,
            "availability_note": "Đầu ra hiện không còn khả dụng; cần đối chiếu nhật ký để biết nguyên nhân." if current == "output_unavailable" else None}


def build_integrity_report(database_path=None, *, root=None, inspect_audio=False):
    path = Path(database_path) if database_path else Path(settings.DATABASE_URL.removeprefix("sqlite:///"))
    roots = data_roots(root)
    summary = database_summary(path)
    missing = _missing_references(path, roots)
    history, errors, audio, archives = [], [], [], []
    with readonly_connection(path) as conn:
        tables = summary["table_counts"]
        if "integrity_archives" in tables:
            for row in conn.execute("SELECT entity_table,entity_id,record_kind,observed_at,evidence_json FROM integrity_archives ORDER BY entity_table,entity_id"):
                archives.append({"entity_table": row[0], "entity_id": row[1], "record_kind": row[2],
                                 "observed_at": row[3], "evidence": json.loads(row[4]), "original_identity": "unknown"})
        video_ids = {r[0] for r in conn.execute("SELECT id FROM generated_videos")} if "generated_videos" in tables else set()
        for data_root in roots:
            for manifest in sorted((data_root / "outputs" / "one_click").glob("*/manifest.json")):
                try:
                    run = json.loads(manifest.read_text(encoding="utf-8"))
                    history.append(reconcile_run_availability(run, roots=roots, video_ids=video_ids))
                except (OSError, ValueError) as exc:
                    errors.append({"manifest": str(manifest), "error": str(exc)})
        if "voice_jobs" in tables:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(voice_jobs)")}
            column = "output_path" if "output_path" in columns else "audio_path"
            for row in conn.execute(f"SELECT id,status,{quote_identifier(column)} FROM voice_jobs WHERE status IN ('done','completed','success')"):
                found = resolve_reference(row[2], roots)
                observation = _audio_observation(found) if found and inspect_audio else {"status": "not_verified" if found else "output_unavailable"}
                audio.append({"voice_job_id": row[0], "historical_status": row[1], **observation})
        if "lipsync_jobs" in tables:
            for row in conn.execute("SELECT id,status,audio_path FROM lipsync_jobs WHERE status IN ('done','completed','success')"):
                found = resolve_reference(row[2], roots)
                observation = _audio_observation(found) if found and inspect_audio else {"status": "not_verified" if found else "output_unavailable"}
                audio.append({"lipsync_job_id": row[0], "historical_status": row[1], **observation})
    problems = len(summary["foreign_key_violations"]) + len(archives) + len(missing) + len(errors) + sum(r["current_status"] == "output_unavailable" for r in history) + sum(r["status"] in {"needs_audio_review", "invalid_audio", "output_unavailable"} for r in audio)
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "read_only": True,
            "status": "needs_review" if problems or summary["integrity"] != ["ok"] else "checked",
            **summary, "historical_archives": archives, "missing_references": missing, "one_click_history": history, "manifest_errors": errors,
            "audio": audio, "audio_inspected": inspect_audio,
            "note": "Trạng thái lịch sử được giữ nguyên. Tệp/bản ghi không còn khả dụng không xác định nguyên nhân xóa hoặc mất; cần đối chiếu nhật ký. Có tín hiệu âm thanh chưa chứng minh lời đọc đúng."}
