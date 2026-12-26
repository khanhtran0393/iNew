"""Exercise the actual voice job against two real FFmpeg render-slot holders.

The SQLite backup, new voice job, generated speech and jobs registry live only in
a new output directory. The selected saved voice and original narration are real;
no provider, synthesis, validation or subprocess implementation is substituted.
A line trace schedules contention at the post-synthesis boundary so both the
broken and repaired code encounter exactly the same semaphore state.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
CONTENTION_MARKER = "ACTUAL_POST_SYNTHESIS_CONTENTION="


def emit(name, value):
    print(name + "=" + json.dumps(value, ensure_ascii=True), flush=True)


def reject_external_network(event, args):
    if event == "socket.connect":
        address = args[1]
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return  # Windows asyncio uses real loopback IPC.
        raise RuntimeError("Offline voice regression blocked external network access")
    if event == "socket.getaddrinfo" and args[0] not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError("Offline voice regression blocked external DNS")


async def exercise_job(args):
    import psutil
    from app.config import settings
    from app.database import SessionLocal
    from app.models import User, VoiceJob
    from app.services import proc, voice_studio

    assert settings.data_dir.resolve() == (args.work / "data").resolve()
    text = " ".join(args.text_file.read_text(encoding="utf-8").split()[:18])
    assert len(text) > 35, "Need an original narration excerpt"
    db = SessionLocal()
    voice_key = voice_studio.get_default_video_voice(db)
    resolved = voice_studio.resolve_voice(voice_key, db)
    assert resolved["type"] in ("profile", "vieneu"), "Saved voice must work offline without fallback"
    user = db.query(User).order_by(User.id).first()
    assert user is not None, "Need a real user from the SQLite snapshot"
    render_input = args.work / "render-input.mp3"
    render_input.write_bytes(args.render_input.read_bytes())
    baseline = await asyncio.to_thread(voice_studio._verify_audio_file, render_input)
    assert baseline[0], baseline
    emit("REAL_RENDER_INPUT", {"source": str(args.render_input), "sha256": hashlib.sha256(render_input.read_bytes()).hexdigest(),
                               "duration": baseline[1], "ffmpeg": proc.FFMPEG_BIN})
    emit("REAL_JOB_INPUT", {"voice_key": voice_key, "text_source": str(args.text_file),
                            "text_excerpt_sha256": hashlib.sha256(text.encode()).hexdigest(),
                            "isolated_database": settings.DATABASE_URL})

    loop = asyncio.get_running_loop()
    renders = []
    timer_fired = asyncio.Event()
    contention_started = None
    render_pids = []
    cancellation_probe = None
    cancellation_state = {}

    async def inspect_cancellation():
        from app.services import job_registry
        await asyncio.sleep(.3)
        assert voice_studio.cancel_job(db, job.id)
        cancellation_state["requested"] = True
        await asyncio.sleep(.3)
        with SessionLocal() as inspection:
            active = inspection.query(VoiceJob).filter_by(id=job.id).one()
            state = job_registry.get(job_registry.job_key("voice", job.id))
            assert not task.done(), "Cancelled managed task released ownership while validation was still blocked"
            assert active.status == "running", active.status
            assert state["status"] == "cancel_requested" and state["owner_pid"] == os.getpid(), state
            cancellation_state["ownership_held_while_validation_waited"] = True
            emit("CANCELLATION_OWNERSHIP_HELD", {"voice_status": active.status, "registry_status": state["status"],
                                               "owner_pid": state["owner_pid"], "task_done": task.done()})

    def heartbeat():
        timer_fired.set()
        emit("EVENT_LOOP_TIMER_FIRED", {"seconds_after_contention": round(time.monotonic() - contention_started, 3)})

    def trace(frame, event, arg):
        nonlocal contention_started, cancellation_probe
        if (frame.f_code is voice_studio._run_job.__code__ and event == "line"
                and frame.f_locals.get("success") is True and contention_started is None):
            contention_started = time.monotonic()
            command = [proc.FFMPEG_BIN, "-v", "error", "-nostdin", "-re", "-i", str(render_input),
                       "-t", "3", "-f", "null", "-"]
            for index in range(2):
                # Eager start acquires the real gate before this frame continues;
                # process creation and completion still run on the actual loop.
                renders.append(asyncio.Task(proc.run_process_async(command, timeout=15),
                                            loop=loop, name=f"actual-contention-{index}", eager_start=True))
            assert proc._FFMPEG_SLOTS._value == 0, "Both actual render slots must be occupied"
            render_pids.extend(p.pid for p in psutil.Process().children()
                               if Path(p.exe()).resolve() == Path(proc.FFMPEG_BIN).resolve())
            assert len(render_pids) == 2, "Need two actual FFmpeg processes, not just reserved slots"
            loop.call_later(.15, heartbeat)
            if args.cancel_during_validation:
                cancellation_probe = loop.create_task(inspect_cancellation())
            emit("ACTUAL_POST_SYNTHESIS_CONTENTION", {"render_tasks": len(renders),
                 "available_slots": proc._FFMPEG_SLOTS._value, "actual_ffmpeg_pids": render_pids,
                 "source_line": frame.f_lineno})
        return trace

    sys.settrace(trace)
    try:
        # Use the original job-creation and managed-worker path on the snapshot.
        job = voice_studio.start_job(db, user.id, text, voice_key)
        task = voice_studio._job_tasks[job.id]
        try:
            await task
        except asyncio.CancelledError:
            if not args.cancel_during_validation:
                raise
        if cancellation_probe is not None:
            await cancellation_probe
        assert contention_started is not None, "Actual synthesis did not reach final validation"
        results = await asyncio.gather(*renders)
        assert all(item[0] == 0 for item in results), results
        assert timer_fired.is_set(), "Event-loop timer starved during real voice validation"
        db.expire_all()
        saved = db.query(VoiceJob).filter_by(id=job.id).one()
        expected_status = "cancelled" if args.cancel_during_validation else "done"
        assert saved.status == expected_status, {"status": saved.status, "error": saved.error_message}
        assert saved.finished_at
        if not args.cancel_during_validation:
            assert saved.progress == 100 and saved.duration_seconds > .05
        output = settings.voices_dir / f"voice_job_{job.id}.mp3"
        assert output.resolve().is_relative_to(args.work.resolve())
        validated = await asyncio.to_thread(voice_studio._verify_audio_file, output)
        assert validated[0], validated
        assert proc._FFMPEG_SLOTS._value == 2, "Render slots leaked"
        assert "edge_tts" not in sys.modules, "Explicit saved offline voice used Edge"
        result = {"status": saved.status, "progress": saved.progress, "job_id": job.id,
                  "output": str(output), "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                  "verified_audio_seconds": validated[1], "real_render_returncodes": [item[0] for item in results],
                  "actual_ffmpeg_pids": render_pids,
                  "cancellation": cancellation_state,
                  "timer_fired": timer_fired.is_set(), "render_slots_released": proc._FFMPEG_SLOTS._value,
                  "contention_elapsed_seconds": round(time.monotonic() - contention_started, 3)}
        (args.work / "verification.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        emit("ACTUAL_VOICE_JOB_RENDER_CONTENTION_PASSED", result)
    finally:
        sys.settrace(None)
        db.close()
        if voice_studio._engine_instance is not None:
            voice_studio._engine_instance.close()
            voice_studio._engine_instance = None


def run_worker(args):
    sys.addaudithook(reject_external_network)
    asyncio.run(exercise_job(args))


def run_watchdog(args):
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="actual-voice-contention-", dir=args.output.resolve()))
    data = work / "data"
    data.mkdir()
    snapshot = data / "ak_news.db"
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(snapshot) as copied:
            original.backup(copied)
    env = dict(os.environ)
    env.update({"DATA_ROOT_PATH": str(data), "DATABASE_URL": "sqlite:///" + snapshot.as_posix(),
                "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", "--work", str(work),
               "--text-file", str(args.text_file.resolve()), "--render-input", str(args.render_input.resolve())]
    if args.cancel_during_validation:
        command.append("--cancel-during-validation")
    child = subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = queue.Queue()

    def read_output():
        for line in child.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    started = time.monotonic()
    contention_started = None
    log_path = work / "execution.log"
    output_closed = False
    with log_path.open("w", encoding="utf-8") as log:
        while child.poll() is None or not output_closed:
            try:
                line = lines.get(timeout=.1)
            except queue.Empty:
                line = ""
            if line is None:
                output_closed = True
            if line:
                print(line, end="", flush=True)
                log.write(line)
                log.flush()
                if CONTENTION_MARKER in line:
                    contention_started = time.monotonic()
            now = time.monotonic()
            timed_out = ((contention_started is not None and now - contention_started > 10)
                         or now - started > 120)
            if timed_out:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(child.pid)],
                                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                else:
                    import psutil
                    for descendant in psutil.Process(child.pid).children(recursive=True):
                        descendant.kill()
                    child.kill()
                child.wait(timeout=15)
                evidence = {"watchdog_timeout": True, "killed_only_audit_process": child.pid,
                            "after_actual_synthesis": contention_started is not None,
                            "elapsed_seconds": round(now - started, 2)}
                emit("REGRESSION_FAILURE", evidence)
                log.write("REGRESSION_FAILURE=" + json.dumps(evidence) + "\n")
                return 124
    result = child.wait(timeout=15)
    emit("AUDIT_PROCESS_EXIT", {"returncode": result, "log": str(log_path), "work": str(work)})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=ROOT / "data/ak_news.db")
    parser.add_argument("--text-file", type=Path,
                        default=ROOT / "data/outputs/one_click/79b37bab1db641adb3e20cbc69528122/02-narration.txt")
    parser.add_argument("--render-input", type=Path, default=ROOT / "output/productivity-repair/voice/saved-voice.mp3")
    parser.add_argument("--output", type=Path, default=ROOT / "output/bottleneck-audit-20261208/voice-loop-deadlock")
    parser.add_argument("--cancel-during-validation", action="store_true",
                        help="Cancel the real managed voice job while both FFmpeg slots are occupied")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--work", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    return run_worker(args) if args.worker else run_watchdog(args)


if __name__ == "__main__":
    raise SystemExit(main())
