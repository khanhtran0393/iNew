import os
import sys
import json
import shutil
import zipfile
import platform
import logging
import re
import sqlite3
import tempfile
import uuid
from contextlib import closing
from urllib.parse import quote
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional

from app.config import settings, PROJECT_ROOT
from app.services.proc import FFMPEG_BIN, FFPROBE_BIN, run

logger = logging.getLogger("ak_news.diagnostics")

LOG_TAIL_BYTES = 65536
MAX_LOG_FILES = 10
_SECRET_FIELD = re.compile(r"password|passwd|(?:api|access|refresh)[_-]?(?:key|token|hash)|token|authorization|cookie|secret|license[_-]?(?:key|token)|activation[_-]?(?:code|key)|session[_-]?string", re.I)


def _known_secrets():
    """Read configured credentials for exact redaction, without logging values."""
    from app.services.security_crypto import decrypt_secret
    values = set()
    errors = []

    def collect(value, sensitive=False):
        if isinstance(value, dict):
            for key, child in value.items():
                collect(child, sensitive or bool(_SECRET_FIELD.search(str(key))))
        elif isinstance(value, list):
            for child in value:
                collect(child, sensitive)
        elif sensitive and isinstance(value, str) and len(value.strip()) >= 4:
            values.add(value)
            plain = decrypt_secret(value)
            if len(plain.strip()) >= 4:
                values.add(plain)

    collect(settings.model_dump())
    for name in ("flow_config.json", "flow_accounts.json", "runtime_config.json"):
        path = settings.data_dir / name
        if not path.is_file():
            continue
        try:
            collect(json.loads(path.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError):
            errors.append("Không đọc được thông tin che khóa từ " + name)
    db_path = _resolve_sqlite_db_path()
    if db_path and db_path.is_file():
        try:
            with closing(sqlite3.connect("file:" + quote(db_path.as_posix(), safe="/:") + "?mode=ro", uri=True, timeout=5)) as db:
                db.execute("PRAGMA query_only=ON")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table, columns in (("ai_api_keys", ("api_key", "api_key_encrypted")),
                                       ("publish_targets", ("access_token", "access_token_encrypted"))):
                    if table not in tables:
                        continue
                    available = {row[1] for row in db.execute('PRAGMA table_info("' + table + '")')}
                    for column in columns:
                        if column in available:
                            for row in db.execute('SELECT "' + column + '" FROM "' + table + '"'):
                                collect(row[0], True)
                if "app_settings" in tables:
                    for key, value in db.execute("SELECT key, value FROM app_settings"):
                        collect(value, bool(_SECRET_FIELD.search(key or "")))
        except (OSError, sqlite3.Error):
            errors.append("Không đọc được thông tin che khóa từ database; nhật ký được bỏ qua.")
    return values, errors


def redact_log(text: str, secrets=None) -> str:
    if secrets is None:
        secrets, _ = _known_secrets()
    for value in sorted(secrets, key=len, reverse=True):
        for encoded in {value, quote(value, safe=""), json.dumps(value, ensure_ascii=False)[1:-1]}:
            text = text.replace(encoded, "[đã ẩn]")
    text = re.sub(r"(?im)((?:authorization|proxy-authorization|set-cookie|cookie)\s*[:=]\s*)[^\r\n]+", r"\1[đã ẩn]", text)
    text = re.sub(r"(?i)(\bbearer\s+)[^\s,;\"']+", r"\1[đã ẩn]", text)
    field = r"(?:password|passwd|api[_-]?(?:key|hash)|access[_-]?token|refresh[_-]?token|bot[_-]?token|token|secret(?:[_-]?key)?|license[_-]?(?:key|token)|activation[_-]?(?:key|code)|session[_-]?string)"
    text = re.sub(r"(?i)((?:[\w.-]*" + field + r")[\s\"']*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;&\]}]+)", r"\1[đã ẩn]", text)
    text = re.sub(r"(?i)([?&](?:key|api_key|token|access_token|auth|password)=)[^\s&\"']+", r"\1[đã ẩn]", text)
    text = re.sub(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@", r"\1[đã ẩn]@", text)
    text = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{25,}|\d{6,12}:[A-Za-z0-9_-]{25,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", "[đã ẩn]", text)
    return text


def _log_files():
    directory = settings.data_dir / "logs"
    if not directory.is_dir():
        return []
    return sorted((p for p in directory.glob("*.log") if p.is_file() and not p.is_symlink()),
                  key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_LOG_FILES]


def _tail_text(path):
    with path.open("rb") as stream:
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(max(0, size - LOG_TAIL_BYTES))
        content = stream.read(LOG_TAIL_BYTES)
    if size > LOG_TAIL_BYTES:
        # Do not export a partial first line or a truncated credential value.
        content = content.partition(b"\n")[2]
    return content.decode("utf-8", errors="replace"), size > LOG_TAIL_BYTES


def check_ffmpeg_presence() -> Dict[str, Any]:
    res = {"ffmpeg_available": False, "ffprobe_available": False, "ffmpeg_version": "", "path": FFMPEG_BIN}
    try:
        proc = run([FFMPEG_BIN, "-version"])
        if proc.returncode == 0:
            res["ffmpeg_available"] = True
            res["ffmpeg_version"] = proc.stdout.splitlines()[0] if proc.stdout else ""
    except Exception as e:
        res["ffmpeg_error"] = str(e)

    try:
        proc2 = run([FFPROBE_BIN, "-version"])
        if proc2.returncode == 0:
            res["ffprobe_available"] = True
    except Exception as e:
        res["ffprobe_error"] = str(e)

    return res


def _resolve_sqlite_db_path() -> Optional[Path]:
    db_url = getattr(settings, "DATABASE_URL", "") or ""
    if db_url.startswith("sqlite:///"):
        raw = db_url[len("sqlite:///"):].split("?", 1)[0]
        if raw and raw != ":memory:":
            p = Path(raw)
            if not p.is_absolute():
                p = (PROJECT_ROOT / p).resolve()
            return p
        return None
    return settings.data_dir / "ak_news.db"


def get_system_diagnostics() -> Dict[str, Any]:
    # Disk space check
    data_root = settings.data_dir
    total_b, used_b, free_b = 0, 0, 0
    try:
        usage = shutil.disk_usage(data_root)
        total_b, used_b, free_b = usage.total, usage.used, usage.free
    except Exception:
        pass

    # DB stats
    db_size = 0
    db_file = _resolve_sqlite_db_path()
    if db_file and db_file.exists():
        db_size = db_file.stat().st_size
        wal_file = Path(str(db_file) + "-wal")
        if wal_file.exists():
            db_size += wal_file.stat().st_size

    # Python & OS environment
    info = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "app_name": settings.APP_NAME,
        "app_version": settings.VERSION,
        "platform": sys.platform,
        "os_version": platform.platform(),
        "python_version": sys.version,
        "executable": sys.executable,
        "data_dir": str(settings.data_dir),
        "db_size_bytes": db_size,
        "disk_total_gb": round(total_b / (1024**3), 2),
        "disk_free_gb": round(free_b / (1024**3), 2),
        "ffmpeg_status": check_ffmpeg_presence(),
        "allow_lan": settings.ALLOW_LAN,
    }
    return info


def tail_app_logs(max_lines: int = 150) -> List[str]:
    log_dir = settings.data_dir / "logs"
    if not log_dir.exists():
        return ["No log directory found."]

    log_files = _log_files()
    if not log_files:
        return ["No log files available."]

    latest_log = log_files[0]
    try:
        secrets, errors = _known_secrets()
        if errors:
            return errors
        text, _ = _tail_text(latest_log)
        return redact_log(text, secrets).splitlines()[-max(1, min(int(max_lines), 2000)):]
    except Exception as e:
        return [f"Failed to read log {latest_log.name}: {e}"]


def build_zip() -> Path:
    directory = settings.data_dir / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    out_zip = directory / ("diagnostics_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex + ".zip")
    diag_data = get_system_diagnostics()
    secrets, errors = _known_secrets()
    manifest = {"log_tail_bytes": LOG_TAIL_BYTES, "max_log_files": MAX_LOG_FILES,
                "credential_redaction": True, "logs": [], "errors": errors}
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".diagnostics_", suffix=".part", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("diagnostics.json", redact_log(json.dumps(diag_data, indent=2, ensure_ascii=False), secrets))
            for lf in ([] if errors else _log_files()):
                try:
                    content, truncated = _tail_text(lf)
                    zf.writestr("logs/" + redact_log(lf.name, secrets), redact_log(content, secrets))
                    manifest["logs"].append({"name": redact_log(lf.name, secrets), "tail_only": truncated})
                except OSError:
                    manifest["errors"].append("Không đọc được một tệp nhật ký; tệp đó đã được bỏ qua.")
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        temporary.replace(out_zip)
    finally:
        temporary.unlink(missing_ok=True)
    return out_zip
