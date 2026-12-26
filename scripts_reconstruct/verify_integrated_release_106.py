"""Exercise the delivered EXE against a backup of real installation data.

Writes and voice output are confined to a new QA directory. No provider, app,
database or transport is replaced. AI/Flow/video generation is not repeated.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import BUILD_ID as CURRENT_BUILD_ID, VERSION as CURRENT_VERSION
RUN_ID = "79b37bab1db641adb3e20cbc69528122"
VIDEO_SHA = "5a13720d635af33ea7d0a6bedf6d8d0b36a46af7580c2e4abd3bec3df3ed99a8"


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def command(args, work, environment, name, timeout=180):
    result = subprocess.run(args, cwd=work, env=environment, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (work / (name + ".stdout.log")).write_text(result.stdout, encoding="utf-8")
    (work / (name + ".stderr.log")).write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, f"{name} exited {result.returncode}; inspect {work}"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    runtime = parser.add_mutually_exclusive_group(required=True)
    runtime.add_argument("--executable", type=Path)
    runtime.add_argument("--source", action="store_true", help="Exercise the actual source entrypoint before freezing")
    parser.add_argument("--source-data", type=Path, default=ROOT / "data")
    parser.add_argument("--output", type=Path, default=ROOT / "output/integration-1.0.6/release-verification")
    parser.add_argument("--check-voice", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="actual-release-", dir=args.output.resolve()))
    data = work / "data"
    data.mkdir()
    database = data / "ak_news.db"
    source_db = args.source_data / "ak_news.db"
    with sqlite3.connect(source_db.resolve().as_uri() + "?mode=ro", uri=True) as source:
        source.execute("PRAGMA query_only=ON")
        with sqlite3.connect(database) as destination:
            source.backup(destination)
    # Local QA keeps the installation's encryption context; it is never shipped.
    secret = args.source_data / ".secret_key"
    if secret.is_file():
        shutil.copy2(secret, data / secret.name)
    original_video = args.source_data / "outputs/custom_video_9d86b1c860de4d568b598ce21d328dcf.mp4"
    assert digest(original_video) == VIDEO_SHA
    copied_video = data / "outputs" / original_video.name
    copied_video.parent.mkdir()
    shutil.copy2(original_video, copied_video)
    original_manifest = args.source_data / "outputs/one_click" / RUN_ID / "manifest.json"
    copied_manifest = data / "outputs/one_click" / RUN_ID / "manifest.json"
    copied_manifest.parent.mkdir(parents=True)
    shutil.copy2(original_manifest, copied_manifest)
    original_project = args.source_data / "studio/projects/6874.json"
    copied_project = data / "studio/projects/6874.json"
    copied_project.parent.mkdir(parents=True)
    shutil.copy2(original_project, copied_project)
    project = json.loads(original_project.read_text(encoding="utf-8"))
    assert len(project["objects"]) == 89
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", HF_HUB_OFFLINE="1",
        HF_HOME=str(work / "empty-hf-home"), HF_HUB_CACHE=str(work / "empty-hf-cache"),
        TRANSFORMERS_OFFLINE="1", VERSION="1.0.0", APP_VERSION="1.0.0")
    for name in ("VIENEU_MODEL_DIR", "MOSS_MODEL_DIR", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE"):
        environment.pop(name, None)
    environment.update(VOICE_ENGINE_MODE="v3turbo", VOICE_ENGINE_PRECISION="fp32")
    isolation = ["--data-root", str(data), "--database-url", "sqlite:///" + database.as_posix()]
    entry = ([str(args.executable.resolve())] if args.executable else
             [sys.executable, "-B", str(ROOT / "app/packaged_entry.py")])
    runtime_label = "frozen" if args.executable else "source"
    command(entry + ["--upgrade-database"] + isolation, work, environment, "actual-" + runtime_label + "-upgrade")
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        columns = {row[1] for row in db.execute("PRAGMA table_info(generated_videos)")}
        for column in ("file_path", "output_path"):
            if column in columns:
                db.execute('UPDATE generated_videos SET "' + column + '"=? WHERE id=853', (str(copied_video),))
        db.commit()
        publish_before = db.execute("SELECT count(*) FROM publish_logs WHERE raw_post_id=6874").fetchone()[0]
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    responses = {}
    with (work / "server.stdout.log").open("w", encoding="utf-8") as stdout, (work / "server.stderr.log").open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(entry + ["--serve-only", "--host", "127.0.0.1", "--port", str(port),
            "--lifespan", "off"] + isolation, cwd=work, env=environment, stdout=stdout, stderr=stderr,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, follow_redirects=False, trust_env=False) as client:
                deadline = time.monotonic() + 60
                while True:
                    assert process.poll() is None, f"Actual frozen server exited; inspect {work}"
                    try:
                        info_response = client.get("/health/info")
                        if info_response.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert time.monotonic() < deadline, f"Startup timeout; inspect {work}"
                    time.sleep(.25)
                info = info_response.json()
                assert info["version"] == CURRENT_VERSION and info["build_id"] == CURRENT_BUILD_ID
                login = client.post("/login", data={"username": os.environ.get("INEW_TEST_USERNAME", "admin"),
                    "password": os.environ.get("INEW_TEST_PASSWORD", "admin123456")})
                assert login.status_code == 303 and client.cookies, f"Real snapshot authentication failed; inspect {work}"
                for path in ("/dashboard", "/posts/6874?video_id=853", "/settings/ai", "/voice", "/videos", "/topics", "/editor/video?post_id=6874"):
                    response = client.get(path)
                    assert response.status_code == 200, f"{path}: HTTP {response.status_code}; inspect {work}"
                    if path == "/dashboard":
                        assert ">v1.0.6</span>" in response.text, "Dashboard version badge differs from packaged identity"
                    responses[path] = {"http": response.status_code, "bytes": len(response.content)}
                flow_before = client.get("/api/flow/accounts")
                assert flow_before.status_code == 200 and flow_before.json()["ok"]
                if args.executable:
                    assert not (data / "flow_config.json").exists(), "Expected a read without an existing Flow config"
                flow_config = json.loads((args.source_data / "flow_config.json").read_text(encoding="utf-8"))
                image_choice = {key: flow_config[key] for key in ("engine", "model")}
                flow_saved = client.post("/api/flow/config", json=image_choice)
                assert flow_saved.status_code == 200 and flow_saved.json()["ok"]
                flow_reloaded = client.get("/api/flow/accounts")
                assert flow_reloaded.status_code == 200 and flow_reloaded.json()["ok"]
                saved_choice = flow_reloaded.json()["config"]
                assert {key: saved_choice[key] for key in image_choice} == image_choice
                status = client.get("/api/one-click/" + RUN_ID)
                assert status.status_code == 200
                run = status.json()["run"]
                assert run["status"] == "done" and run["result"]["video_id"] == 853
                assert len(run["stages"]) == 6 and all(stage["status"] == "done" for stage in run["stages"])
                assert run["settings"]["voice_key"] == "edge:vi-VN-NamMinhNeural"
                studio_response = client.get("/api/studio/project", params={"post_id": 6874})
                assert studio_response.status_code == 200
                assert studio_response.json()["project"] == project
                options = client.get("/api/one-click/preferences")
                assert options.status_code == 200 and len(options.json()["options"]) == 5
                playback = client.get("/outputs/" + original_video.name, headers={"Range": "bytes=0-1023"})
                assert playback.status_code == 206 and playback.content[4:8] == b"ftyp"
                assert len(playback.content) == 1024
                assert playback.headers["content-range"] == f"bytes 0-1023/{copied_video.stat().st_size}"
                with copied_video.open("rb") as video_stream:
                    assert playback.content == video_stream.read(1024)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    voice_checked = False
    voice_diagnostic = None
    if args.check_voice:
        narration = (args.source_data / "outputs/one_click" / RUN_ID / "02-narration.txt").read_text(encoding="utf-8")
        voice_result = command(entry + ["--check-voice", "--voice-key", "vieneu:Hải Đăng", "--text", narration[:160],
                 "--output", str(work / ("actual-" + runtime_label + "-offline.mp3"))] + isolation,
                work, dict(environment, PYTHONIOENCODING="cp1252"),
                "actual-" + runtime_label + "-offline-voice", timeout=240)
        voice_diagnostic = json.loads(next(line for line in reversed(voice_result.stdout.splitlines()) if line.startswith("{")))
        assert voice_diagnostic["voice_check"] and voice_diagnostic["fallback_allowed"] is False
        assert voice_diagnostic["frozen"] == bool(args.executable)
        model_root = args.executable.resolve().parent if args.executable else ROOT
        assert Path(voice_diagnostic["model_paths"]["v3"]["root"]).resolve() == model_root / "models/vieneu-v3-turbo"
        assert Path(voice_diagnostic["model_paths"]["codec"]["root"]).resolve() == model_root / "models/moss-codec"
        voice_checked = True
    empty_external_cache = all(not folder.exists() or not any(folder.iterdir())
                               for folder in (work / "empty-hf-home", work / "empty-hf-cache"))
    assert empty_external_cache, "Voice diagnostic wrote to an external model cache"
    with sqlite3.connect(database) as db:
        publish_after = db.execute("SELECT count(*) FROM publish_logs WHERE raw_post_id=6874").fetchone()[0]
        assert publish_after == publish_before == 0
    assert digest(original_video) == digest(copied_video) == VIDEO_SHA
    assert digest(original_manifest) == digest(copied_manifest)
    assert digest(original_project) == digest(copied_project)
    result = {"app": info, "real_source_database_backed_up": True, "runtime_checked": runtime_label,
        "frozen_upgrade": bool(args.executable), "actual_upgrade_passed": True,
        "real_snapshot_authenticated": True, "pages": responses, "completed_video_id": 853,
        "dashboard_version_badge": "1.0.6", "image_choice_roundtrip": image_choice,
        "six_real_stages_preserved": True, "saved_preferences_count": 5, "saved_studio_objects_preserved": 89,
        "playback_http": playback.status_code,
        "original_video_sha256_unchanged": VIDEO_SHA, "publish_count_before": publish_before,
        "publish_count_after": publish_after, "actual_offline_voice_checked": voice_checked,
        "frozen_offline_voice_checked": voice_checked and bool(args.executable),
        "voice_diagnostic": voice_diagnostic, "empty_external_hf_cache": empty_external_cache,
        "production_database_written": False, "provider_generation_repeated": False, "work": str(work)}
    (work / "verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ACTUAL_" + runtime_label.upper() + "_UPGRADE_AND_REAL_SNAPSHOT_PAGES_PASS=" + str(len(responses)))
    print("ACTUAL_PRESERVED_SIX_STAGES_VIDEO_853_PLAYBACK_HTTP=206 PUBLISH_LOGS=0")
    print("ACTUAL_DASHBOARD_BADGE=1.0.6 ACTUAL_FLOW_CONFIG_READ_AND_SAVE=True")
    print("ACTUAL_" + runtime_label.upper() + "_OFFLINE_VOICE_CHECKED=" + str(voice_checked))
    print("EVIDENCE=" + str(work))


if __name__ == "__main__":
    main()
