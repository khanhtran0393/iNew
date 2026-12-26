import os
import sys
import asyncio
import subprocess
import json
import threading
from pathlib import Path
from typing import Optional, List, Any, Tuple

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "ffprobe")
_FFMPEG_SLOTS = threading.BoundedSemaphore(2)


def _uses_render_slot(cmd):
    return (bool(cmd) and Path(str(cmd[0])).stem.lower() == "ffmpeg"
            and not any(option in cmd for option in ('-version', '-h', '-help', '-formats', '-codecs', '-encoders', '-decoders')))

# Check if bundled ffmpeg exists
_possible_ffmpeg = [
    Path(__file__).resolve().parent.parent.parent / "ffmpeg" / "ffmpeg.exe",
    Path(sys.executable).parent / "ffmpeg.exe",
    Path(__file__).resolve().parent.parent.parent / "bin" / "ffmpeg.exe",
    Path(__file__).resolve().parent.parent.parent / "ffmpeg.exe",
]
for p in _possible_ffmpeg:
    if p.exists():
        FFMPEG_BIN = str(p)
        break

_possible_ffprobe = [
    Path(__file__).resolve().parent.parent.parent / "ffmpeg" / "ffprobe.exe",
    Path(sys.executable).parent / "ffprobe.exe",
    Path(__file__).resolve().parent.parent.parent / "bin" / "ffprobe.exe",
    Path(__file__).resolve().parent.parent.parent / "ffprobe.exe",
]
for p in _possible_ffprobe:
    if p.exists():
        FFPROBE_BIN = str(p)
        break


def blocked_message(tool: str, error: Exception) -> str:
    return (
        f"Máy không chạy được {tool} (công cụ âm thanh/video đi kèm iNew): {error}. "
        "Phần mềm diệt virus hoặc chính sách bảo mật của máy có thể đã chặn tệp này: "
        "hãy cho phép thư mục cài iNew rồi thử lại, hoặc cài lại iNew."
    )


def run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    """Safely execute command with hidden console window and standard encoding."""
    if sys.platform == "win32":
        flags = kwargs.get("creationflags", 0) | CREATE_NO_WINDOW
        kwargs["creationflags"] = flags

    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("timeout", 180)

    acquired = False
    try:
        if _uses_render_slot(cmd):
            _FFMPEG_SLOTS.acquire()
            acquired = True
        return subprocess.run(cmd, **kwargs)
    except OSError as e:
        tool_name = Path(cmd[0]).name if cmd else "Công cụ"
        raise RuntimeError(blocked_message(tool_name, e)) from e
    finally:
        if acquired:
            _FFMPEG_SLOTS.release()


def probe_media(path: Any, timeout: float = 20.0) -> dict:
    """Read actual streams/duration; a failed probe must not look like zero seconds."""
    result = run([FFPROBE_BIN, "-v", "error", "-show_entries",
                  "format=duration:stream=codec_type,codec_name,duration,width,height",
                  "-of", "json", str(path)], timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"FFprobe không đọc được tệp {Path(path).name}: {result.stderr[-1200:]}")
    try:
        data = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"FFprobe trả về dữ liệu không hợp lệ cho {Path(path).name}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"FFprobe trả về dữ liệu không hợp lệ cho {Path(path).name}")
    return data


async def run_process_async(cmd: List[str], timeout: Optional[float] = 300.0, **kwargs) -> Tuple[int, str, str]:
    acquired = False
    try:
        if _uses_render_slot(cmd):
            while not _FFMPEG_SLOTS.acquire(blocking=False):
                await asyncio.sleep(0.1)
            acquired = True
        return await _run_process_async_unlimited(cmd, timeout=timeout, **kwargs)
    finally:
        if acquired:
            _FFMPEG_SLOTS.release()


async def _run_process_async_unlimited(cmd: List[str], timeout: Optional[float] = 300.0, **kwargs) -> Tuple[int, str, str]:
    """Execute asynchronous subprocess with hidden console window and timeout guard."""
    flags = kwargs.pop("creationflags", 0)
    if sys.platform == "win32":
        flags |= CREATE_NO_WINDOW
    # This helper's return contract always captures both output streams.
    kwargs.pop("stdout", None)
    kwargs.pop("stderr", None)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
            **kwargs
        )
        try:
            if timeout and timeout > 0:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            else:
                stdout_bytes, stderr_bytes = await proc.communicate()
        except asyncio.TimeoutError:
            try:
                if sys.platform == "win32" and proc.returncode is None:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            tool_name = Path(cmd[0]).name if cmd else "Process"
            return -1, "", f"{tool_name} timed out after {timeout} seconds."
        except asyncio.CancelledError:
            try:
                if sys.platform == "win32" and proc.returncode is None:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        return proc.returncode, stdout, stderr
    except OSError as e:
        # Some hardened environments refuse CreateProcess from the asyncio
        # subprocess path while a plain subprocess.run still works, so retry
        # the same command synchronously before reporting the tool as blocked.
        try:
            fallback_kwargs = {
                **kwargs,
                "creationflags": flags,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "timeout": timeout if timeout and timeout > 0 else None,
            }
            from app.services.tasks import run_blocking
            completed = await run_blocking(subprocess.run, cmd, **fallback_kwargs)
            stdout = (completed.stdout or b"").decode("utf-8", errors="replace")
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace")
            return completed.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            tool_name = Path(cmd[0]).name if cmd else "Process"
            return -1, "", f"{tool_name} timed out after {timeout} seconds."
        except OSError:
            pass
        tool_name = Path(cmd[0]).name if cmd else "Công cụ"
        raise RuntimeError(blocked_message(tool_name, e)) from e
