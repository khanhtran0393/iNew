"""V3 Nano Lightweight Neural TTS Model Implementation."""

from typing import Optional
import numpy as np
from .base import BaseVieNeuTTS


class V3NanoVieNeuTTS(BaseVieNeuTTS):
    sample_rate: int = 24000

    def __init__(self, assets_dir: Optional[str] = None, **kwargs):
        super().__init__(assets_dir=assets_dir, **kwargs)

    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        raise RuntimeError("VieNeu V3-Nano weights/runtime (pnnbao-ump/VieNeu-TTS-v3-Nano) are not installed on this machine.")
