"""Delete library entries without deleting news or files used by other work."""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from sqlalchemy import update

from app.config import resolve_media_path, settings
from app.models import (ActionLog, AppSetting, GeneratedVideo, LipsyncJob,
                        MediaItem, PublishLog, RawPost, VoiceJob, VoiceProfile)


logger = logging.getLogger(__name__)
ACTIVE = ("queued", "pending", "running", "processing", "rendering", "uploading", "checking")


def _path(raw):
    value = str(raw or "")
    # Studio/Fabric persists browser media URLs, rather than bare file paths.
    # Accept only our relative download routes; never reinterpret a remote URL.
    try:
        parsed = urlsplit(value)
        if not parsed.scheme and not parsed.netloc and parsed.path in ("/media/download", "/api/media/download"):
            value = parse_qs(parsed.query).get("path", [""])[-1]
    except ValueError:
        return None
    return resolve_media_path(value, media_only=True)


def _json_paths(value):
    """Resolve only existing, safe local files referenced in saved editor data."""
    if isinstance(value, dict):
        for child in value.values():
            yield from _json_paths(child)
    elif isinstance(value, list):
        for child in value:
            yield from _json_paths(child)
    elif isinstance(value, str):
        path = _path(value)
        if path is not None:
            yield path


def _current_claim(value, lifetime):
    try:
        try:
            decoded = json.loads(value or "")
            stamp = decoded["claimed_at"]
        except (ValueError, TypeError, KeyError):
            stamp = value
        claimed = datetime.fromisoformat(stamp)
        if claimed.tzinfo is None:
            claimed = claimed.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - claimed.astimezone(timezone.utc) < lifetime
    except (ValueError, TypeError):
        return False


def _active_posts(db):
    posts = set()
    for model in (GeneratedVideo, VoiceJob, LipsyncJob, PublishLog):
        posts.update(post_id for (post_id,) in db.query(model.raw_post_id)
                     .filter(model.status.in_(ACTIVE)).all() if post_id is not None)
    leases = {"auto_publish_claim:": timedelta(minutes=15),
              "auto_video_claim:": timedelta(hours=6),
              "video_library_render_claim:": timedelta(hours=6)}
    for key, value in db.query(AppSetting.key, AppSetting.value).all():
        prefix = next((prefix for prefix in leases if key.startswith(prefix)), None)
        # Manual uploads have no lease expiry in the publisher. Its lock remains
        # authoritative until the publisher releases it, including unknown results.
        if key.startswith("publish_upload_lock:") or (prefix and _current_claim(value, leases[prefix])):
            try:
                posts.add(int(key.split(":")[1]))
            except (ValueError, IndexError):
                continue
    for manifest in (settings.outputs_dir / "one_click").glob("*/manifest.json"):
        try:
            run = json.loads(manifest.read_text(encoding="utf-8"))
            if run.get("status") in ("running", "prepared", "rendering"):
                posts.add(int(run["post_id"]))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return posts


def _active_input_paths(db):
    """Protect borrowed library media, including Studio exports without a post."""
    paths = set()
    for (value,) in db.query(AppSetting.value).filter(AppSetting.key.like("video_library_render_claim:%")).all():
        if not _current_claim(value, timedelta(hours=6)):
            continue
        try:
            paths.update(_json_paths(json.loads(value).get("paths", [])))
        except (ValueError, TypeError, AttributeError):
            continue
    return paths


def _references(db, deleting_model, deleting_ids):
    references = set()
    for model, fields in ((GeneratedVideo, ("file_path",)), (MediaItem, ("file_path",)),
                          (VoiceJob, ("output_path",)),
                          (LipsyncJob, ("source_media_path", "audio_path", "output_path")),
                          (VoiceProfile, ("reference_path",))):
        query = db.query(model)
        if model is deleting_model:
            query = query.filter(~model.id.in_(deleting_ids))
        for row in query.all():
            for field in fields:
                path = _path(getattr(row, field))
                if path is not None:
                    references.add(path)
            if model is GeneratedVideo and row.script_json:
                try:
                    references.update(_json_paths(json.loads(row.script_json)))
                except (ValueError, TypeError):
                    pass
    # Saved Studio projects can reference an output as the input of a later edit.
    for project in (settings.data_dir / "studio" / "projects").glob("*.json"):
        try:
            references.update(_json_paths(json.loads(project.read_text(encoding="utf-8"))))
        except (OSError, ValueError, TypeError):
            continue
    return references


def delete_library_entries(db, *, tab, ids, delete_all, actor_id):
    """Delete a tab/selection and stage eligible files until the DB commit succeeds.

    SQLite's write reservation serializes this snapshot with render/publication
    claim writes. Active work is skipped. File failures and shared/editor inputs
    are retained and explicitly counted instead of silently deleting other work.
    """
    staged = []
    try:
        if db.bind.dialect.name == "sqlite":
            db.execute(update(AppSetting).where(AppSetting.key == "video_library_delete_lock")
                       .values(value=AppSetting.value))
        model = GeneratedVideo if tab == "generated" else MediaItem
        query = db.query(model).populate_existing().with_for_update()
        if not delete_all:
            query = query.filter(model.id.in_(set(ids)))
        rows = query.order_by(model.id).all()
        active_posts = _active_posts(db)
        active_paths = _active_input_paths(db)
        skipped = [row.id for row in rows if row.raw_post_id in active_posts
                   or _path(row.file_path) in active_paths
                   or (model is GeneratedVideo and row.status in ACTIVE)]
        selected = [row for row in rows if row.id not in skipped]
        selected_ids = {row.id for row in selected}
        references = _references(db, model, selected_ids) if selected else set()
        candidates = set()
        retained = set()
        owned_root = settings.data_dir.resolve()
        for row in selected:
            path = _path(row.file_path)
            if path is None:
                continue
            # Legacy roots remain readable; deletion only owns the current data root.
            if not path.is_relative_to(owned_root) or path in references:
                retained.add(path)
            else:
                candidates.add(path)
        for path in candidates:
            target = path.with_name(f".{path.name}.inew-delete-{uuid4().hex}")
            try:
                path.rename(target)
                staged.append((path, target))
            except OSError:
                retained.add(path)
                logger.warning("Library deletion retained an inaccessible file: %s", path)
        post_ids = {row.raw_post_id for row in selected if row.raw_post_id is not None}
        for row in selected:
            db.delete(row)
        db.flush()
        if model is MediaItem:
            for post_id in post_ids:
                post = db.get(RawPost, post_id)
                if post is not None:
                    remaining = db.query(MediaItem).filter_by(raw_post_id=post_id).count()
                    post.has_media = remaining > 0
                    post.media_count = remaining
        details = {"tab": tab, "delete_all": delete_all, "ids": sorted(selected_ids),
                   "skipped_ids": skipped, "files_retained": len(retained)}
        if selected:
            db.add(ActionLog(user_id=actor_id, action="delete_video_library", entity_type=tab,
                             details=json.dumps(details, ensure_ascii=False)))
        db.commit()
    except Exception:
        db.rollback()
        for original, temporary in reversed(staged):
            try:
                temporary.rename(original)
            except OSError:
                logger.exception("Could not restore staged library file %s from %s", original, temporary)
        raise

    files_deleted = 0
    for original, temporary in staged:
        try:
            temporary.unlink()
            files_deleted += 1
        except OSError:
            retained.add(original)
            try:
                temporary.rename(original)
            except OSError:
                logger.exception("Could not restore retained library file %s from %s", original, temporary)
            logger.warning("Library deletion retained a file that could not be removed: %s", original)
    count = len(selected)
    message = f"Đã xóa {count} mục."
    if skipped:
        message += f" Giữ lại {len(skipped)} mục đang được xử lý hoặc xuất bản; hãy thử lại khi hoàn tất."
    if retained:
        message += f" Giữ lại {len(retained)} tệp đang được tham chiếu, nằm ngoài thư mục dữ liệu hiện tại hoặc chưa thể xóa."
    return {"success": True, "deleted": count, "skipped": len(skipped), "skipped_ids": skipped,
            "files_deleted": files_deleted, "files_retained": len(retained), "message": message}
