"""Base TTS interface, stdlib WAV writer, and common presets."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Dict, Any, List
import wave
import numpy as np


class BaseVieNeuTTS(ABC):
    sample_rate: int = 24000

    def __init__(self, assets_dir: Optional[str] = None, **kwargs):
        self.assets_dir = Path(assets_dir) if assets_dir else Path(__file__).resolve().parent / "assets"
        self._preset_voices: Dict[str, Any] = {}

    @abstractmethod
    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        pass

    def infer(self, text: str, voice: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        return self.synthesize(text=text, voice_key=voice, speed=speed, **kwargs)

    def list_preset_voices(self) -> List[str]:
        return list(self._preset_voices.keys())

    def close(self) -> None:
        return None

    def save_wav(self, wav: np.ndarray, path: str, sr: Optional[int] = None) -> Path:
        arr = np.asarray(wav, dtype=np.float32)
        if arr.size == 0:
            raise ValueError("Cannot save empty audio array")
        if arr.ndim > 1:
            arr = arr.reshape(-1) if 1 in arr.shape else arr.mean(axis=0)
        sample_rate = int(sr or getattr(self, "sample_rate", 24000) or 24000)
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import soundfile as sf  # type: ignore
            sf.write(str(out_path), arr, sample_rate)
            return out_path
        except ImportError:
            pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
            with wave.open(str(out_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm.tobytes())
            return out_path

    def save(self, wav: np.ndarray, path: str, sr: Optional[int] = None) -> Path:
        return self.save_wav(wav, path, sr=sr)
