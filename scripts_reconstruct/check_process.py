"""Run selected original iNew checks sequentially and retain reviewable evidence."""
import argparse
import ast
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import unquote
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
EXTERNAL = {
    "collection": "No live collection or live RSS request is selected.",
    "script_generation": "No paid AI script request is selected.",
    "scene_generation": "No AI scene request is selected.",
    "saved_voice_tts": "The local profile does not synthesize; media reports its separate offline TTS checks.",
    "image_generation": "No image-provider request is selected.",
    "render_video": "The media profile checks real local audio/render contention, not an end-to-end video export.",
    "backup_restore": "A full backup/restore check is not selected.",
    "publication": "No post, upload or message is sent.",
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint():
    files = [ROOT / "run_verification.py"]
    for folder in ("app", "source/app", "tests", "scripts_reconstruct"):
        files.extend(path for path in (ROOT / folder).rglob("*")
                     if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")
    result = {}
    for path in sorted(files):
        try:
            result[path.relative_to(ROOT).as_posix()] = sha256(path)
        except OSError as exc:
            result[path.relative_to(ROOT).as_posix()] = f"UNREADABLE:{type(exc).__name__}:{exc}"
    return result


def configured_locations():
    """Instantiate the original Settings without its module-level secret write.

    Compile the original module prefix before ``settings = Settings()``. This
    retains its actual Pydantic env-file precedence, defaults and path functions;
    it neither imports app.config nor calls the secret-initialization function.
    """
    path = ROOT / "app/config.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    body = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "settings" for target in node.targets):
            break
        body.append(node)
    else:
        raise ValueError("Cannot locate original Settings initialization; preflight must be updated explicitly")
    namespace = {"__file__": str(path), "__name__": "__main__"}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    settings = namespace["Settings"]()
    data = Path(settings.DATA_ROOT_PATH or namespace["get_default_data_root"]())
    if not data.is_absolute():
        data = ROOT / data
    match = re.fullmatch(r"sqlite(?:\+\w+)?:///(.+)", settings.DATABASE_URL)
    if not match or match[1] == ":memory:":
        raise ValueError("The original snapshot checks require a file-backed SQLite database")
    database = Path(unquote(match[1].split("?", 1)[0])).resolve()
    return data.resolve(), database


def execute_original_offline(script):
    """Run the original editor QA with an enforced external-network boundary."""
    import runpy
    script = script.resolve()
    expected = ROOT / "tests/regression/editor_voice_outputs_real_qa.py"
    if script != expected:
        raise ValueError("Offline execution is restricted to the selected original editor QA")
    prohibited = []

    def guard(event, values):
        blocked = False
        if event == "socket.connect":
            address = values[1]
            blocked = not (isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"})
        elif event == "socket.getaddrinfo":
            blocked = values[0] not in {"127.0.0.1", "::1", "localhost"}
        elif event == "import":
            blocked = values[0] == "edge_tts" or values[0].startswith("edge_tts.")
        if blocked:
            prohibited.append(event)
            raise RuntimeError("Offline process check rejected a network/Edge fallback attempt; saved voice was retained")

    sys.addaudithook(guard)
    sys.argv = [str(script)]
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        print("OFFLINE_EXECUTION_GUARD=" + json.dumps({"original_script": str(script),
               "prohibited_attempts": prohibited, "edge_imported": "edge_tts" in sys.modules}), flush=True)
    if prohibited or "edge_tts" in sys.modules:
        raise RuntimeError("Offline voice check attempted a prohibited fallback")


def real_project(explicit, data):
    candidates = [explicit.resolve()] if explicit else sorted((data / "studio/projects").glob("*.json"))
    for path in candidates:
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(project, dict) and isinstance(project.get("objects"), list) and project["objects"]:
                return path
        except (OSError, ValueError):
            pass
    if explicit:
        raise ValueError(f"Project is missing, unreadable or has no actual objects: {explicit.resolve()}")
    raise ValueError(f"No existing Studio project with objects was found in {data / 'studio/projects'}; pass --project PATH")


def preflight(args):
    details = {"reasons": []}
    try:
        data, database = configured_locations()
        details.update(data_root=str(data), database=str(database))
        if not database.is_file():
            raise ValueError(f"Configured SQLite database is missing: {database}")
        if args.profile != "quick" and (data != (ROOT / "data").resolve() or database != (ROOT / "data/ak_news.db").resolve()):
            raise ValueError("local/media include original scripts with a fixed repo/data location; configured DATA_ROOT_PATH and DATABASE_URL must resolve to "
                             f"{ROOT / 'data'} and {ROOT / 'data/ak_news.db'}. Current locations are recorded above; no alternate DB was tested.")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10) as db:
            admin = db.execute("SELECT u.id FROM users u JOIN roles r ON r.id=u.role_id WHERE r.slug='admin' AND u.is_active=1 LIMIT 1").fetchone()
            if not admin:
                raise ValueError("The real snapshot has no active administrator for authenticated checks")
            details["active_admin_present"] = True
            if args.profile != "quick":
                if not db.execute("SELECT id FROM source_channels WHERE source_type='rss' AND enabled=1 LIMIT 1").fetchone():
                    raise ValueError("Source HTTP check requires an existing active RSS source (it does not fetch that source)")
                if not db.execute("SELECT id FROM topics LIMIT 1").fetchone():
                    raise ValueError("Source HTTP check requires an existing topic")
                project = real_project(args.project, data)
                details["project"] = {"path": str(project), "sha256": sha256(project)}
            if args.profile == "media":
                if sys.version_info < (3, 12):
                    raise ValueError("Actual render-contention check requires Python 3.12 or newer for eager-start tasks")
                saved = db.execute("SELECT value FROM app_settings WHERE key='default_video_voice'").fetchone()
                voice = (saved[0] if saved else "") or ""
                if voice.startswith("profile:"):
                    profile = db.execute("SELECT is_shared,is_active,reference_path FROM voice_profiles WHERE id=?", (voice.split(":", 1)[1],)).fetchone()
                    if not profile or not profile[0] or not profile[1] or not Path(profile[2] or "").is_file():
                        raise ValueError("Saved offline voice profile must exist, be active/shared and have its real reference audio")
                elif not voice.startswith("vieneu:"):
                    raise ValueError("media requires an already saved offline VieNeu/profile voice; it never changes provider or selects a network voice")
                if importlib.util.find_spec("vieneu") is None:
                    raise ValueError("The existing local VieNeu package is missing")
                for asset in (ROOT / "ffmpeg/ffmpeg.exe", ROOT / "ffmpeg/ffprobe.exe",
                              ROOT / "output/productivity-repair/voice/saved-voice.mp3",
                              ROOT / "data/outputs/one_click/79b37bab1db641adb3e20cbc69528122/02-narration.txt"):
                    if not asset.is_file():
                        raise ValueError(f"Original media check prerequisite is missing: {asset}")
                details["saved_offline_voice"] = voice
    except Exception as exc:
        details["reasons"].append(f"{type(exc).__name__}: {exc}")
    details["status"] = "blocked" if details["reasons"] else "passed"
    return details


def definitions(profile, project, out):
    base = [sys.executable, "-B"]
    stages = [{"id": "core", "command": base + [str(ROOT / "run_verification.py")], "timeout_seconds": 660}]
    if profile != "quick":
        stages.extend([
            {"id": "source_controls", "command": base + [str(ROOT / "tests/regression/source_controls_http_real_qa.py")], "timeout_seconds": 120},
            {"id": "studio_persistence", "command": base + [str(ROOT / "tests/regression/studio_persistence_real_qa.py"), "--project", str(project or "MISSING_PROJECT"),
                                                           "--out", str(out / "studio-artifacts")], "timeout_seconds": 180},
        ])
    if profile == "media":
        stages.extend([
            {"id": "editor_voice", "command": base + [str(Path(__file__).resolve()), "--offline-script",
                                                       str(ROOT / "tests/regression/editor_voice_outputs_real_qa.py")], "timeout_seconds": 300,
             "original_script": str(ROOT / "tests/regression/editor_voice_outputs_real_qa.py")},
            {"id": "voice_render_contention", "command": base + [str(ROOT / "scripts_reconstruct/verify_voice_job_render_contention.py"),
                                                                 "--output", str(out / "voice-contention-artifacts")], "timeout_seconds": 150},
            {"id": "voice_render_cancellation", "command": base + [str(ROOT / "scripts_reconstruct/verify_voice_job_render_contention.py"),
                                                                  "--output", str(out / "voice-cancellation-artifacts"), "--cancel-during-validation"], "timeout_seconds": 150},
        ])
    for stage in stages:
        stage.update(status="blocked", reason="Selected stage has not run", duration_seconds=0, exit_code=None,
                     command_display=subprocess.list2cmdline(stage["command"]))
    return stages


def owned_cleanup(processes, psutil):
    """Stop only PIDs captured as this stage's children, matching creation time."""
    targets, errors = [], []
    for pid, birth in processes.items():
        try:
            child = psutil.Process(pid)
            if abs(child.create_time() - birth) < .01 and child.is_running():
                targets.append(child)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            errors.append(f"PID {pid}: {exc}")
    for child in targets:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            errors.append(f"PID {child.pid}: {exc}")
    _, alive = psutil.wait_procs(targets, timeout=3)
    for child in alive:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            errors.append(f"PID {child.pid}: {exc}")
    _, alive = psutil.wait_procs(alive, timeout=3)
    return {"owned_pids": sorted(processes), "cleanup_errors": errors, "still_alive": [child.pid for child in alive]}


def core_result(log):
    text = log.read_text(encoding="utf-8", errors="replace")
    decoder = json.JSONDecoder()
    for position, character in enumerate(text):
        if character == "{":
            try:
                value, _ = decoder.raw_decode(text[position:])
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("summary"), dict) and isinstance(value.get("checks"), list):
                return value
    return None


def artifact_evidence(log, work):
    """Hash original result files/outputs identified by actual stage output."""
    roots = {work}
    values = []
    text = log.read_text(encoding="utf-8", errors="replace")
    decoder = json.JSONDecoder()
    for position, character in enumerate(text):
        if character == "{":
            try:
                value, _ = decoder.raw_decode(text[position:])
                values.append(value)
            except ValueError:
                continue

    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"snapshot", "isolated_data", "work", "artifact_dir", "output_root", "report_dir", "result_path", "execution_log"} and isinstance(item, str):
                    path = Path(item)
                    if path.is_absolute() and path.exists():
                        roots.add(path if path.is_dir() else path.parent)
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    for value in values:
        visit(value)
    for line in text.splitlines():
        if line.startswith("EVIDENCE="):
            path = Path(line.removeprefix("EVIDENCE="))
            if path.is_absolute() and path.is_dir():
                roots.add(path)
    files = set()
    for root in roots:
        files.update(path for path in root.rglob("*") if path.is_file()
                     and path.suffix.lower() in {".json", ".log", ".mp3", ".wav", ".srt"})
        if root.name == "data" and (root.parent / "result.json").is_file():
            files.add(root.parent / "result.json")
    return [{"path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)} for path in sorted(files)]


def run_stage(stage, out, env, timeout_limit=None):
    import psutil
    work = out / stage["id"]
    work.mkdir()
    temporary = work / "temp"
    temporary.mkdir()
    child_env = dict(env, TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary))
    log = work / "execution.log"
    stage.update(started_at=utc_now(), log=str(log), status="running", reason="", timed_out=False)
    stage["script_sha256"] = sha256(stage["command"][2])
    if stage.get("original_script"):
        stage["original_script_sha256"] = sha256(stage["original_script"])
    began = time.monotonic()
    tracked = {}
    limit = min(stage["timeout_seconds"], timeout_limit) if timeout_limit else stage["timeout_seconds"]
    stage["effective_timeout_seconds"] = limit
    print(f"START {stage['id']} timeout={limit}s", flush=True)
    try:
        with log.open("w", encoding="utf-8") as stream:
            process = subprocess.Popen(stage["command"], cwd=ROOT, env=child_env, stdout=stream,
                                       stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            parent = psutil.Process(process.pid)
            tracked[parent.pid] = parent.create_time()
            while process.poll() is None:
                try:
                    for child in parent.children(recursive=True):
                        tracked[child.pid] = child.create_time()
                except psutil.NoSuchProcess:
                    pass
                if time.monotonic() - began >= limit:
                    stage["timed_out"] = True
                    stage["reason"] = f"Stage exceeded its {limit}s deadline"
                    break
                time.sleep(.05)
            cleanup = owned_cleanup(tracked, psutil)
            stage["process_cleanup"] = cleanup
            stage["exit_code"] = process.wait(timeout=10)
        stage["status"] = "failed" if stage["timed_out"] else ("passed" if stage["exit_code"] == 0 else "blocked" if stage["exit_code"] == 2 else "failed")
        if cleanup["cleanup_errors"] or cleanup["still_alive"]:
            stage.update(status="failed", reason="Could not confirm owned process-tree cleanup")
        if stage["id"] == "core":
            result = core_result(log)
            if result:
                (work / "original-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                stage["original_summary"] = result["summary"]
                stage["external_not_run"] = [item for item in result["checks"] if item.get("status") == "not_run"]
                if result["summary"].get("failed") or result.get("returncode", 0) not in (0, 2):
                    stage.update(status="failed", reason="Original core report contains a failure")
                elif result["summary"].get("blocked") and stage["status"] == "passed":
                    stage.update(status="blocked", reason="Original core report contains a blocked prerequisite")
            elif stage["status"] == "passed":
                stage.update(status="failed", reason="Core exited 0 without its original JSON check report")
        if not stage["reason"] and stage["status"] != "passed":
            stage["reason"] = f"Original command exited {stage['exit_code']}; inspect execution.log"
    except BaseException as exc:
        stage.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        if tracked:
            stage["process_cleanup"] = owned_cleanup(tracked, psutil)
        if isinstance(exc, KeyboardInterrupt):
            stage["reason"] = "Interrupted by user; only this stage's owned process tree was stopped"
            stage["interrupted"] = True
    stage.update(finished_at=utc_now(), duration_seconds=round(time.monotonic() - began, 3))
    stage["log_sha256"] = sha256(log) if log.is_file() else None
    stage["artifacts"] = artifact_evidence(log, work) if log.is_file() else []
    print(f"{stage['status'].upper()} {stage['id']} exit={stage['exit_code']} seconds={stage['duration_seconds']} log={log}", flush=True)


def write_report(report, out):
    (out / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# iNew process checks", "", f"Status: **{report['status']}**. Exit: **{report['exit_code']}**. Profile: `{report['profile']}`.", "",
             f"Started: {report['started_at']}. Finished: {report['finished_at']}.", "",
             "These results cover selected original checks. External work listed separately was not executed.", "",
             "| Stage | Status | Exit | Seconds | Log |", "| --- | --- | --- | --- | --- |"]
    for stage in report["stages"]:
        link = f"[execution.log]({Path(stage['log']).relative_to(out).as_posix()})" if stage.get("log") else "Not started"
        lines.append(f"| {stage['id']} | {stage['status']} | {stage['exit_code']} | {stage['duration_seconds']} | {link} |")
    lines.extend(["", "## Prerequisites", "", "```json", json.dumps(report["preflight"], ensure_ascii=False, indent=2), "```", "", "## Commands and evidence", ""])
    for stage in report["stages"]:
        lines.extend([f"### {stage['id']}", "", "```text", stage["command_display"], "```", "",
                      f"Deadline: {stage['effective_timeout_seconds'] if 'effective_timeout_seconds' in stage else stage['timeout_seconds']}s. Reason: {stage['reason'] or 'Original command completed.'}", "",
                      f"Script SHA256: `{stage.get('script_sha256') or 'not started'}`. Log SHA256: `{stage.get('log_sha256') or 'not created'}`.", "",
                      f"Original result/output hashes recorded: {len(stage.get('artifacts', []))}; see summary.json.", ""])
    lines.extend(["## Code fingerprints", "", f"Unchanged: `{report['code_fingerprint']['unchanged']}`. Hashed files: {report['code_fingerprint']['files_at_start']}.", "",
                  "[Start manifest](source-start.json), [end manifest](source-end.json).", "",
                  "```json", json.dumps(report["code_fingerprint"]["changes"], indent=2), "```", "", "## External work not run", ""])
    for name, reason in EXTERNAL.items():
        lines.append(f"- `{name}`: {reason}")
    lines.extend(["", "An unrun selected stage is blocked and prevents exit 0. The eight external items above do not turn a selected-check pass into a full-app pass.", ""])
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("quick", "local", "media"), default="local")
    parser.add_argument("--project", type=Path, help="Existing real Studio project with a nonempty objects array")
    parser.add_argument("--out", type=Path, help="New evidence directory; existing paths are refused")
    parser.add_argument("--timeout", type=float, help="Lower every stage deadline to at most this many seconds (positive, max 660)")
    parser.add_argument("--offline-script", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.offline_script:
        return execute_original_offline(args.offline_script)
    if args.timeout is not None and not (0 < args.timeout <= 660):
        parser.error("--timeout must be positive and at most 660 seconds")
    os.chdir(ROOT)
    out = (args.out or ROOT / "output/process-checks" / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])).resolve()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(f"BLOCKED: Evidence directory must be new and writable: {out} ({exc})", file=sys.stderr)
        return 2
    began = time.monotonic()
    report = {"schema": "inew-process-checks/v1", "profile": args.profile, "started_at": utc_now(),
              "out": str(out), "primary_configuration_changed": False, "publication_attempted": False,
              "external_not_run": [{"name": name, "status": "not_run", "reason": reason} for name, reason in EXTERNAL.items()]}
    initial = fingerprint()
    (out / "source-start.json").write_text(json.dumps(initial, indent=2), encoding="utf-8")
    report["preflight"] = preflight(args)
    try:
        import psutil
    except ImportError:
        report["preflight"]["status"] = "blocked"
        report["preflight"]["reasons"].append("Existing psutil dependency is unavailable; process ownership cannot be checked")
    project = report["preflight"].get("project", {}).get("path") or args.project
    stages = definitions(args.profile, project, out)
    report["stages"] = stages
    for stage in stages:
        script = Path(stage.get("original_script", stage["command"][2]))
        if not script.is_file():
            report["preflight"]["status"] = "blocked"
            report["preflight"]["reasons"].append(f"Original stage script is missing: {script}")
    if report["preflight"]["status"] == "passed":
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                   PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        for stage in stages:
            run_stage(stage, out, env, args.timeout)
            # Independent stages still supply evidence after a failed/blocked
            # stage. Stop only for an interrupt or uncertain process cleanup.
            cleanup = stage.get("process_cleanup", {})
            if stage.get("interrupted") or cleanup.get("cleanup_errors") or cleanup.get("still_alive"):
                for remaining in stages[stages.index(stage) + 1:]:
                    remaining["reason"] = f"Not started after interruption or uncertain cleanup of {stage['id']}"
                break
    else:
        for stage in stages:
            stage["reason"] = "Not started: " + "; ".join(report["preflight"]["reasons"])
    final = fingerprint()
    (out / "source-end.json").write_text(json.dumps(final, indent=2), encoding="utf-8")
    changes = {key: {"before": initial.get(key), "after": final.get(key)}
               for key in sorted(set(initial) | set(final)) if initial.get(key) != final.get(key)}
    report["code_fingerprint"] = {"unchanged": not changes, "files_at_start": len(initial), "changes": changes,
                                  "start_manifest_sha256": sha256(out / "source-start.json"),
                                  "end_manifest_sha256": sha256(out / "source-end.json")}
    unreadable = [key for key, value in {**initial, **final}.items() if value.startswith("UNREADABLE:")]
    report["code_fingerprint"]["unreadable_files"] = unreadable
    if changes or unreadable or any(stage["status"] == "failed" for stage in stages):
        code, status = 1, "failed"
    elif report["preflight"]["status"] == "blocked" or any(stage["status"] != "passed" for stage in stages):
        code, status = 2, "blocked"
    else:
        code, status = 0, "passed_selected_checks"
    report.update(status=status, exit_code=code, finished_at=utc_now(), duration_seconds=round(time.monotonic() - began, 3))
    report["summary"] = {state: sum(stage["status"] == state for stage in stages) for state in ("passed", "failed", "blocked")}
    write_report(report, out)
    print(json.dumps({key: report[key] for key in ("status", "exit_code", "profile", "summary", "duration_seconds", "out")}, ensure_ascii=False), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
