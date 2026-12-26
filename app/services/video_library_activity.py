"""Durable activity markers shared by manual video rendering and library cleanup."""
import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from inspect import signature
from uuid import uuid4
from pathlib import Path

from app.config import resolve_media_path
from app.database import SessionLocal
from app.models import AppSetting


MANUAL_RENDER_CLAIM_PREFIX = "video_library_render_claim:"
MANUAL_RENDER_CLAIM_LEASE = timedelta(hours=6)


def _request_input_paths(req):
    """Resolve actual render inputs, without treating captions or other text as paths."""
    raw_paths = []
    for field in ("media_paths", "image_paths"):
        raw_paths.extend(getattr(req, field, None) or [])
    for field in ("background_asset", "voiceover_path", "voiceover_audio", "audio_path"):
        value = getattr(req, field, None)
        if value:
            raw_paths.append(value)
    for scene in getattr(req, "timeline_images", None) or []:
        if isinstance(scene, dict) and scene.get("path"):
            raw_paths.append(scene["path"])
    paths = set()
    for value in raw_paths:
        path = resolve_media_path(value, media_only=True)
        if path is not None:
            paths.add(str(path))
    return sorted(paths)


@contextmanager
def manual_video_activity(post_id, input_paths=()):
    """Reserve a post for this render; concurrent renders keep independent markers."""
    token = uuid4().hex
    key = f"{MANUAL_RENDER_CLAIM_PREFIX}{int(post_id) if post_id is not None else 0}:{token}"
    value = json.dumps({"claimed_at": datetime.now(timezone.utc).isoformat(),
                        "token": token, "kind": "manual", "paths": sorted(set(input_paths))})
    with SessionLocal() as db:
        db.add(AppSetting(key=key, value=value))
        db.commit()
    try:
        yield
    finally:
        with SessionLocal() as db:
            db.query(AppSetting).filter(AppSetting.key == key, AppSetting.value == value).delete(synchronize_session=False)
            db.commit()


def guard_manual_video_render(function):
    """Keep the endpoint's request signature while guarding its entire async work."""
    endpoint_signature = signature(function)

    @wraps(function)
    async def guarded(*args, **kwargs):
        bound = endpoint_signature.bind_partial(*args, **kwargs)
        req = bound.arguments.get("req")
        user = bound.arguments.get("user")
        from app.services import job_registry
        from app.services.tasks import spawn
        job_key = job_registry.register("render", uuid4().hex, getattr(user, "id", None),
                                        getattr(req, "post_id", None), "Xuất video", "queued")

        async def render_work():
            try:
                result = await function(*args, **kwargs)
                success = isinstance(result, dict) and bool(result.get("success") or result.get("ok"))
                raw_path = (result.get("file_path") or result.get("video_path") or result.get("video_rel")) if isinstance(result, dict) else None
                output = resolve_media_path(str(raw_path), media_only=True) if raw_path else None
                if output is None and raw_path and Path(raw_path).is_file():
                    output = Path(raw_path)
                if success and output is not None and output.stat().st_size > 0:
                    job_registry.observe(job_key, status="done", progress=100, output_path=str(output))
                else:
                    job_registry.observe(job_key, status="failed", error=(result.get("error") if isinstance(result, dict) else None)
                                         or "Chưa xác nhận được tệp video hoàn tất")
                return result
            except asyncio.CancelledError:
                state = job_registry.get(job_key)
                job_registry.observe(job_key, status="cancelled" if state and state["cancel_requested"] else "interrupted",
                                     error="Đã dừng xuất video; đầu ra hoàn tất được giữ lại")
                raise
            except Exception as exc:
                job_registry.observe(job_key, status="failed", error=str(getattr(exc, "detail", exc)))
                raise

        with manual_video_activity(getattr(req, "post_id", None), _request_input_paths(req)):
            # Threaded FFmpeg work survives cancellation of its awaiting request.
            # Keep the endpoint task and its claims alive until that work finishes.
            render_task = spawn(render_work(), job_key=job_key)
            try:
                return await asyncio.shield(render_task)
            except asyncio.CancelledError:
                while not render_task.done():
                    try:
                        await asyncio.shield(render_task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not render_task.cancelled():
                    render_task.exception()
                raise

    return guarded
