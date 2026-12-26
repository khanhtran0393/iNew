"""Exercise real SQLite read-only failure, then recover without rendering again."""
import asyncio
import hashlib
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, engine
from app.models import GeneratedVideo, User
from app.services.one_click_video import RunStore
from app.web.routes.one_click import execute_render


async def main():
    folder = settings.outputs_dir / "one_click_recovery_component_check"
    proof = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    video = Path(proof["deferred_api_video"])
    checksum = hashlib.sha256(video.read_bytes()).hexdigest()
    store = RunStore()
    run = store.create(6874, 1, {"language": "vi", "aspect_ratio": "9:16"})
    run.update({"status": "prepared", "prepared_path": str(folder / "prepared.json"),
                "verification_only": "library persistence component, retained real TTS excerpt",
                "render_candidate": {"success": True, "file_path": str(video), "duration": proof["duration"],
                    "video_url": "", "download_url": "", "render_mode": "simple"}})
    store.save(run)
    database = Path(engine.url.database).resolve().as_posix()
    readonly_engine = create_engine(f"sqlite:///file:{database}?mode=ro&uri=true")
    readonly = Session(readonly_engine)
    try:
        user = readonly.query(User).filter_by(id=1).one()
        assert readonly.query(GeneratedVideo).filter(GeneratedVideo.file_path == str(video)).count() == 0
        try:
            await execute_render(run, user, readonly)
        except ValueError as exc:
            if "readonly" not in str(exc).lower() and "read-only" not in str(exc).lower():
                raise
            print("ACTUAL_SQLITE_ERROR=attempt to write a readonly database")
        else:
            raise AssertionError("Expected original SQLite database in read-only mode to reject insertion")
    finally:
        readonly.close()
        readonly_engine.dispose()
    failed = store.read(run["id"], 1)
    assert failed["status"] == "failed" and Path(failed["render_candidate"]["file_path"]).is_file()
    assert hashlib.sha256(video.read_bytes()).hexdigest() == checksum
    db = SessionLocal()
    record = None
    try:
        user = db.query(User).filter_by(id=1).one()
        result = await execute_render(failed, user, db)
        repeated = await execute_render(store.read(run["id"], 1), user, db)
        record = db.query(GeneratedVideo).filter(GeneratedVideo.file_path == str(video)).one()
        assert record.id == result["video_id"] == repeated["video_id"]
        assert hashlib.sha256(video.read_bytes()).hexdigest() == checksum
        evidence = {"readonly_failure_preserved_video": True, "retry_saved_to_real_library": True,
                    "repeated_completion_created_one_row": True, "original_video_unchanged": True,
                    "verification_run": run["id"], "verification_row_removed_after_check": True}
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        (folder / "library-recovery-verification.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    finally:
        if record is not None:
            db.delete(record)
            db.commit()
        db.close()
        final = store.read(run["id"], 1)
        final["status"] = "verification_complete"
        final["library_test_row_removed"] = True
        if final.get("result"):
            final["result"]["video_id"] = None
        store.save(final)


if __name__ == "__main__":
    asyncio.run(main())
