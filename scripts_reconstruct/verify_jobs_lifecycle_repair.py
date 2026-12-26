"""Real snapshot jobs/history/routes/cancellation/restart checks; no provider mocks."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "output/productivity-repair/jobs"
OUT.mkdir(parents=True, exist_ok=True)
DATA = OUT / "data"
AUDIT = Path.home() / "AppData/Local/Temp/inew-audit-20261207/workflow-qa"
DATA.mkdir(parents=True, exist_ok=True)
os.environ["DATA_ROOT_PATH"] = str(DATA)
os.environ["DATABASE_URL"] = "sqlite:///"+(DATA / "ak_news.db").as_posix()
os.environ["SECRET_KEY"] = "isolated-jobs-regression-no-production-session"
ROWS = []


def emit(check, **values):
    row = {"check": check, **values}
    ROWS.append(row)
    print(json.dumps(row, ensure_ascii=False), flush=True)
    (OUT / "results.json").write_text(json.dumps(ROWS, ensure_ascii=False, indent=2), encoding="utf-8")


def bootstrap():
    with sqlite3.connect(f"file:{(AUDIT/'data/ak_news.db').as_posix()}?mode=ro", uri=True) as original:
        with sqlite3.connect(DATA / "ak_news.db") as copy:
            original.backup(copy)
    shutil.copytree(AUDIT / "data/outputs/one_click", DATA / "outputs/one_click", dirs_exist_ok=True)


async def real_worker(marker):
    """Run the original Lipsync service on real photograph and original saved narration."""
    from app.services.lipsync_service import dispatch_lipsync_job, MODE_TALKING_PHOTO
    from app.services import job_registry as registry
    job = dispatch_lipsync_job(MODE_TALKING_PHOTO,
        str(AUDIT / "data/raw_media/6874/media_688.jpg"), "", post_id=6874,
        audio_path=str(AUDIT / "data/outputs/one_click/79b37bab1db641adb3e20cbc69528122/02-voice.mp3"), user_id=1)
    (OUT / marker).write_text(json.dumps({"key": registry.job_key("lipsync", job.id), "pid": os.getpid()}), encoding="utf-8")
    while registry.get(registry.job_key("lipsync", job.id))["status"] in registry.ACTIVE:
        await asyncio.sleep(.2)


def main():
    from app.database import SessionLocal
    from app.services import job_registry as registry
    from app.services import voice_studio
    from app.models import VoiceJob, User
    from fastapi.testclient import TestClient
    from app.main import app
    from app.web.auth import create_session_token
    from app.services.tasks import shutdown_tasks

    with SessionLocal() as db:
        registry.sync_history(db)
    with SessionLocal() as db:
        original_voice = db.query(VoiceJob).filter(VoiceJob.user_id == 1).first()
        history_before = db.query(VoiceJob).count()
        original_user = db.query(User).filter_by(id=1).first()
        password_hash = original_user.password_hash
    token = create_session_token(1, password_hash=password_hash)

    def client():
        instance = TestClient(app)
        instance.cookies.set("inew_session", token)
        return instance

    c = client()
    response = c.get("/api/jobs")
    assert response.status_code == 200, response.text
    history = response.json()
    assert history["total"] > 0
    assert any(job["kind"] == "one_click" for job in history["jobs"])
    emit("original_snapshot_history_discovered", passed=True, total=history["total"],
         kinds=sorted({job["kind"] for job in history["jobs"]}), original_voice_rows=history_before)
    response = c.get("/jobs")
    assert response.status_code == 200 and 'jobs.js' in response.text
    emit("jobs_original_page_route", passed=True, status=response.status_code, navigation_present='href="/jobs"' in response.text)
    original_inputs = json.loads((AUDIT / "render-input.json").read_text(encoding="utf-8"))
    # Copy actual inputs into this authorized QA data root for original HTTP
    # validation. Source bytes remain unchanged; rendered output goes here only.
    inputs = DATA / "raw_media/jobs-qa"
    inputs.mkdir(parents=True, exist_ok=True)
    photo = inputs / "original.jpg"
    audio = DATA / "voices/original.mp3"
    audio.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original_inputs["image_paths"][0], photo)
    shutil.copy2(original_inputs["voiceover_path"], audio)
    render = c.post("/api/video-editor/render", json={"image_paths":[str(photo)], "voiceover_path":str(audio),
        "headline_text": original_inputs["headline_text"], "start_time":0, "end_time":1.25})
    assert render.status_code == 200, render.text
    rendered = render.json()
    assert rendered["success"] and Path(rendered["file_path"]).is_file()
    render_jobs = c.get("/api/jobs").json()["jobs"]
    manual = next(job for job in render_jobs if job["kind"]=="render" and job["output_path"]==rendered["file_path"])
    assert manual["status"] == "done"
    emit("manual_original_http_render_durable_truthful_completion", passed=True, key=manual["key"],
         file_path=rendered["file_path"], duration=rendered["duration"])
    failed = c.post("/api/video-editor/render", json={"image_paths":[str(photo)], "voiceover_path":str(audio),
                                                     "start_time":0, "end_time":999})
    assert failed.status_code == 422, failed.text
    emit("manual_invalid_original_render_durable_failure", passed=True, status=failed.status_code)

    # Actual TTS using the original snapshot's saved voice and original text.
    assert original_voice is not None
    # Start from a sync service context so the actual worker owns a persistent
    # event loop independent of TestClient's per-request async portal.
    with SessionLocal() as db:
        voice_job = voice_studio.start_job(db, 1, original_voice.text[:350], original_voice.voice_key,
                                          original_voice.raw_post_id, original_voice.speed or 1,
                                          original_voice.expressiveness or .8)
        voice_id = voice_job.id
    c.close()  # New browser session must discover and control that same task.
    c = client()
    for _ in range(100):
        jobs = c.get("/api/jobs").json()["jobs"]
        if any(job["key"] == f"voice:{voice_id}" for job in jobs):
            break
        time.sleep(.05)
    assert any(job["key"] == f"voice:{voice_id}" for job in jobs)
    emit("closed_page_real_voice_job_discoverable", passed=True, job_id=voice_id)
    # A completed fast provider is valid; only cancel an actually active worker.
    if registry.get(f"voice:{voice_id}")["status"] in registry.ACTIVE:
        result = c.post(f"/api/jobs/voice:{voice_id}/cancel")
        assert result.status_code == 200, result.text
        for _ in range(120):
            state = registry.get(f"voice:{voice_id}")
            if state["status"] not in registry.ACTIVE:
                break
            time.sleep(.1)
        assert state["status"] == "cancelled", state
        emit("cancel_real_voice_through_unified_route", passed=True, job_id=voice_id, status=state["status"])
    else:
        state = registry.get(f"voice:{voice_id}")
        emit("voice_finished_before_cancel", passed=state["status"] == "done", job_id=voice_id, status=state["status"])
        assert state["status"] == "done", state

    # Run a genuine long FFmpeg worker in another OS process, not a sleeping
    # synthetic task. Verify recovery cannot reset its live PID even with an old lease.
    log = (OUT / "real-worker.log").open("w", encoding="utf-8")
    worker = subprocess.Popen([sys.executable, __file__, "--worker", "worker.json"], stdout=log, stderr=log,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    marker = OUT / "worker.json"
    deadline = time.monotonic()+25
    while not marker.is_file() and worker.poll() is None and time.monotonic()<deadline:
        time.sleep(.1)
    assert marker.is_file(), (OUT / "real-worker.log").read_text(encoding="utf-8")
    work = json.loads(marker.read_text(encoding="utf-8"))
    key = work["key"]
    with registry.connection(True) as db:
        db.execute("UPDATE jobs SET lease_until=? WHERE key=?", (time.time()-60,key))
    registry.recover_dead_owners()
    assert registry.get(key)["status"] in registry.ACTIVE and registry.process_alive(registry.get(key)) is True
    emit("live_other_process_not_interrupted_even_expired_lease", passed=True, key=key)
    if os.environ.get("JOBS_BACKUP_ACTIVE_HOLD"):
        print("Actual active registry available for backup verification", flush=True)
        time.sleep(20)
    # Terminate real worker+FFmpeg exactly as an application crash and recover
    # only after its PID is dead and its lease elapsed.
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(worker.pid)], check=True, capture_output=True)
    worker.wait(timeout=10); log.close()
    with registry.connection(True) as db:
        db.execute("UPDATE jobs SET lease_until=? WHERE key=?", (time.time()-1,key))
    recovered = registry.recover_dead_owners()
    registry.recover_source_states()
    assert registry.get(key)["status"] == "interrupted"
    emit("real_worker_crash_recovered_without_restart_duplicate", passed=True, key=key, recovered=recovered)
    # Restart: new interpreter reads the exact same real histories without
    # automatically restarting paid providers.
    check = subprocess.run([sys.executable, __file__, "--inspect"], check=True, capture_output=True, text=True)
    persisted = json.loads(check.stdout.strip().splitlines()[-1])
    assert persisted["total"] >= history["total"] and persisted["interrupted"] >= 1
    emit("new_process_history_and_interrupted_status_persist", passed=True, **persisted)
    # Original failed oneclick checkpoint remains visible and is the only kind
    # with safe bounded checkpoint resume. Other kinds require explicit new work.
    unsafe = c.post(f"/api/jobs/{key}/resume")
    assert unsafe.status_code == 409
    emit("unsafe_noncheckpoint_resume_rejected", passed=True, status=unsafe.status_code)
    # Resume the actual original failed oneclick run. Stop after its real cached
    # script is reused, before spending on subsequent provider stages.
    from app.services.one_click_video import RunStore, prepare
    from app.services.tasks import spawn
    run_path = next((DATA / "outputs/one_click").glob("*/manifest.json"))
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run_key = registry.job_key("one_click", run["id"])
    script_path = Path(run["stages"][0]["outputs"]["script"])
    script_hash = hashlib.sha256(script_path.read_bytes()).hexdigest()
    async def resume_original():
        with SessionLocal() as db:
            user = db.query(User).filter_by(id=1).first()
            from app.web.routes.jobs import resume
            response = await resume(run_key, user, db)
            assert response["ok"]
            await asyncio.sleep(.05)
            return response
    # TestClient uses a temporary async portal; a real standalone running loop
    # gives the checkpoint worker the same lifetime as the application server.
    async def resume_cancel_and_check():
        response = await resume_original()
        state = registry.get(run_key)
        assert state["resume_count"] >= 1
        if state["status"] in registry.ACTIVE:
            registry.request_cancel(run_key)
            from app.services.tasks import cancel_local
            cancel_local(run_key)
        await shutdown_tasks()
        assert hashlib.sha256(script_path.read_bytes()).hexdigest() == script_hash
        return response
    resumed = asyncio.run(resume_cancel_and_check())
    emit("real_failed_oneclick_checkpoint_resume_and_cancel", passed=True, key=run_key,
         resume_count=registry.get(run_key)["resume_count"], original_cached_script_unchanged=script_hash)
    c.close()
    asyncio.run(shutdown_tasks())
    emit("complete", passed=True, registry=str(DATA/"jobs.sqlite3"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker")
    parser.add_argument("--inspect", action="store_true")
    args = parser.parse_args()
    if args.worker:
        asyncio.run(real_worker(args.worker))
    elif args.inspect:
        from app.services import job_registry as registry
        rows = registry.list_jobs(1, True, 1000)
        print(json.dumps({"total":rows["total"], "interrupted":sum(j["status"]=="interrupted" for j in rows["jobs"])}))
    else:
        bootstrap()
        main()
