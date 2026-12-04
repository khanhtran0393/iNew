"""Audio loading utilities without PyTorch/soundfile dependencies."""

import shutil
import subprocess
import wave
from pathlib import Path
from typing import Tuple
import numpy as np


def _find_ffmpeg() -> str:
    root_ff = Path(__file__).resolve().parents[2] / "ffmpeg" / "ffmpeg.exe"
    if root_ff.is_file():
        return str(root_ff)
    return shutil.which("ffmpeg") or "ffmpeg"


def load_audio_pcm(path: str | Path, target_sr: int = 16000, channels: int = 1) -> Tuple[np.ndarray, int]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Audio file not found: {p}")

    if p.suffix.lower() == ".wav":
        try:
            with wave.open(str(p), "rb") as wf:
                sr = wf.getframerate()
                n_ch = wf.getnchannels()
                sw = wf.getsampwidth()
                raw = wf.readframes(wf.getnframes())
            if sw == 2 and sr == target_sr and n_ch == channels:
                arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                if channels > 1:
                    arr = arr.reshape(-1, channels).T
                return arr, target_sr
        except Exception:
            pass

    ffmpeg_bin = _find_ffmpeg()
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", str(p),
        "-f", "f32le",
        "-ac", str(channels),
        "-ar", str(target_sr),
        "pipe:1",
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30.0)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"Failed to decode audio {p} via ffmpeg: {res.stderr.decode('utf-8', 'ignore')[:200]}")
    arr = np.frombuffer(res.stdout, dtype=np.float32).copy()
    if channels > 1:
        frames = len(arr) // channels
        arr = arr[: frames * channels].reshape(frames, channels).T
    return arr, target_sr
