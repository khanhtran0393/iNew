#!/usr/bin/env python3
"""
Shared Zero-Mocking E2E Test Harness for iNew.

Provides workspace/DB isolation, ephemeral-port server lifecycle management
(`uvicorn` and `main.py` entrypoints), isolated subprocess execution, real
asset copying, and empirical media/clean-room validators.
"""
import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import hashlib
import json
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VENV_PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
FFMPEG_BIN = REPO_ROOT / "ffmpeg" / "ffmpeg.exe"
FFPROBE_BIN = REPO_ROOT / "ffmpeg" / "ffprobe.exe"
SAMPLE_PHOTO_DIR = REPO_ROOT / "data" / "raw_media" / "2026" / "11" / "19" / "5646"

_DATA_SUBDIRS = (
    "outputs",
    "outputs/image_studio",
    "raw_media",
    "final_outputs",
    "voices",
    "lipsync",
    "avatars",
    "backups",
    "edited_media",
)

_FIRST_PARTY_CODE_ROOTS = (
    "app",
    "tests",
    "scripts_reconstruct",
    "vieneu",
    "sea_g2p",
    "vieneu_utils",
    "source/app",
    "source/vieneu",
    "source/sea_g2p",
    "source/vieneu_utils",
)
_FORBIDDEN_MEDIA_TOKENS = ("mock", "dummy", "empty_synth", "fallback_lavfi")
_MEDIA_FILE_EXTENSIONS = {".mp4", ".mp3", ".png", ".jpg", ".jpeg", ".wav"}
_ISOLATED_MEDIA_HYGIENE_FAILURES: set[str] = set()

_SRT_TIMESTAMP_RE = re.compile(
    r"^\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3}"
)
_VOLUME_MEAN_RE = re.compile(r"mean_volume:\s*([+-]?\d+(?:\.\d+)?|-?inf)\s*dB", re.IGNORECASE)
_VOLUME_MAX_RE = re.compile(r"max_volume:\s*([+-]?\d+(?:\.\d+)?|-?inf)\s*dB", re.IGNORECASE)


def find_free_port() -> int:
    """Bind 127.0.0.1:0 and return an ephemeral free TCP port != 8000."""
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
            if port != 8000:
                return port
    raise RuntimeError("Unable to allocate an ephemeral free port != 8000")


def create_isolated_env(
    temp_dir: Path,
    copy_db: bool = False,
    extra_env: dict[str, Any] | None = None,
) -> dict[str, str]:
    """
    Create an isolated data directory tree and environment mapping under `temp_dir`.

    Never touches `d:\\iNew\\data\\ak_news.db` for writes or `D:\\AK_News_Data`.
    When `copy_db=True`, performs a read-only SQLite `.backup()` snapshot.
    """
    root = Path(temp_dir).resolve()
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # Keep any interpreter that ignores ``-B`` from placing caches beside
    # first-party modules. The normal E2E commands still use ``-B`` and
    # ``PYTHONDONTWRITEBYTECODE``; this additional child-process guard gives
    # every isolated server/subprocess a disposable cache location.
    pycache_prefix = root / ".pycache"
    pycache_prefix.mkdir(parents=True, exist_ok=True)
    for sub in _DATA_SUBDIRS:
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    dst_db = data_dir / "ak_news.db"
    src_db = REPO_ROOT / "data" / "ak_news.db"
    if copy_db and src_db.is_file():
        src_conn = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(pycache_prefix),
            "PYTHONUTF8": "1",
            "DATA_ROOT_PATH": str(data_dir),
            "DATABASE_URL": f"sqlite:///{dst_db.as_posix()}",
            "LICENSE_ENFORCE": "false",
            "HOST": "127.0.0.1",
            "APP_ENV": "test",
            "DEBUG": "false",
            "COOKIE_SECURE": "false",
            "INEW_NO_BROWSER": "1",
            "INEW_NO_TRAY": "1",
        }
    )

    if extra_env:
        for key, val in extra_env.items():
            if val is None:
                env.pop(key, None)
            else:
                env[str(key)] = str(val)

    return env


def copy_sample_photos(dest_dir: Path, count: int = 3) -> list[Path]:
    """
    Copy up to `count` real image files into `dest_dir`.

    Prefers `.jpg` files in `SAMPLE_PHOTO_DIR`, falling back to scanning
    `REPO_ROOT / "data" / "raw_media"` for `.jpg`/`.jpeg`/`.png` files > 10KB.
    """
    if count <= 0:
        return []

    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    candidates: list[Path] = []
    seen_resolved: set[Path] = set()

    if SAMPLE_PHOTO_DIR.is_dir():
        for p in sorted(SAMPLE_PHOTO_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg") and p.stat().st_size > 0:
                rp = p.resolve()
                if rp not in seen_resolved:
                    seen_resolved.add(rp)
                    candidates.append(p)

    if len(candidates) < count:
        raw_media_root = REPO_ROOT / "data" / "raw_media"
        if raw_media_root.is_dir():
            for p in sorted(raw_media_root.rglob("*")):
                if (
                    p.is_file()
                    and p.suffix.lower() in (".jpg", ".jpeg", ".png")
                    and p.stat().st_size > 10 * 1024
                ):
                    rp = p.resolve()
                    if rp not in seen_resolved:
                        seen_resolved.add(rp)
                        candidates.append(p)
                if len(candidates) >= count:
                    break

    if not candidates:
        raise FileNotFoundError(
            f"No real sample photos found in {SAMPLE_PHOTO_DIR} or {REPO_ROOT / 'data' / 'raw_media'}"
        )

    copied: list[Path] = []
    for idx, src in enumerate(candidates[:count]):
        target = dest / src.name
        if target.exists():
            target = dest / f"{idx}_{src.name}"
        shutil.copy2(src, target)
        copied.append(target)
    return copied


def run_isolated_python(
    snippet: str,
    temp_dir: Path,
    copy_db: bool = False,
    extra_env: dict[str, Any] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess:
    """Execute a Python snippet inside an isolated workspace with `-B`."""
    root = Path(temp_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    env = create_isolated_env(root, copy_db=copy_db, extra_env=extra_env)
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    result = subprocess.run(
        [str(VENV_PYTHON), "-B", "-c", snippet],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )
    _record_isolated_media_hygiene(Path(env["DATA_ROOT_PATH"]))
    return result


def run_isolated_json(
    snippet: str,
    temp_dir: Path,
    copy_db: bool = False,
    extra_env: dict[str, Any] | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    """Run an isolated Python snippet and parse the last non-empty JSON line from stdout."""
    proc = run_isolated_python(
        snippet=snippet,
        temp_dir=temp_dir,
        copy_db=copy_db,
        extra_env=extra_env,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Isolated Python exited with code {proc.returncode}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(
            f"Isolated Python produced no JSON output on stdout.\nSTDERR:\n{proc.stderr}"
        )
    last_line = lines[-1]
    try:
        parsed = json.loads(last_line)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"Failed to parse JSON from last stdout line: {last_line!r}\n"
            f"Error: {exc}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        ) from exc
    if not isinstance(parsed, dict):
        raise AssertionError(f"Expected JSON object dict, got {type(parsed).__name__}: {parsed!r}")
    return parsed


class IsolatedServer:
    """Context manager launching an isolated iNew server on an ephemeral port (!= 8000)."""

    def __init__(
        self,
        temp_dir: Path | None = None,
        copy_db: bool = False,
        entrypoint: str = "uvicorn",
        extra_env: dict[str, Any] | None = None,
        startup_timeout: float = 30.0,
    ):
        self._temp_dir_obj: Optional[tempfile.TemporaryDirectory] = None
        if temp_dir is None:
            self._temp_dir_obj = tempfile.TemporaryDirectory(prefix="inew_e2e_srv_")
            self.temp_dir = Path(self._temp_dir_obj.name).resolve()
            self._owns_temp_dir = True
        else:
            self.temp_dir = Path(temp_dir).resolve()
            self.temp_dir.mkdir(parents=True, exist_ok=True)
            self._owns_temp_dir = False

        self.copy_db = copy_db
        self.entrypoint = entrypoint
        self.extra_env = dict(extra_env or {})
        self.startup_timeout = float(startup_timeout)
        self.port = find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.data_dir = self.temp_dir / "data"
        self.db_path = self.data_dir / "ak_news.db"
        self.stdout_log = self.temp_dir / "server_stdout.log"
        self.stderr_log = self.temp_dir / "server_stderr.log"
        self.proc: Optional[subprocess.Popen] = None
        self._stdout_fh = None
        self._stderr_fh = None

    def _read_log_tails(self, max_chars: int = 4000) -> tuple[str, str]:
        out_txt = ""
        err_txt = ""
        if self.stdout_log.is_file():
            out_txt = self.stdout_log.read_text(encoding="utf-8", errors="replace")[-max_chars:]
        if self.stderr_log.is_file():
            err_txt = self.stderr_log.read_text(encoding="utf-8", errors="replace")[-max_chars:]
        return out_txt, err_txt

    def start(self) -> "IsolatedServer":
        if self.proc is not None and self.proc.poll() is None:
            return self

        merged_extra = dict(self.extra_env)
        merged_extra.setdefault("PORT", str(self.port))
        merged_extra.setdefault("PUBLIC_BASE_URL", self.base_url)

        if self.entrypoint == "uvicorn":
            cmd = [
                str(VENV_PYTHON),
                "-B",
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ]
        elif self.entrypoint == "main":
            cmd = [str(VENV_PYTHON), "-B", str(REPO_ROOT / "main.py")]
            merged_extra.update(
                {
                    "INEW_PORT": str(self.port),
                    "INEW_BOUND_HOST": "127.0.0.1",
                    "INEW_DATA_DIR": str(self.data_dir),
                    "INEW_NO_BROWSER": "1",
                    "INEW_NO_TRAY": "1",
                    "PORT": str(self.port),
                }
            )
        else:
            raise ValueError(f"Unsupported entrypoint {self.entrypoint!r}; expected 'uvicorn' or 'main'")

        env = create_isolated_env(self.temp_dir, copy_db=self.copy_db, extra_env=merged_extra)

        self._stdout_fh = open(self.stdout_log, "w", encoding="utf-8", errors="replace")
        self._stderr_fh = open(self.stderr_log, "w", encoding="utf-8", errors="replace")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(self.temp_dir),
                env=env,
                stdout=self._stdout_fh,
                stderr=self._stderr_fh,
                creationflags=creationflags,
            )

            deadline = time.monotonic() + self.startup_timeout
            last_err = ""
            with httpx.Client(timeout=2.0, trust_env=False) as probe:
                while time.monotonic() < deadline:
                    rc = self.proc.poll()
                    if rc is not None:
                        self._close_logs()
                        out_tail, err_tail = self._read_log_tails()
                        raise RuntimeError(
                            f"Server exited early with code {rc} (entrypoint={self.entrypoint}, port={self.port})\n"
                            f"STDOUT:\n{out_tail}\nSTDERR:\n{err_tail}"
                        )
                    try:
                        resp = probe.get(f"{self.base_url}/health/ready")
                        if resp.status_code == 200:
                            return self
                        last_err = f"HTTP {resp.status_code}"
                    except Exception as exc:
                        last_err = repr(exc)
                    time.sleep(0.2)

            self._terminate_process()
            self._close_logs()
            out_tail, err_tail = self._read_log_tails()
            raise RuntimeError(
                f"Server failed to become ready within {self.startup_timeout}s at {self.base_url}/health/ready "
                f"(last_err={last_err})\nSTDOUT:\n{out_tail}\nSTDERR:\n{err_tail}"
            )
        except Exception:
            self.stop()
            raise

    def _terminate_process(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            if sys.platform == "win32":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
            if self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
                except Exception:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
                    except Exception:
                        pass
            else:
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    pass

    def _close_logs(self) -> None:
        for attr in ("_stdout_fh", "_stderr_fh"):
            fh = getattr(self, attr, None)
            if fh is not None:
                try:
                    fh.flush()
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def stop(self) -> None:
        try:
            self._terminate_process()
        finally:
            self._close_logs()
            _record_isolated_media_hygiene(self.data_dir)
            if self._owns_temp_dir and self._temp_dir_obj is not None:
                # Windows may hold SQLite WAL -shm handles briefly after process exit
                deadline = time.monotonic() + 3.0
                while self.temp_dir.exists():
                    try:
                        self._temp_dir_obj.cleanup()
                    except Exception:
                        shutil.rmtree(self.temp_dir, ignore_errors=True)
                    if not self.temp_dir.exists() or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                self._temp_dir_obj = None

    def __enter__(self) -> "IsolatedServer":
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    def client(self, follow_redirects: bool = False, timeout: float = 30.0) -> httpx.Client:
        """Create an `httpx.Client` bound to this isolated server."""
        return httpx.Client(
            base_url=self.base_url,
            follow_redirects=follow_redirects,
            timeout=timeout,
            trust_env=False,
        )

    def login_admin(
        self,
        client: httpx.Client | None = None,
        username: str = "admin",
        password: str = "admin123456",
    ) -> httpx.Client:
        """Authenticate as admin via `/auth/login` and verify `inew_session` cookie is set."""
        owns_client = client is None
        http = client if client is not None else self.client()
        try:
            resp = http.post("/auth/login", data={"username": username, "password": password})
            has_cookie = "inew_session" in http.cookies or "inew_session" in resp.cookies
            if resp.status_code not in (200, 302, 303) or not has_cookie:
                raise AssertionError(
                    f"Admin login failed (status={resp.status_code}, "
                    f"cookies={dict(http.cookies)}, body={resp.text[:300]!r})"
                )
            return http
        except Exception:
            if owns_client:
                http.close()
            raise


def ffprobe_inspect(path: Path) -> dict[str, Any]:
    """Run bundled `ffprobe` on `path` and return parsed format + streams JSON."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Media file does not exist: {target}")
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [
            str(FFPROBE_BIN),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(target),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"ffprobe failed on {target} (rc={proc.returncode}): {proc.stderr}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"ffprobe returned invalid JSON for {target}: {exc}") from exc
    return data


def _detect_audio_volume(path: Path) -> tuple[float, float]:
    """Run ffmpeg volumedetect filter and return (mean_volume_db, max_volume_db)."""
    null_sink = "NUL" if os.name == "nt" else "/dev/null"
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.run(
        [
            str(FFMPEG_BIN),
            "-hide_banner",
            "-i",
            str(path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            null_sink,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"ffmpeg volumedetect failed on {path} (rc={proc.returncode}): {proc.stderr}"
        )
    mean_m = _VOLUME_MEAN_RE.search(proc.stderr)
    max_m = _VOLUME_MAX_RE.search(proc.stderr)
    if not mean_m:
        raise AssertionError(f"volumedetect did not report mean_volume for {path}:\n{proc.stderr}")
    mean_db = float(mean_m.group(1))
    max_db = float(max_m.group(1)) if max_m else float("-inf")
    return mean_db, max_db


def assert_valid_image(path: Path, min_bytes: int = 100) -> tuple[int, int]:
    """Verify image exists, meets `min_bytes`, passes `PIL.Image.verify()`, and return (w, h)."""
    target = Path(path)
    if not target.is_file():
        raise AssertionError(f"Image file does not exist: {target}")
    size = target.stat().st_size
    if size < min_bytes:
        raise AssertionError(f"Image file too small ({size} < {min_bytes} bytes): {target}")

    with Image.open(target) as img:
        img.verify()
    with Image.open(target) as img:
        width, height = img.size
    if width <= 0 or height <= 0:
        raise AssertionError(f"Invalid image dimensions {width}x{height} for {target}")
    return int(width), int(height)


def assert_valid_audio(
    path: Path,
    min_duration: float = 0.2,
    check_non_silent: bool = True,
) -> dict[str, Any]:
    """Verify audio stream via `ffprobe`, minimum duration, and optional non-silence via `volumedetect`."""
    target = Path(path)
    if not target.is_file() or target.stat().st_size <= 0:
        raise AssertionError(f"Audio file missing or empty: {target}")

    info = ffprobe_inspect(target)
    streams = info.get("streams", [])
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise AssertionError(f"No audio stream found in {target}: {info}")

    fmt = info.get("format", {})
    raw_dur = fmt.get("duration") or audio_streams[0].get("duration") or 0
    duration = float(raw_dur)
    if duration < min_duration:
        raise AssertionError(f"Audio duration {duration:.3f}s < {min_duration:.3f}s for {target}")

    mean_db: Optional[float] = None
    max_db: Optional[float] = None
    if check_non_silent:
        mean_db, max_db = _detect_audio_volume(target)
        if not (mean_db > -75.0):
            raise AssertionError(
                f"Audio appears silent (mean_volume={mean_db} dB <= -75.0 dB) for {target}"
            )

    return {
        "duration": duration,
        "mean_volume": mean_db,
        "max_volume": max_db,
        "streams": streams,
        "format": fmt,
    }


def assert_valid_video(
    path: Path,
    require_audio: bool = True,
    min_duration: float = 0.3,
    check_non_silent: bool = True,
) -> dict[str, Any]:
    """Verify video stream, dimensions, duration, and optional non-silent audio track."""
    target = Path(path)
    if not target.is_file() or target.stat().st_size <= 0:
        raise AssertionError(f"Video file missing or empty: {target}")

    info = ffprobe_inspect(target)
    streams = info.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        raise AssertionError(f"No video stream found in {target}: {info}")

    width = int(video_streams[0].get("width") or 0)
    height = int(video_streams[0].get("height") or 0)
    if width <= 0 or height <= 0:
        raise AssertionError(f"Invalid video resolution {width}x{height} in {target}")

    fmt = info.get("format", {})
    raw_dur = fmt.get("duration") or video_streams[0].get("duration") or 0
    duration = float(raw_dur)
    if duration < min_duration:
        raise AssertionError(f"Video duration {duration:.3f}s < {min_duration:.3f}s for {target}")

    has_audio = len(audio_streams) > 0
    if require_audio and not has_audio:
        raise AssertionError(f"Expected audio stream in video {target}, found none")

    mean_db: Optional[float] = None
    max_db: Optional[float] = None
    if has_audio and check_non_silent:
        mean_db, max_db = _detect_audio_volume(target)
        if not (mean_db > -75.0):
            raise AssertionError(
                f"Video audio track appears silent (mean_volume={mean_db} dB <= -75.0 dB) for {target}"
            )

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "has_audio": has_audio,
        "mean_volume": mean_db,
        "max_volume": max_db,
        "streams": streams,
        "format": fmt,
    }


def assert_valid_srt(path: Path) -> str:
    """Verify `.srt` file exists, is non-empty UTF-8, and contains valid timestamp + text cues."""
    target = Path(path)
    if not target.is_file() or target.stat().st_size <= 0:
        raise AssertionError(f"SRT file missing or empty: {target}")

    content = target.read_text(encoding="utf-8-sig")
    lines = content.splitlines()
    cue_count = 0
    for idx, line in enumerate(lines):
        if _SRT_TIMESTAMP_RE.match(line.strip()):
            # Confirm at least one non-empty subtitle line follows before a blank line
            for sub_line in lines[idx + 1 :]:
                stripped = sub_line.strip()
                if not stripped:
                    break
                cue_count += 1
                break

    if cue_count == 0:
        raise AssertionError(f"SRT file contains no valid timestamp+text cues: {target}\n{content[:300]}")
    return content


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def scan_cleanroom_symmetry(
    src_dir: Path | None = None,
    mirror_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Compare SHA-256 hashes between `src_dir` (default `app/`) and `mirror_dir` (default `source/app/`).

    Returns dict with keys: `missing`, `extra`, `mismatched`, `total_checked`.
    """
    src_root = Path(src_dir) if src_dir is not None else (REPO_ROOT / "app")
    mir_root = Path(mirror_dir) if mirror_dir is not None else (REPO_ROOT / "source" / "app")

    def _collect(root: Path) -> dict[str, str]:
        if not root.is_dir():
            return {}
        mapping: dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fname in filenames:
                if fname.endswith(".pyc"):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                mapping[rel] = _sha256_file(full)
        return mapping

    src_map = _collect(src_root)
    mir_map = _collect(mir_root)

    missing = sorted(rel for rel in src_map if rel not in mir_map)
    extra = sorted(rel for rel in mir_map if rel not in src_map)
    mismatched = sorted(rel for rel in src_map if rel in mir_map and src_map[rel] != mir_map[rel])

    return {
        "missing": missing,
        "extra": extra,
        "mismatched": mismatched,
        "total_checked": len(src_map),
    }


def find_forbidden_pyc(root: Path = REPO_ROOT) -> list[Path]:
    """Find bytecode in first-party source roots and at the project root.

    A repository checkout may contain vendored Python packages and generated
    output trees. Those are not first-party source and should not make this
    clean-room gate fail. A small temporary tree with an ``app`` directory is
    still supported for focused tests of this helper.
    """
    scan_root = Path(root).resolve()
    found: set[Path] = set()
    for relative in _FIRST_PARTY_CODE_ROOTS:
        code_root = scan_root / Path(relative)
        if code_root.is_dir():
            found.update(path.resolve() for path in code_root.rglob("*.pyc"))

    # Root-level modules and their interpreter cache are first-party too.
    found.update(path.resolve() for path in scan_root.glob("*.pyc"))
    root_cache = scan_root / "__pycache__"
    if root_cache.is_dir():
        found.update(path.resolve() for path in root_cache.rglob("*.pyc"))
    return sorted(found)


def purge_first_party_bytecode(root: Path = REPO_ROOT) -> list[Path]:
    """Remove pre-existing first-party bytecode before an E2E run.

    Only ``*.pyc`` files below the declared first-party roots (and the
    project-root cache) are removed. The end-of-run ``find_forbidden_pyc``
    check remains unchanged, so bytecode created during this run is still a
    clean-room failure.
    """
    scan_root = Path(root).resolve()
    removed: set[Path] = set()

    def purge_cache(cache_dir: Path) -> None:
        if not cache_dir.is_dir():
            return
        for pyc in cache_dir.rglob("*.pyc"):
            resolved = pyc.resolve()
            pyc.unlink(missing_ok=True)
            removed.add(resolved)
        # Do not delete unrelated files from a cache directory. Remove only
        # directories made empty by deleting their bytecode files.
        for directory in sorted(cache_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if directory.is_dir():
                try:
                    directory.rmdir()
                except OSError:
                    pass
        try:
            cache_dir.rmdir()
        except OSError:
            pass

    for relative in _FIRST_PARTY_CODE_ROOTS:
        code_root = scan_root / Path(relative)
        if not code_root.is_dir():
            continue
        for cache_dir in sorted(code_root.rglob("__pycache__"), key=lambda p: len(p.parts), reverse=True):
            purge_cache(cache_dir)
        for pyc in code_root.rglob("*.pyc"):
            resolved = pyc.resolve()
            pyc.unlink(missing_ok=True)
            removed.add(resolved)

    root_cache = scan_root / "__pycache__"
    purge_cache(root_cache)
    for pyc in scan_root.glob("*.pyc"):
        resolved = pyc.resolve()
        pyc.unlink(missing_ok=True)
        removed.add(resolved)
    return sorted(removed)


def find_forbidden_media(data_root: Path) -> list[Path]:
    """Find mock/dummy-named or empty media in one isolated app data root."""
    root = Path(data_root)
    if not root.is_dir():
        return []
    bad: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        lower_name = path.name.lower()
        if any(token in lower_name for token in _FORBIDDEN_MEDIA_TOKENS):
            bad.append(path)
        elif path.suffix.lower() in _MEDIA_FILE_EXTENSIONS and path.stat().st_size == 0:
            bad.append(path)
    return sorted(bad)


def _record_isolated_media_hygiene(data_root: Path) -> None:
    """Record hygiene findings before an isolated test data root is removed."""
    _ISOLATED_MEDIA_HYGIENE_FAILURES.update(
        str(path) for path in find_forbidden_media(data_root)
    )


def isolated_media_hygiene_failures() -> list[str]:
    """Return artifacts found in isolated data roots during this E2E run."""
    return sorted(_ISOLATED_MEDIA_HYGIENE_FAILURES)
