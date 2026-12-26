"""Portable production entrypoint with explicit diagnostics and isolated QA modes.

Normal startup delegates to app.launcher.serve. No runtime features are disabled
unless the caller explicitly selects Uvicorn's --serve-only --lifespan off mode.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
if not getattr(sys, "frozen", False) and __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.version import VERSION, BUILD_ID, RUNTIME_VARIANT


def _port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def _arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--diagnose", action="store_true", help="Print safe runtime/resource JSON without importing the application")
    mode.add_argument("--serve-only", action="store_true", help="Run the real ASGI application without opening a browser or tray")
    mode.add_argument("--upgrade-database", action="store_true", help="Run the normal database startup/upgrade, then exit without workers")
    mode.add_argument("--check-voice", action="store_true", help="Export a real offline voice diagnostic without permitting a fallback provider")
    mode.add_argument("--verification-worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--user-id", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--host", help="Explicit server host override")
    parser.add_argument("--port", type=_port, help="Explicit server port override")
    parser.add_argument("--data-root", type=Path, help="Explicit writable application data root")
    parser.add_argument("--database-url", help="Explicit database URL; never included in diagnostic output")
    parser.add_argument("--lifespan", choices=("auto", "on", "off"), help="Explicit Uvicorn lifespan mode; requires --serve-only")
    parser.add_argument("--voice-key", default="vieneu:Hải Đăng", help="Offline voice to diagnose")
    parser.add_argument("--text", help="Actual narration for the offline voice diagnostic")
    parser.add_argument("--output", type=Path, help="New audio file for the offline voice diagnostic")
    args = parser.parse_args(argv)
    if args.lifespan is not None and not args.serve_only:
        parser.error("--lifespan requires --serve-only")
    if args.upgrade_database and (args.database_url is None or args.data_root is None):
        parser.error("--upgrade-database requires explicit --database-url and --data-root")
    if args.check_voice and (args.database_url is None or args.data_root is None or not args.text or args.output is None):
        parser.error("--check-voice requires --database-url, --data-root, --text and --output")
    if args.check_voice and (not args.voice_key.startswith("vieneu:") or args.output.exists()):
        parser.error("--check-voice requires an offline VieNeu voice and a new output file")
    return args


def _apply_overrides(args):
    # These must run before the first app.config import in either serving path.
    if args.data_root is not None:
        os.environ["DATA_ROOT_PATH"] = str(args.data_root.expanduser().resolve())
    if args.database_url is not None:
        os.environ["DATABASE_URL"] = args.database_url
    if args.host is not None:
        os.environ["HOST"] = args.host
    if args.port is not None:
        os.environ["PORT"] = str(args.port)


def _module_location(name, required):
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError, AttributeError):
        spec = None
    return {"found": spec is not None, "origin": str(spec.origin) if spec and spec.origin else None,
            "required": required}


def _tool_info(command):
    path = shutil.which(command)
    if path is None and Path(command).is_file():
        path = str(Path(command).resolve())
    result = {"path": path, "available": False, "version": None, "returncode": None}
    if path is None:
        return result
    try:
        completed = subprocess.run([path, "-version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        output = completed.stdout or completed.stderr
        result.update({"returncode": completed.returncode, "available": completed.returncode == 0,
                       "version": output.splitlines()[0][:300] if output.splitlines() else None})
    except (OSError, subprocess.TimeoutExpired) as error:
        result["error_type"] = type(error).__name__
    return result


def diagnose():
    """Inspect code/resources only: no app.config, app.main, data, or DB import."""
    from app.resources import get_asset_path, get_base_dir
    from app.services.proc import FFMPEG_BIN, FFPROBE_BIN

    resources = {
        "templates": "app/web/templates", "static": "app/web/static",
        "login_template": "app/web/templates/login.html",
        "post_detail_template": "app/web/templates/post_detail.html",
        "video_editor_template": "app/web/templates/video_editor.html",
        "one_click_js": "app/web/static/js/one_click.js",
        "video_studio_js": "app/web/static/js/video_studio.js",
        "fabric": "app/web/static/vendor/fabric/fabric.min.js",
        "app_icon": "app/web/static/img/app.ico",
    }
    assets = {}
    for name, relative in resources.items():
        path = get_asset_path(relative).resolve()
        is_directory = name in {"templates", "static"}
        assets[name] = {"path": str(path), "kind": "directory" if is_directory else "file",
                        "exists": path.is_dir() if is_directory else path.is_file()}
    native = {name: _module_location(name, True) for name in ("_sqlite3", "_ssl", "_ctypes", "unicodedata")}
    required = ("fastapi", "uvicorn", "sqlalchemy", "jinja2", "pydantic_settings", "PIL", "httpx")
    optional = ("edge_tts", "onnxruntime", "vieneu", "pystray", "yt_dlp", "anthropic", "aiogram", "telethon")
    modules = {name: _module_location(name, True) for name in required}
    modules.update({name: _module_location(name, False) for name in optional})
    tools = {"ffmpeg": _tool_info(FFMPEG_BIN), "ffprobe": _tool_info(FFPROBE_BIN)}
    failures = (["missing required asset: " + name for name, value in assets.items() if not value["exists"]]
        + ["missing native module: " + name for name, value in native.items() if not value["found"]]
        + ["unavailable required tool: " + name for name, value in tools.items() if not value["available"]]
        + ["missing required dependency: " + name for name, value in modules.items() if value["required"] and not value["found"]])
    warnings = failures + ["optional dependency not found: " + name for name, value in modules.items()
                           if not value["required"] and not value["found"]]
    return {"app": "iNew", "version": VERSION, "build_id": BUILD_ID, "runtime_variant": RUNTIME_VARIANT,
        "ok": not failures,
        "runtime": {"frozen": bool(getattr(sys, "frozen", False)), "executable": sys.executable,
                    "prefix": sys.prefix, "base_prefix": sys.base_prefix,
                    "python_version": sys.version.split()[0], "platform": sys.platform,
                    "resource_root": str(get_base_dir().resolve()), "native_modules": native},
        "assets": assets, "tools": tools, "module_locations": modules,
        "warnings": warnings,
        "scope": "module locations and real tool versions only; model weights and provider readiness are not tested"}


def main(argv=None):
    args = _arguments(argv)
    _apply_overrides(args)
    if args.verification_worker:
        from app.services.verification_worker import main as verify
        worker_args = [str(args.verification_worker)]
        if args.user_id is not None:
            worker_args += ["--user-id", str(args.user_id)]
        return verify(worker_args)
    if args.diagnose:
        result = diagnose()
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    if args.upgrade_database:
        from app.init_db import init_db
        from app.database import engine
        init_db()
        if engine.dialect.name == "sqlite":
            with engine.connect() as connection:
                integrity = connection.exec_driver_sql("PRAGMA integrity_check").scalar()
                if integrity != "ok":
                    raise RuntimeError("Database integrity check failed after startup upgrade")
        engine.dispose()
        print(json.dumps({"app": "iNew", "version": VERSION, "build_id": BUILD_ID,
                          "database_upgraded": True, "workers_started": False}))
        return 0
    if args.check_voice:
        import asyncio
        from app.services import voice_studio
        completed = asyncio.run(voice_studio.synthesize_to_file(args.text, args.voice_key, args.output,
                                                  allow_fallback=False, raise_on_error=True))
        valid, duration, _ = voice_studio._verify_audio_file(args.output)
        if not completed or not valid:
            raise RuntimeError("The real offline voice diagnostic failed")
        engine = getattr(voice_studio._engine_instance, "engine", None)
        model_paths = {name: {key: str(value.resolve()) if isinstance(value, Path) else value
                             for key, value in getattr(engine, attribute, {}).items()}
                       for name, attribute in (("v3", "v3_paths"), ("codec", "codec_paths"))}
        print(json.dumps({"app": "iNew", "version": VERSION, "build_id": BUILD_ID,
                          "voice_check": True, "voice_key": args.voice_key,
                          "output": str(args.output.resolve()), "duration_seconds": duration,
                          "fallback_allowed": False, "frozen": bool(getattr(sys, "frozen", False)),
                          "model_paths": model_paths}))
        return 0
    if args.serve_only:
        import uvicorn
        from app.config import settings
        uvicorn.run("app.main:app", host=args.host if args.host is not None else settings.HOST,
                    port=args.port if args.port is not None else settings.PORT,
                    lifespan=args.lifespan or "auto", reload=False)
        return 0
    from app.launcher import serve
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
