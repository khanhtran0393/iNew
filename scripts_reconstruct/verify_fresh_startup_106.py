"""Bounded real first-start smoke: normal lifecycle, fresh SQLite, no saved credentials.

No worker, transport or database is replaced. Public default RSS reads may occur.
Only this verifier's process tree is terminated. No installer is launched.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import BUILD_ID as CURRENT_BUILD_ID, VERSION as CURRENT_VERSION
WORKER_MARKERS = (
    "Outbox Dispatcher background worker started.",
    "RSS Mainstream News Collector background worker started.",
    "Automated SQLite Gzip backup worker loop initialized.",
    "Benchmark telemetry worker loop initialized.",
    "Automated disk & storage maintenance worker loop initialized.",
    "Automated Trafilatura article extractor loop initialized.",
    "Automated video production scheduler loop initialized.",
    "Public Telegram web channel collector loop initialized.",
    "Automated newspaper web news crawler worker loop initialized.",
    "Telegram MTProto live ingestion service initialized.",
)
ERROR_LINE = re.compile(r"\[(?:ERROR|CRITICAL)\]|^(?:ERROR|CRITICAL):|Traceback \(most recent call last\)|"
                        r"Task exception was never retrieved|Exception in (?:thread|callback)", re.I)


def literal_settings_defaults():
    """Override retained .env fields with actual code defaults without importing config."""
    tree = ast.parse((ROOT / "app/config.py").read_text(encoding="utf-8-sig"))
    settings = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Settings")
    defaults = {}
    for node in settings.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        annotation = ast.unparse(node.annotation)
        if "ClassVar" in annotation:
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            raise RuntimeError("Cannot safely derive normal setting default: " + node.target.id)
        if value is None:
            if node.target.id != "DATA_ROOT_PATH":
                raise RuntimeError("Unspecified nullable setting requires explicit isolation: " + node.target.id)
            continue
        defaults[node.target.id] = value
    return defaults


def clean_environment(work: Path, runtime_directory: Path, base_url: str):
    keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PROCESSOR_ARCHITECTURE",
            "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS", "SYSTEMDRIVE"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in keep}
    defaults = literal_settings_defaults()
    for key, value in defaults.items():
        environment[key] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict, bool)) else str(value)
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN", "TELEGRAM_PHONE",
                "TELEGRAM_SESSION_STRING", "AI_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "LICENSE_KEY", "LICENSE_SERVER_URL", "POSTGRES_PASSWORD"):
        environment[key] = ""
    windows = Path(os.environ.get("WINDIR", "C:/Windows"))
    environment["PATH"] = os.pathsep.join(map(str, (runtime_directory, runtime_directory / "ffmpeg",
                                                   windows / "System32", windows)))
    profile = work / "empty-profile"
    temporary = work / "temp"
    temporary.mkdir()
    environment.update({
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1",
        "USERPROFILE": str(profile), "HOME": str(profile),
        "LOCALAPPDATA": str(work / "local-app-data"), "APPDATA": str(work / "app-data"),
        "TEMP": str(temporary), "TMP": str(temporary),
        "HF_HOME": str(work / "external-cache/hf-home"),
        "HF_HUB_CACHE": str(work / "external-cache/hf-hub"),
        "HUGGINGFACE_HUB_CACHE": str(work / "external-cache/hf-hub"),
        "XDG_CACHE_HOME": str(work / "external-cache/xdg"),
        "TRANSFORMERS_CACHE": str(work / "external-cache/transformers"),
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PUBLIC_BASE_URL": base_url,
    })
    digest = hashlib.sha256(json.dumps(defaults, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return environment, digest


def file_snapshot(roots):
    snapshot = {}
    for root in roots:
        if not root.is_dir():
            continue
        for parent, directories, filenames in os.walk(root, followlinks=False):
            directories[:] = [name for name in directories if not (Path(parent) / name).is_symlink()]
            for filename in filenames:
                path = Path(parent) / filename
                try:
                    stat = path.stat()
                    snapshot[str(path.resolve())] = (stat.st_size, stat.st_mtime_ns)
                except FileNotFoundError:
                    pass
    return snapshot


def snapshot_delta(before, after):
    return {"created": sorted(set(after) - set(before)), "deleted": sorted(set(before) - set(after)),
            "modified": sorted(path for path in set(before) & set(after) if before[path] != after[path])}


class OwnedProcesses:
    def __init__(self, process):
        self.process = process
        self.known = {}
        self.remember()

    def remember(self):
        pending = [self.process.pid] + list(self.known)
        for pid in pending:
            try:
                process = psutil.Process(pid)
                if pid in self.known and process.create_time() != self.known[pid]:
                    continue
                self.known[pid] = process.create_time()
                for child in process.children(recursive=True):
                    self.known[child.pid] = child.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

    def open_databases(self):
        self.remember()
        result = set()
        for pid, created in list(self.known.items()):
            try:
                process = psutil.Process(pid)
                if process.create_time() == created:
                    for item in process.open_files():
                        name = item.path.lower()
                        if name.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")):
                            result.add(str(Path(item.path).resolve()))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return result

    def stop(self):
        self.remember()
        live = []
        for pid, created in sorted(self.known.items(), key=lambda item: item[1], reverse=True):
            try:
                process = psutil.Process(pid)
                if process.create_time() == created and process.is_running():
                    process.terminate()
                    live.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _, remaining = psutil.wait_procs(live, timeout=5)
        for process in remaining:
            try:
                if process.create_time() == self.known[process.pid]:
                    process.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _, remaining = psutil.wait_procs(remaining, timeout=5)
        self.process.wait(timeout=5)
        return [process.pid for process in remaining if process.is_running()]


def database_checks(database: Path):
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as db:
        db.execute("PRAGMA query_only=ON")
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"roles", "users", "topics", "source_channels", "publish_targets", "publish_logs", "ai_api_keys"}
        if not required.issubset(tables):
            raise RuntimeError("Fresh database is missing required tables: " + ", ".join(sorted(required - tables)))
        counts = {name: db.execute('SELECT count(*) FROM "' + name + '"').fetchone()[0] for name in sorted(required)}
        if integrity != "ok" or counts["roles"] < 5 or counts["users"] < 1 or counts["topics"] < 4:
            raise RuntimeError("Fresh database integrity/default seeding failed: " + str(counts))
        if any(counts[name] for name in ("publish_targets", "publish_logs", "ai_api_keys")):
            raise RuntimeError("Fresh DB unexpectedly contains publishing targets/logs or saved provider keys.")
        return {"integrity": integrity, "table_count": len(tables), "counts": counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", action="store_true")
    mode.add_argument("--executable", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "output/integration-1.0.6/fresh-startup-verification")
    parser.add_argument("--observe-seconds", type=float, default=10)
    parser.add_argument("--startup-timeout", type=float, default=60)
    args = parser.parse_args()
    if not 5 <= args.observe_seconds <= 30 or not 5 <= args.startup_timeout <= 180:
        parser.error("Observation must be 5..30 seconds; startup timeout must be 5..180 seconds.")
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="fresh-startup-", dir=args.output.resolve()))
    runtime = args.executable.resolve() if args.executable else ROOT / "app/packaged_entry.py"
    if args.executable and (not runtime.is_file() or work.is_relative_to(runtime.parent)):
        parser.error("A real EXE and a QA output directory outside its package are required.")
    watched = [runtime.parent] if args.executable else [ROOT / name for name in
               ("app", "vieneu", "vieneu_utils", "sea_g2p", "models", "ffmpeg")]
    before = file_snapshot(watched)
    data = work / "data"
    database = work / "database/fresh.db"
    database.parent.mkdir()
    assert not data.exists() and not database.exists()
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    environment, defaults_sha = clean_environment(work, runtime.parent if args.executable else ROOT, base_url)
    entry = [str(runtime)] if args.executable else [sys.executable, "-B", str(runtime)]
    invocation = entry + ["--serve-only", "--lifespan", "on", "--host", "127.0.0.1", "--port", str(port),
                          "--data-root", str(data), "--database-url", "sqlite:///" + database.as_posix()]
    failures, samples, opened_databases = [], [], set()
    process = owner = None
    remaining = []
    observed = 0.0
    with (work / "server.stdout.log").open("w", encoding="utf-8") as stdout, \
         (work / "server.stderr.log").open("w", encoding="utf-8") as stderr:
        try:
            process = subprocess.Popen(invocation, cwd=work, env=environment, stdout=stdout, stderr=stderr,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            owner = OwnedProcesses(process)
            print(f"REAL_FRESH_STARTUP_PID={process.pid} LIFESPAN=on WORK={work}", flush=True)
            with httpx.Client(base_url=base_url, timeout=2, follow_redirects=False, trust_env=False) as client:
                deadline = time.monotonic() + args.startup_timeout
                while True:
                    owner.remember()
                    if process.poll() is not None:
                        raise RuntimeError(f"Real lifecycle process exited before readiness: {process.returncode}")
                    try:
                        response = client.get("/health/ready")
                        if response.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Real normal-lifecycle readiness timeout")
                    time.sleep(.2)
                started = time.monotonic()
                while time.monotonic() - started < args.observe_seconds:
                    if process.poll() is not None:
                        raise RuntimeError(f"Real lifecycle process exited during observation: {process.returncode}")
                    current = {}
                    for path in ("/health/info", "/health/live", "/health/ready"):
                        response = client.get(path)
                        if response.status_code != 200:
                            raise RuntimeError(f"Normal-lifecycle {path} returned HTTP {response.status_code}")
                        current[path] = {"http": response.status_code, "json": response.json()}
                    info = current["/health/info"]["json"]
                    if (info.get("app"), info.get("version"), info.get("build_id")) != (
                            "iNew", CURRENT_VERSION, CURRENT_BUILD_ID):
                        raise RuntimeError("Fresh runtime release identity mismatch")
                    samples.append(current)
                    opened_databases.update(owner.open_databases())
                    time.sleep(min(1, max(0, args.observe_seconds - (time.monotonic() - started))))
                observed = time.monotonic() - started
        except Exception as error:
            failures.append(type(error).__name__ + ": " + str(error))
        finally:
            if owner is not None:
                try:
                    remaining = owner.stop()
                except Exception as error:
                    failures.append("Owned-process cleanup: " + str(error))
    logs = "\n".join((work / name).read_text(encoding="utf-8", errors="replace") for name in
                     ("server.stdout.log", "server.stderr.log"))
    for logfile in data.glob("logs/**/*.log") if data.exists() else []:
        logs += "\n" + logfile.read_text(encoding="utf-8", errors="replace")
    worker_markers = {marker: marker in logs for marker in WORKER_MARKERS}
    missing_workers = [marker for marker, found in worker_markers.items() if not found]
    errors = [line for line in logs.splitlines() if ERROR_LINE.search(line)]
    if "Application startup complete." not in logs or missing_workers:
        failures.append("Normal lifecycle/worker initialization markers missing: " + ", ".join(missing_workers))
    if errors:
        failures.append(f"Real worker/runtime error log lines observed: {len(errors)}")
    changes = snapshot_delta(before, file_snapshot(watched))
    if changes["created"] or (args.executable and (changes["modified"] or changes["deleted"])):
        failures.append("New/modified writable files appeared beside the runtime/source resources.")
    external_db = [path for path in sorted(opened_databases) if not Path(path).is_relative_to(work)]
    if external_db:
        failures.append("A sampled SQLite handle points outside the fresh QA root.")
    cache_files = sorted(str(path.relative_to(work)) for path in (work / "external-cache").rglob("*") if path.is_file())
    if cache_files:
        failures.append("External model cache acquired files during normal startup.")
    if remaining:
        failures.append("Owned QA process descendants remain running: " + str(remaining))
    database_result = None
    try:
        if not database.is_file():
            raise RuntimeError("Normal startup did not create its explicit fresh SQLite database.")
        database_result = database_checks(database)
    except Exception as error:
        failures.append(type(error).__name__ + ": " + str(error))
    result = {"passed": not failures, "runtime_checked": "frozen" if args.executable else "source",
        "entry": str(runtime), "work": str(work), "lifespan": "on", "mocks_used": False,
        "workers_disabled": False, "normal_default_settings_sha256": defaults_sha,
        "inherited_provider_credentials_used": False, "observation_seconds": observed,
        "health_samples": samples, "worker_initialization": worker_markers,
        "error_log_lines": errors, "fresh_database": database_result,
        "runtime_file_changes": changes, "source_existing_file_changes_are_advisory": not bool(args.executable),
        "external_model_cache_files": cache_files, "sampled_database_handles": sorted(opened_databases),
        "database_handle_sampling_only": True, "outside_qa_database_handles": external_db,
        "owned_processes": sorted(owner.known) if owner else [], "remaining_owned_processes": remaining,
        "failures": failures, "public_default_rss_reads_permitted": True, "installer_launched": False}
    (work / "verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "latest-verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("REAL_NORMAL_LIFESPAN_OBSERVATION_SECONDS=" + str(round(observed, 3)))
    print("REAL_FRESH_DATABASE=" + json.dumps(database_result, ensure_ascii=False))
    print("REAL_WORKER_ERROR_LINES=" + str(len(errors)))
    print("RUNTIME_NEW_WRITABLE_FILES=" + str(len(changes["created"])))
    print("EXTERNAL_MODEL_CACHE_FILES=" + str(len(cache_files)))
    print("FRESH_STARTUP_" + ("PASSED" if not failures else "FAILED") + " EVIDENCE=" + str(work))
    for failure in failures:
        print("FAILURE=" + failure)
    for line in errors[:20]:
        print("ACTUAL_LOG=" + line)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
