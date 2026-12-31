import asyncio
import json
from pathlib import Path
from urllib.parse import quote
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import RawPost, User
from app.web.auth import require_editor
from app.services import one_click_video as flow
from app.services import job_registry
from app.services.tasks import spawn, run_blocking

router = APIRouter(prefix="/api/one-click", tags=["one-click"])


def close_unstarted_run(run_id: str, error: BaseException, run=None) -> None:
    """Close a reservation when startup fails before a worker owns the run."""
    try:
        message = f"Không khởi động được lượt chạy: {error}"
        if run is not None:
            flow.RunStore().fail(run, message)
            return
        job_registry.observe(
            job_registry.job_key("one_click", run_id),
            status="failed",
            error=message,
        )
    except Exception:
        # Cleanup must never hide the original startup failure.
        pass


def start_preparation(store, run):
    """Persist then hand preparation to the managed task owner, closing failures."""
    task = None
    preparation = None
    try:
        store.save(run)
        preparation = flow.prepare(run)
        task = spawn(preparation, job_key=job_registry.job_key("one_click", run["id"]))
        return task
    except BaseException as exc:
        close_unstarted_run(run["id"], exc, run)
        raise
    finally:
        # Failed claims never transfer this coroutine to an event loop.
        if preparation is not None and task is None:
            preparation.close()


class StartRequest(BaseModel):
    post_id: int
    options: dict = Field(default_factory=dict)
    image_source: Literal["saved", "configured", "source_photo"] = "saved"


class PreflightRequest(BaseModel):
    post_id: int
    options: dict = Field(default_factory=dict)
    image_source: Literal["saved", "configured", "source_photo"] = "saved"


class RetryRequest(BaseModel):
    image_source: Literal["saved", "configured", "source_photo"] | None = None


class ApplyNarrationRequest(BaseModel):
    expected_revision: str = Field(min_length=64, max_length=64)
    narration_hash: str = Field(min_length=64, max_length=64)


def editable_run_post(db, run, user):
    post = db.query(RawPost).filter_by(id=run["post_id"]).first()
    if not post or post.deleted_at:
        raise HTTPException(404, "Không tìm thấy bài")
    if user.role_slug not in ("admin", "lead") and post.assigned_to != user.id:
        raise HTTPException(403, "Chỉ người phụ trách hoặc trưởng ban được sửa bài này")
    return post


def narration_draft(run):
    import hashlib
    path = flow.RunStore().folder(run["id"]) / "02-narration.txt"
    if not path.is_file():
        raise HTTPException(404, "Lượt chạy chưa có nháp lời bình")
    text = path.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode()).hexdigest()


@router.get("/{run_id}/narration-preview")
def preview_narration(run_id: str, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    import difflib
    from app.services.editorial_workflow import editorial_revision
    run = owned_run(run_id, user)
    post = editable_run_post(db, run, user)
    text, digest = narration_draft(run)
    return {"success": True, "narration": text, "current_edited_text": post.edited_text or "", "narration_hash": digest,
            "expected_revision": editorial_revision(post), "workflow_status": post.workflow_status,
            "diff": "\n".join(difflib.unified_diff((post.edited_text or "").splitlines(), text.splitlines(),
                                                      fromfile="Bản biên tập đang lưu", tofile="Nháp lời bình", lineterm=""))}


@router.post("/{run_id}/apply-narration")
def apply_narration(run_id: str, req: ApplyNarrationRequest, user: User = Depends(require_editor),
                    db: Session = Depends(get_db)):
    from app.services.editorial_workflow import save_editorial_content, EditorialConflict
    run = owned_run(run_id, user)
    post = editable_run_post(db, run, user)
    text, digest = narration_draft(run)
    if digest != req.narration_hash:
        raise HTTPException(409, "Nháp lời bình đã thay đổi; hãy xem lại thay đổi trước khi áp dụng")
    try:
        return save_editorial_content(db, post, user.id, text, expected_revision=req.expected_revision)
    except EditorialConflict as exc:
        raise HTTPException(409, str(exc)) from exc


def saved_run_settings(db, post_id):
    from app.services.flow_service import get_flow_config
    from app.services.studio_store import load_project, StudioError
    from app.services.voice_studio import get_default_video_voice
    image = get_flow_config()
    # Never put provider credentials in the manifest/status response.
    try:
        studio = load_project(post_id)
        if not isinstance(studio, dict) or ("objects" in studio and not isinstance(studio["objects"], list)):
            raise ValueError("Thiết kế Studio không có cấu trúc hợp lệ")
        studio_error = None
    except (OSError, ValueError, StudioError):
        studio, studio_error = {}, "Thiết kế đã lưu không đọc được; dùng bố cục Studio mặc định"
    return {"voice_key": get_default_video_voice(db),
            "image": {key: image.get(key) for key in ("engine", "model")},
            "studio": studio, "studio_warning": studio_error, "allow_fallbacks": False}


def validate_preparation_settings(saved, config, user, db=None, post=None, image_source="saved"):
    """Use the same read-only checks for the preflight endpoint and Start."""
    from app.services.readiness import build_one_click_preflight
    result = build_one_click_preflight(db, post, user, config, saved, image_source)
    if not result["ok"]:
        messages = [check["message"] for check in result["checks"]
                    if check["required"] and check["status"] != "passed"]
        raise HTTPException(422, {"message": "Cần hoàn tất điều kiện trước khi tạo video",
                                  "readiness": result, "errors": messages})
    return result


def studio_design(project):
    """Compare saved design choices without the content that one-click replaces."""
    if not isinstance(project, dict):
        return project
    result = {key: value for key, value in project.items() if key not in {
        "saved_at", "saved_by", "headline", "timeline_images", "subtitle_cues", "subtitles_srt",
        "voice_audio_path", "voice_duration", "voice", "objects", "trim"}}
    result["voice"] = {key: value for key, value in (project.get("voice") or {}).items()
                       if key not in {"text", "language", "voice_key"}}
    objects, caption = [], None
    for obj in project.get("objects", []):
        if obj.get("inewAutoGenerated"):
            if caption is None and obj.get("inewKind") == "text":
                caption = {key: value for key, value in obj.items()
                           if key not in {"text", "inewName", "inewStart", "inewEnd"}}
            continue
        objects.append({key: value for key, value in obj.items()
                        if not (obj.get("inewRole") == "headline" and key == "text")})
    result["objects"] = objects
    result["caption_style"] = caption
    return result


def same_run_settings(run, saved, image_source="saved"):
    previous = run.get("settings", {})
    design = run.get("applied_studio", previous.get("studio", {}))
    override = previous.get("image_override") or {}
    image_match = (override.get("engine") == "source_photo"
                   if image_source == "source_photo"
                   else override.get("engine") != "source_photo")
    return (previous.get("voice_key") == saved.get("voice_key")
            and previous.get("image") == saved.get("image")
            and image_match
            and studio_design(design) == studio_design(saved.get("studio", {})))


def refresh_export_design(run, saved):
    """Refresh only the saved layout; retain the completed generation artifacts."""
    if saved.get("studio_warning"):
        raise HTTPException(422, "Không đọc được thiết kế Studio đã lưu; hãy mở và lưu lại thiết kế trước khi thử lại")
    path = Path(run["prepared_path"])
    prepared = json.loads(path.read_text(encoding="utf-8"))
    studio = saved["studio"]
    previous = run.get("render_design", run.get("applied_studio", run.get("settings", {}).get("studio", {})))
    changed = studio_design(previous) != studio_design(studio)
    prepared["project"] = flow.merge_auto_project(studio, prepared)
    prepared["has_saved_design"] = isinstance(studio.get("objects"), list)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    run.setdefault("settings", {})["studio"] = studio
    run["settings"]["studio_warning"] = None
    if changed:
        run.pop("render_candidate", None)
        run.pop("render_design", None)
        timeline = next(stage for stage in run["stages"] if stage["key"] == "timeline")
        timeline.update({"status": "running", "message": "Đang chờ Studio lắp lại thiết kế vừa lưu"})
        render = next(stage for stage in run["stages"] if stage["key"] == "render")
        render.update({"status": "pending", "outputs": {}})
        render.pop("message", None)
    return changed


def owned_run(run_id, user):
    try:
        return flow.RunStore().read(run_id, user.id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(404, "Không tìm thấy lượt chạy") from exc


@router.get("/preferences")
def get_preferences(user: User = Depends(require_editor), db: Session = Depends(get_db)):
    return {"success": True, "options": flow.preferences(db, user.id)}


@router.post("/preferences")
def save_preferences(options: dict, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    try:
        return {"success": True, "options": flow.preferences(db, user.id, options)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc


def _one_click_inputs(post_id, options, image_source, user, db):
    post = editable_run_post(db, {"post_id": post_id}, user)
    config = flow.normalize_preferences(options)
    saved = saved_run_settings(db, post_id)
    image_source = str(image_source or "saved").strip().lower()
    if image_source == "configured":
        image_source = "saved"
    return post, config, saved, image_source


@router.post("/preflight")
def preflight(req: PreflightRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    try:
        post, config, saved, image_source = _one_click_inputs(
            req.post_id, req.options, req.image_source, user, db)
        return validate_preparation_settings(saved, config, user, db=db, post=post,
                                             image_source=image_source)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/start")
async def start(req: StartRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    return await start_run(req, user, db)


async def start_run(req, user, db, *, automatic=False):
    try:
        post, config, saved, image_source = _one_click_inputs(
            req.post_id, req.options, req.image_source, user, db)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    if saved.get("studio_warning"):
        raise HTTPException(422, "Không đọc được thiết kế Studio đã lưu; hãy mở và lưu lại thiết kế trước khi tạo video")
    # Validate the exact request before either reusing or reserving a run.  An
    # old active manifest must not bypass a newly blocked local prerequisite.
    readiness = validate_preparation_settings(saved, config, user, db=db, post=post,
                                              image_source=image_source)
    # A double click or second tab must not start a second paid generation.
    store = flow.RunStore()
    run = store.find_active(req.post_id, user.id)
    if run and automatic:
        raise HTTPException(409, "Bài đã có lượt chạy")
    if run:
        if (run.get("config") != config or run.get("settings", {}).get("allow_fallbacks", True)
                or not same_run_settings(run, saved, image_source)):
            raise HTTPException(409, "Bài đang có một lượt chạy với cài đặt khác. Hãy hoàn tất lượt đó trong Studio trước khi tạo lượt mới")
        run_id = run["id"]
        return {"success": True, "run_id": run_id, "studio_url": f"/editor/video?post_id={req.post_id}&run={run_id}"}
    try:
        run = store.create(req.post_id, user.id, config)
    except job_registry.JobConflict as exc:
        if automatic:
            raise HTTPException(409, str(exc)) from exc
        # Another tab or process may reserve the post after the first lookup.
        # Re-read its manifest and open the existing run when its settings match.
        winner = store.find_active(req.post_id, user.id)
        if winner is None:
            raise HTTPException(409, str(exc)) from exc
        if (winner.get("config") != config or winner.get("settings", {}).get("allow_fallbacks", True)
                or not same_run_settings(winner, saved, image_source)):
            raise HTTPException(409, "Bài vừa được mở trong lượt chạy khác. Hãy mở lượt đó trong Studio để tiếp tục") from exc
        run_id = winner["id"]
        return {"success": True, "run_id": run_id,
                "studio_url": f"/editor/video?post_id={req.post_id}&run={run_id}"}
    run["settings"] = saved
    run["automatic"] = automatic
    if image_source == "source_photo":
        run["settings"]["image_override"] = {
            "engine": "source_photo", "model": None,
            "reason": "Người dùng chọn ảnh nguồn đã tải về cho lượt này",
        }
    from app.services.editorial_workflow import editorial_revision
    run["editorial_revision"] = editorial_revision(post)
    task = start_preparation(store, run)
    flow.TASKS[run["id"]] = (user.id, task)
    return {"success": True, "run_id": run["id"],
            "studio_url": f"/editor/video?post_id={req.post_id}&run={run['id']}"}


@router.get("/{run_id}")
def status(run_id: str, user: User = Depends(require_editor)):
    run = owned_run(run_id, user)
    run["capabilities"] = {"source_photo_retry": True}
    run["export_availability"] = flow.export_availability(run)
    run["capabilities"]["rerender_missing_export"] = run["export_availability"]["can_rerender"]
    store = flow.RunStore()
    state = job_registry.get(job_registry.job_key("one_click", run_id))
    if state and state["status"] in {"interrupted", "cancelled"} and run["status"] in {"running", "rendering"}:
        run["status"] = state["status"]
        run["error"] = state.get("error")
        # Reading status never rewrites another process's original manifest.
    for stage in run["stages"]:
        stage["links"] = {name: f"/api/one-click/{run_id}/outputs/{quote(Path(path).name)}" for name, path in stage["outputs"].items()}
    if run["status"] == "prepared":
        run["prepared"] = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
    return {"success": True, "run": run}


@router.get("/{run_id}/outputs/{filename}")
def output_file(run_id: str, filename: str, user: User = Depends(require_editor)):
    run = owned_run(run_id, user)
    paths = [Path(p) for stage in run["stages"] for p in stage["outputs"].values()]
    path = next((p for p in paths if p.name == filename and p.is_file()), None)
    if path is None:
        raise HTTPException(404, "Chưa có đầu ra này")
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@router.post("/{run_id}/retry")
async def retry(run_id: str, user: User = Depends(require_editor), db: Session = Depends(get_db),
                req: RetryRequest | None = None):
    run = owned_run(run_id, user)
    job_registry.register("one_click", run_id, run["user_id"], run["post_id"], "Tạo video từ bài viết", run["status"])
    state = job_registry.get(job_registry.job_key("one_click", run_id))
    if state and state["status"] in {"interrupted", "cancelled"}:
        run["status"] = state["status"]
    if run["status"] not in {"failed", "interrupted", "cancelled"} or run_id in flow.TASKS:
        raise HTTPException(409, "Lượt chạy chưa dừng do lỗi")
    failed_stage = next((s["key"] for s in run["stages"] if s["status"] == "failed"), None)
    source = req.image_source if req else None
    if source is not None and failed_stage != "images":
        raise HTTPException(409, "Chỉ đổi nguồn ảnh khi bước ảnh đang dừng do lỗi")
    if failed_stage in {"timeline", "render"} and Path(run.get("prepared_path") or "").is_file():
        # An export/library retry must not spend again on completed AI/TTS stages.
        refresh_export_design(run, saved_run_settings(db, run["post_id"]))
        if state and state["resume_count"] >= 3:
            raise HTTPException(409, "Đã tiếp tục ba lần; hãy kiểm tra nguyên nhân")
        try:
            job_registry.claim(job_registry.job_key("one_click", run_id), resume=True)
        except job_registry.JobConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        run.update({"status": "prepared", "error": None})
        flow.RunStore().save(run)
        return {"success": True}
    allow_fallbacks = run.get("settings", {}).get("allow_fallbacks", True)
    refreshed = saved_run_settings(db, run["post_id"])
    refreshed["allow_fallbacks"] = allow_fallbacks
    override = run.get("settings", {}).get("image_override")
    if source == "source_photo":
        from app.services.one_click_recovery import local_photos
        post = db.query(RawPost).filter_by(id=run["post_id"]).first()
        if not post or not local_photos(post, source_only=True):
            raise HTTPException(422, "Chưa có ảnh gốc của bài đã tải về để tiếp tục")
        override = {"engine": "source_photo", "model": None,
                    "reason": "Người dùng chọn bỏ qua Flow và dùng ảnh gốc của bài cho lượt chạy này"}
    elif source == "saved":
        override = None
    if override:
        refreshed["image_override"] = override
    if not allow_fallbacks and refreshed.get("studio_warning"):
        raise HTTPException(422, "Không đọc được thiết kế Studio đã lưu; hãy mở và lưu lại thiết kế trước khi thử lại")
    previous_run_status = run["status"]
    previous_run_error = run.get("error")
    previous_run_settings = run.get("settings")
    try:
        job_registry.claim(job_registry.job_key("one_click", run_id), resume=True)
    except job_registry.JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    run.update({"status": "running", "error": None})
    run["settings"] = refreshed
    flow.RunStore().save(run)
    try:
        task = spawn(flow.prepare(run), job_key=job_registry.job_key("one_click", run_id), claimed=True)
    except RuntimeError as exc:
        # The run was pre-claimed above to keep retry ownership atomic. If it
        # never entered the shared queue, restore both the prior retry status
        # and the retry budget captured before that claim.
        job_registry.rollback_claim(job_registry.job_key("one_click", run_id), state)
        run.update({"status": previous_run_status, "error": previous_run_error})
        if previous_run_settings is not None:
            run["settings"] = previous_run_settings
        flow.RunStore().save(run)
        raise HTTPException(503, "Hàng đợi tác vụ nền đang đầy; lượt chạy vẫn có thể tiếp tục sau đó") from exc
    flow.TASKS[run_id] = (user.id, task)
    return {"success": True}


from app.web.routes.api_routes import CustomVideoRenderRequest, custom_video_render_endpoint


@router.post("/{run_id}/rerender")
def rerender(run_id: str, user: User = Depends(require_editor)):
    run = owned_run(run_id, user)
    if run_id in flow.RENDERS:
        raise HTTPException(409, "Video đang xuất")
    try:
        flow.RunStore().reopen_studio_export(run)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"success": True, "studio_url": f"/editor/video?post_id={run['post_id']}&run={run_id}"}


async def execute_render(run, user, db, req=None):
    """Finish from saved assets. A valid export is journaled before library persistence."""
    import asyncio
    import uuid
    from app.config import settings
    from app.models import GeneratedVideo
    from app.services.one_click_recovery import attempt, render_simple_video, safe_error, verify_video
    store, run_id = flow.RunStore(), run["id"]
    prepared = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
    allow_fallbacks = run.get("settings", {}).get("allow_fallbacks", True)
    run.update({"status": "rendering", "error": None})
    flow.RENDERS.add(run_id)
    store.stage(run, "render", "running")
    try:
        result = run.get("render_candidate")
        if result and not allow_fallbacks and result.get("render_mode") != "studio":
            result = None
        if result:
            try:
                await run_blocking(verify_video, result["file_path"], prepared["voice_duration"])
                store.notice(run, "render", "Dùng lại video đã xuất; chỉ hoàn tất lưu Kho video")
            except (OSError, ValueError, KeyError):
                result = None
        if not result and req is not None:
            async def studio_export():
                # Persistence is retried below without repeating a costly video render.
                req.require_library_save = True
                req.defer_library_save = True
                exported = await custom_video_render_endpoint(req, user, db)
                if not exported.get("success"):
                    raise ValueError(exported.get("error") or "Studio không xuất được video")
                await run_blocking(verify_video, exported["file_path"], prepared["voice_duration"])
                run["render_design"] = req.project
                return {**exported, "render_mode": "studio"}
            try:
                result = await attempt(store, run, "render", "Xuất đầy đủ thiết kế Studio", studio_export)
            except Exception as exc:
                db.rollback()
                if not allow_fallbacks:
                    raise
                store.notice(run, "render", f"Studio xuất lỗi; chuyển bản dựng nhẹ có đủ ảnh, TTS và phụ đề: {safe_error(exc)}")
        if not result:
            if not allow_fallbacks:
                raise ValueError("Cần xuất video trong Studio để giữ thiết kế đã lưu; hãy mở lại Studio và Thử lại")
            store.notice(run, "timeline", "Dùng timeline đã căn SRT trên máy chủ; bản dựng nhẹ không giữ lớp trang trí của Studio")
            store.stage(run, "timeline", "done", message="Đã lắp timeline dự phòng theo SRT và âm thanh thật")
            store.notice(run, "render", "Xuất từng cảnh rồi ghép; giữ lời đọc và phụ đề, cần duyệt lại bố cục")
            target = settings.outputs_dir / f"one_click_recovery_{uuid.uuid4().hex}.mp4"
            async def simple_export():
                return await run_blocking(render_simple_video, prepared, target)
            path = await attempt(store, run, "render", "Xuất video nhẹ trên máy chủ", simple_export, attempts=1)
            duration = await run_blocking(verify_video, path, prepared["voice_duration"])
            url = "/media/download?path=" + quote(str(path))
            result = {"success": True, "ok": True, "file_path": str(path), "video_url": url,
                      "download_url": url, "duration": duration, "render_mode": "simple", "video_id": None}
        from app.services.video_editor_service import FRAME_SIZES
        from app.services.video_quality import inspect_video
        design = (run.get("render_design") or {}) if result.get("render_mode") == "studio" else {}
        store.stage(run, "render", "running", message="Đang kiểm tra hình, âm thanh và mốc phụ đề")
        try:
            result["quality"] = await run_blocking(
                inspect_video, result["file_path"],
                FRAME_SIZES.get(design.get("aspect") or prepared.get("aspect_ratio")),
                design.get("subtitle_cues", prepared.get("subtitle_cues")),
            )
        except ValueError:
            # A damaged export must not be selected again on retry.
            run.pop("render_candidate", None)
            raise
        for warning in result["quality"]["warnings"]:
            store.notice(run, "render", warning)
        run["render_candidate"] = result
        store.stage(run, "render", "running", {"video": result["file_path"]}, "Video đã xuất; đang xác nhận lưu Kho video")
        async def save_library():
            try:
                record = db.query(GeneratedVideo).filter(GeneratedVideo.file_path == result["file_path"]).first()
                if record is None:
                    record = GeneratedVideo(raw_post_id=run["post_id"], status="ready", video_type="custom_editor",
                                            file_path=result["file_path"], hook_title=prepared["headline"])
                    db.add(record)
                record.mode = "one_click_auto" if run.get("automatic") else "one_click"
                record.script_json = json.dumps({"hook_title": prepared["headline"],
                                                 "voiceover": prepared.get("voiceover", ""),
                                                 "quality_warnings": result["quality"]["warnings"]}, ensure_ascii=False)
                record.duration_seconds = float(result["duration"])
                record.voice_used = prepared.get("voice_key")
                db.commit()
                db.refresh(record)
                return record.id
            except Exception:
                db.rollback()
                raise
        result["video_id"] = await attempt(store, run, "render", "Lưu và xác nhận Kho video", save_library)
        result["needs_review"] = any(s.get("recoveries") for s in run["stages"])
        run.update({"result": result, "status": "done", "error": None})
        store.stage(run, "render", "done", {"video": result["file_path"]}, f"{result['duration']:.2f} giây · đã lưu Kho video")
        return result
    except asyncio.CancelledError:
        store.fail(run, "Xuất video bị gián đoạn; giữ các đầu ra để Thử lại")
        raise
    except Exception as exc:
        db.rollback()
        store.fail(run, safe_error(exc))
        raise
    finally:
        flow.RENDERS.discard(run_id)
        flow.RENDER_TASKS.pop(run_id, None)


async def background_recovery(run):
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(id=run["user_id"]).first()
        if not user:
            raise ValueError("Không tìm thấy tài khoản của lượt chạy")
        await execute_render(run, user, db)
    except Exception as exc:
        from app.services.one_click_recovery import safe_error
        flow.RunStore().fail(run, safe_error(exc))
    finally:
        flow.RENDERS.discard(run["id"])
        flow.RENDER_TASKS.pop(run["id"], None)
        db.close()


@router.post("/{run_id}/recover-render")
async def recover_render(run_id: str, user: User = Depends(require_editor)):
    run = owned_run(run_id, user)
    if run["status"] == "done":
        return run["result"]
    if run.get("settings", {}).get("allow_fallbacks", True) is False:
        raise HTTPException(409, "Lượt chạy giữ nguyên thiết kế đã lưu; hãy mở Studio để tiếp tục xuất video")
    if run_id in flow.RENDERS:
        return {"success": True, "queued": True}
    if run["status"] != "prepared":
        raise HTTPException(409, "Chưa có đủ đầu ra để xuất dự phòng; hãy Thử lại bước bị lỗi")
    # Reserve before yielding so another tab cannot start a second export.
    flow.RENDERS.add(run_id)
    run["status"] = "rendering"
    flow.RunStore().stage(run, "render", "running", message="Đang xuất bản dựng nhẹ từ các đầu ra đã lưu")
    try:
        task = spawn(background_recovery(run), job_key=job_registry.job_key("one_click", run_id))
    except RuntimeError as exc:
        flow.RENDERS.discard(run_id)
        run["status"] = "prepared"
        render_stage = next(stage for stage in run["stages"] if stage["key"] == "render")
        render_stage["status"] = "pending"
        render_stage.pop("message", None)
        flow.RunStore().save(run)
        raise HTTPException(503, "Hàng đợi tác vụ nền đang đầy; bản dựng vẫn sẵn sàng để xuất lại") from exc
    flow.RENDER_TASKS[run_id] = task
    return {"success": True, "queued": True}


@router.post("/{run_id}/applied")
def applied(run_id: str, user: User = Depends(require_editor)):
    run = owned_run(run_id, user)
    if run["status"] != "prepared":
        raise HTTPException(409, "Chưa sẵn sàng lắp timeline")
    from app.services.studio_store import load_project
    run["applied_studio"] = load_project(run["post_id"])
    flow.RunStore().stage(run, "timeline", "done", message="Studio đã lắp ảnh, TTS và phụ đề vào thiết kế đã lưu")
    return {"success": True}


@router.post("/{run_id}/render")
async def render(run_id: str, req: CustomVideoRenderRequest, user: User = Depends(require_editor), db: Session = Depends(get_db)):
    run = owned_run(run_id, user)
    if req.post_id != run["post_id"]:
        raise HTTPException(422, "Bài viết không khớp lượt chạy")
    if run["status"] == "done":
        return run["result"]
    if run["status"] != "prepared":
        raise HTTPException(409, "Chưa hoàn thành các bước chuẩn bị hoặc video đang xuất")
    prepared = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
    if (req.layers is None or not req.project or not req.voiceover_audio
            or Path(req.voiceover_audio).resolve() != Path(prepared["voice_audio_path"]).resolve()
            or req.timeline_images != prepared["timeline_images"] or req.subtitles_srt != prepared["subtitles_srt"]):
        raise HTTPException(422, "Studio chưa gửi đủ timeline, phụ đề và TTS của lượt chạy này")
    if run.get("settings", {}).get("allow_fallbacks", True) is False:
        timeline_stage = next(s for s in run["stages"] if s["key"] == "timeline")
        if timeline_stage["status"] != "done":
            raise HTTPException(409, "Studio chưa xác nhận lắp timeline theo thiết kế đã lưu")
        if req.aspect_ratio != run["config"]["aspect_ratio"] or req.project.get("aspect") != req.aspect_ratio:
            raise HTTPException(422, "Tỷ lệ Studio không khớp cài đặt AI Copilot của lượt chạy")
    try:
        task = spawn(execute_render(run, user, db, req), job_key=job_registry.job_key("one_click", run_id))
    except job_registry.JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, "Hàng đợi tác vụ nền đang đầy; video vẫn sẵn sàng để xuất lại") from exc
    flow.RENDER_TASKS[run_id] = task
    # A closed browser must not cancel the durable export or release its DB
    # session while FFmpeg still needs it. User cancellation is a separate action.
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        raise
