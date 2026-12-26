"""Verify the real portable entrypoint using isolated paths and an actual HTTP server.

No application, provider, process, or database service is replaced. The explicit
lifespan-off mode prevents initialization/background workers during this smoke.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import urlopen

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import VERSION, BUILD_ID, RUNTIME_VARIANT


def request(base, path):
    try:
        with urlopen(base + path, timeout=3) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, help="Built executable; omit to verify the source entry")
    parser.add_argument("--output", type=Path, default=ROOT / "output/integration-1.0.6/entrypoint-verification")
    parser.add_argument("--startup-timeout", type=float, default=60)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="packaged-entry-", dir=args.output.resolve()))
    command = [str(args.executable.resolve())] if args.executable else [sys.executable, "-B", str(ROOT / "app/packaged_entry.py")]
    data = work / "isolated-data"
    database = work / "isolated-database/qa.db"
    database_url = "sqlite:///" + database.as_posix()
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    isolation = ["--data-root", str(data), "--database-url", database_url]
    diagnostic = subprocess.run(command + ["--diagnose"] + isolation, cwd=work,
        env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=flags)
    (work / "diagnose.stdout.log").write_text(diagnostic.stdout, encoding="utf-8")
    (work / "diagnose.stderr.log").write_text(diagnostic.stderr, encoding="utf-8")
    assert diagnostic.returncode == 0, f"Diagnostic failed: exit={diagnostic.returncode}; evidence={work}"
    info = json.loads(diagnostic.stdout)
    assert (info["app"], info["version"], info["build_id"], info["runtime_variant"]) == ("iNew", VERSION, BUILD_ID, RUNTIME_VARIANT)
    assert info["ok"] and all(value["available"] for value in info["tools"].values())
    assert all(value["exists"] for value in info["assets"].values())
    assert bool(info["runtime"]["frozen"]) == bool(args.executable)
    assert not data.exists() and not database.exists(), "Diagnostics imported runtime config or touched isolated data"
    print("ACTUAL_ENTRY_DIAGNOSTIC_JSON_OK VERSION=" + info["version"] + " BUILD=" + info["build_id"], flush=True)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    stdout_log = work / "server.stdout.log"
    stderr_log = work / "server.stderr.log"
    status = None
    responses = {}
    with stdout_log.open("w", encoding="utf-8") as stdout, stderr_log.open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(command + ["--serve-only", "--host", "127.0.0.1", "--port", str(port),
            "--lifespan", "off"] + isolation, cwd=work, env=environment, stdout=stdout, stderr=stderr, creationflags=flags)
        try:
            deadline = time.monotonic() + args.startup_timeout
            while time.monotonic() < deadline:
                assert process.poll() is None, f"Server exited={process.returncode}; evidence={work}"
                try:
                    code, body = request(base, "/health/info")
                    if code == 200:
                        status = json.loads(body)
                        break
                except (OSError, ValueError):
                    time.sleep(.25)
            assert status is not None, f"Server startup timeout; evidence={work}"
            assert (status["app"], status["version"], status["build_id"]) == ("iNew", VERSION, BUILD_ID)
            for path in ("/health/live", "/health/ready", "/openapi.json",
                         "/static/js/one_click.js", "/static/js/video_studio.js", "/static/vendor/fabric/fabric.min.js"):
                code, body = request(base, path)
                # This smoke intentionally runs with lifespan=off so it cannot
                # initialize a database or background workers.  The application
                # must therefore report liveness while readiness remains
                # explicitly "starting" until normal lifespan startup runs.
                if path == "/health/ready":
                    assert code == 503 and json.loads(body).get("status") == "starting", (path, code, body)
                else:
                    assert code == 200 and body, (path, code)
                responses[path] = {"http": code, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
                if path == "/openapi.json":
                    assert "/api/one-click/start" in json.loads(body)["paths"]
                if path.startswith("/static/"):
                    original = ROOT / "app/web" / path.removeprefix("/")
                    assert hashlib.sha256(original.read_bytes()).hexdigest() == hashlib.sha256(body).hexdigest(), path
            print("ACTUAL_UVICORN_HEALTH_INFO_LIVE_HTTP=200_READY_STARTING_HTTP=503", flush=True)
            print("ACTUAL_OPENAPI_ONE_CLICK_ROUTE_AND_BUNDLED_STATIC_BYTES_MATCH=True", flush=True)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    assert not database.exists(), "Lifespan-off HTTP smoke unexpectedly initialized the isolated SQLite database"
    evidence = {"verified_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": "frozen" if args.executable else "source", "entry": command[-1], "work": str(work),
        "diagnostic": info, "health_info": status, "responses": responses,
        "lifespan": "off", "isolated_database_created": database.exists(),
        "providers_called": False, "production_database_accessed": False,
        "server_exit_code_after_termination": process.returncode}
    (work / "verification.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    (args.output / "latest-verification.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print("EXPLICIT_LIFESPAN_OFF_ISOLATED_SQLITE_NOT_INITIALIZED=True", flush=True)
    print("ENTRYPOINT_ACTUAL_VERIFICATION_PASSED EVIDENCE=" + str(work), flush=True)
    if info["warnings"]:
        print("DIAGNOSTIC_DEPENDENCY_WARNINGS=" + json.dumps(info["warnings"]), flush=True)


if __name__ == "__main__":
    main()
