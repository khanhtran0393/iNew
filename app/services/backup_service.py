import os
import gzip
import json
import shutil
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional

from app.config import settings
from app.services.full_backup import backup_full_now, restore_full_backup

logger = logging.getLogger("ak_news.backup")

BACKUP_INTERVAL_HOURS = 6
BACKUP_KEEP_DAYS = 7
INFO_FILE_NAME = "latest_backup_info.json"


def _sqlite_path(url: Optional[str] = None) -> Path:
    db_url = url or settings.DATABASE_URL
    if db_url.startswith("sqlite:///"):
        raw_path = db_url.replace("sqlite:///", "")
        return Path(raw_path).resolve()
    return settings.data_dir / "ak_news.db"


def backup_sqlite_now(keep_days: Optional[int] = None, *, database_path=None, backup_dir=None) -> Dict[str, Any]:
    keep_days = settings.BACKUP_KEEP_DAYS if keep_days is None else keep_days
    if keep_days < 1:
        raise ValueError("Thời gian giữ bản sao lưu phải ít nhất 1 ngày.")
    backup_dir = Path(backup_dir) if backup_dir is not None else settings.backup_dir
    backup_dir.mkdir(parents=True, exist_ok=True)

    db_path = Path(database_path) if database_path is not None else _sqlite_path()
    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found at {db_path}")

    now = datetime.now(timezone.utc)
    ts_str = now.strftime("%Y%m%d_%H%M%S_%f")
    gz_filename = f"ak_news_backup_{ts_str}.db.gz"
    target_gz = backup_dir / gz_filename
    part_gz = backup_dir / f"{gz_filename}.part"

    # Safely take an online consistent SQLite snapshot via native backup API
    import sqlite3
    temp_raw = backup_dir / f"{gz_filename}.raw"
    orig_size = 0
    try:
        src_conn = sqlite3.connect(str(db_path), timeout=60.0)
        dst_conn = sqlite3.connect(str(temp_raw), timeout=60.0)
        try:
            with src_conn, dst_conn:
                src_conn.backup(dst_conn)
        finally:
            src_conn.close()
            dst_conn.close()

        orig_size = temp_raw.stat().st_size
        with open(temp_raw, "rb") as f_in:
            with gzip.open(part_gz, "wb", compresslevel=6) as f_out:
                shutil.copyfileobj(f_in, f_out)
    finally:
        temp_raw.unlink(missing_ok=True)

    if part_gz.exists():
        part_gz.replace(target_gz)

    compressed_size = target_gz.stat().st_size

    # Update latest backup info
    info = {
        "latest_backup_file": target_gz.name,
        "latest_backup_path": str(target_gz),
        "created_at": now.isoformat(),
        "original_size_bytes": orig_size,
        "compressed_size_bytes": compressed_size,
        "compression_ratio": round((compressed_size / orig_size) * 100, 2) if orig_size > 0 else 100.0,
        "kind": "database_only",
        "omissions": ["media", "Studio projects", "Flow configuration", "decryption key"],
        "restore_verified": False,
    }

    info_path = backup_dir / INFO_FILE_NAME
    try:
        info_path.write_text(json.dumps(info, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Could not write {INFO_FILE_NAME}: {e}")

    # Prune older backups
    pruned_count = prune_old_backups(keep_days=keep_days, backup_dir=backup_dir)
    info["pruned_count"] = pruned_count
    logger.info(f"Database backed up to {target_gz.name} ({compressed_size} bytes, pruned {pruned_count} old files)")
    return info


def prune_old_backups(keep_days: Optional[int] = None, *, backup_dir=None) -> int:
    keep_days = settings.BACKUP_KEEP_DAYS if keep_days is None else keep_days
    if keep_days < 1:
        raise ValueError("Thời gian giữ bản sao lưu phải ít nhất 1 ngày.")
    backup_dir = Path(backup_dir) if backup_dir is not None else settings.backup_dir
    if not backup_dir.exists():
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    pruned = 0

    for item in backup_dir.glob("ak_news_backup_*.db.gz"):
        try:
            mtime = datetime.fromtimestamp(item.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                item.unlink(missing_ok=True)
                pruned += 1
        except Exception as e:
            logger.warning(f"Failed to prune old backup {item}: {e}")

    return pruned


def list_backups() -> List[Dict[str, Any]]:
    backup_dir = settings.backup_dir
    if not backup_dir.exists():
        return []

    results = []
    candidates = list(backup_dir.glob("ak_news_backup_*.db.gz")) + list(backup_dir.glob("inew_full_*.inew.zip"))
    for item in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            stat = item.stat()
            results.append({
                "filename": item.name,
                "path": str(item),
                "size_bytes": stat.st_size,
                "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                "kind": "full" if item.name.endswith(".inew.zip") else "database_only",
            })
        except Exception:
            continue
    return results


def get_backup_status() -> Dict[str, Any]:
    backup_dir = settings.backup_dir
    info_path = backup_dir / INFO_FILE_NAME
    latest = None
    if info_path.exists():
        try:
            latest = json.loads(info_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    backups = list_backups()
    if backups and (not latest or latest.get("latest_backup_file") != backups[0]["filename"]):
        latest = backups[0]
    total_size = sum(b["size_bytes"] for b in backups)
    return {
        "backup_enabled": True,
        "interval_hours": settings.BACKUP_INTERVAL_HOURS,
        "keep_days": settings.BACKUP_KEEP_DAYS,
        "backup_dir": str(backup_dir),
        "total_backups": len(backups),
        "total_size_bytes": total_size,
        "latest": latest or (backups[0] if backups else None),
    }


async def backup_worker_loop(interval_hours: Optional[int] = None, initial_delay_seconds: int = 120):
    interval_hours = settings.BACKUP_INTERVAL_HOURS if interval_hours is None else interval_hours
    if interval_hours < 1:
        raise ValueError("Khoảng cách sao lưu phải ít nhất 1 giờ.")
    logger.info(f"Database backup worker started (every {interval_hours}h, initial delay {initial_delay_seconds}s).")
    try:
        await asyncio.sleep(initial_delay_seconds)
    except asyncio.CancelledError:
        return
    while True:
        try:
            await asyncio.to_thread(backup_sqlite_now, keep_days=settings.BACKUP_KEEP_DAYS)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Scheduled backup failed: {e}")
        try:
            await asyncio.sleep(interval_hours * 3600)
        except asyncio.CancelledError:
            break
