import os
import shutil
import hashlib
import logging
from pathlib import Path
from typing import Optional, Dict, Any
from PIL import Image

from app.config import settings, PROJECT_ROOT, LEGACY_DATA_ROOT

logger = logging.getLogger("ak_news.media_storage")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def prepare_media_target_path(post_id: int, filename: str) -> Path:
    folder = settings.raw_media_dir / str(post_id)
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename or "media.bin").name
    if not safe_name or safe_name in (".", ".."):
        safe_name = "media.bin"
    return folder / safe_name


def is_disk_full_or_critical() -> bool:
    usage = shutil.disk_usage(settings.data_dir)
    pct = (usage.used / usage.total) * 100
    return pct >= settings.DISK_WATCHDOG_THRESHOLD_PERCENT


def get_disk_usage() -> Dict[str, Any]:
    usage = shutil.disk_usage(settings.data_dir)
    pct = round((usage.used / usage.total) * 100, 1) if usage.total else 0.0
    root = str(settings.data_dir)
    return {
        "path": root,
        "root_path": root,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "total_gb": round(usage.total / (1024**3), 2),
        "used_gb": round(usage.used / (1024**3), 2),
        "free_gb": round(usage.free / (1024**3), 2),
        "used_percent": pct,
        "is_critical": pct >= settings.DISK_WATCHDOG_THRESHOLD_PERCENT,
    }


def verify_image_integrity(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


def is_local_media_path(path_str: str) -> bool:
    try:
        if not path_str or not isinstance(path_str, str):
            return False
        raw_root = settings.raw_media_dir.resolve()
        edited_root = settings.edited_media_dir.resolve()
        data_root = settings.data_dir.resolve()
        proj_data_root = (PROJECT_ROOT / "data").resolve()

        p_raw = Path(path_str)
        if p_raw.is_absolute():
            p = p_raw.resolve()
            return p.is_relative_to(raw_root) or p.is_relative_to(edited_root)

        norm = path_str.replace("\\", "/").lstrip("/")
        candidates = [(data_root / norm).resolve(), (proj_data_root / norm).resolve()]
        if norm.lower().startswith("data/"):
            stripped = norm[5:].lstrip("/")
            if stripped:
                candidates.append((data_root / stripped).resolve())
                candidates.append((proj_data_root / stripped).resolve())

        for cand in candidates:
            if (cand.is_relative_to(raw_root) or cand.is_relative_to(edited_root)) and cand.exists():
                return True
        return any(cand.is_relative_to(raw_root) or cand.is_relative_to(edited_root) for cand in candidates)
    except Exception:
        return False


def source_quota_allows(db, source_id: int, incoming_bytes: int = 0) -> bool:
    """Ensure source channel has not exceeded storage quota."""
    if is_disk_full_or_critical():
        logger.warning("Disk space critical! Rejecting incoming media.")
        return False
    if db is not None and source_id:
        try:
            from app.models import SourceChannel
            source = db.query(SourceChannel).filter_by(id=source_id).first()
            if source and source.quota_mb and source.quota_mb > 0:
                projected_mb = (source.used_mb or 0.0) + (max(0, incoming_bytes) / (1024 * 1024))
                if projected_mb > float(source.quota_mb):
                    logger.warning(f"Source #{source_id} quota exceeded ({projected_mb:.2f}MB > {source.quota_mb}MB).")
                    return False
        except Exception as e:
            logger.warning(f"Quota check warning for source #{source_id}: {e}")
    return True


def add_source_usage(db, source_id: int, bytes_added: int) -> None:
    from sqlalchemy import func, update
    from app.models import SourceChannel
    if not source_id or bytes_added <= 0:
        return
    try:
        # Concurrent downloads must increment the current database value. A
        # bulk UPDATE doesn't run the mapper's schema-106 alias synchronizer.
        total = func.coalesce(SourceChannel._stored_used_bytes, 0) + bytes_added
        db.execute(update(SourceChannel).where(SourceChannel.id == source_id).values({
            SourceChannel._stored_used_bytes: total,
            SourceChannel._schema106_used_mb: total / 1048576.0,
        }))
        db.commit()
    except Exception:
        db.rollback()
        raise


def dedupe_media_item(db, post_id: int, file_path: Path) -> bool:
    """Check if same media SHA256 was already ingested in another post."""
    if not file_path.exists():
        return False
    try:
        from app.models import MediaItem
        h = file_sha256(file_path)
        q = db.query(MediaItem).filter(MediaItem.file_sha256 == h)
        if post_id:
            q = q.filter(MediaItem.raw_post_id != post_id)
        existing = q.first()
        return existing is not None
    except Exception:
        return False


_watchdog_metadata_only: bool = False

def refresh_disk_watchdog(entered: bool) -> None:
    global _watchdog_metadata_only
    _watchdog_metadata_only = entered

def recompute_source_usage(db) -> None:
    from sqlalchemy import func
    from app.models import SourceChannel, RawPost, MediaItem
    try:
        totals = dict(db.query(RawPost.source_channel_id, func.sum(MediaItem.file_size_bytes))
                      .join(MediaItem, MediaItem.raw_post_id == RawPost.id)
                      .group_by(RawPost.source_channel_id).all())
        for source in db.query(SourceChannel):
            source._stored_used_bytes = int(totals.get(source.id) or 0)
        db.commit()
    except Exception as e:
        logger.warning(f"Error recomputing source storage usage: {e}")
        db.rollback()
