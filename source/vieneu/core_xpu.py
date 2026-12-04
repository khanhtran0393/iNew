"""Intel XPU / GPU Hardware Acceleration Backend."""

import numpy as np
from .base import BaseVieNeuTTS


class XPUVieNeuTTS(BaseVieNeuTTS):
    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        raise RuntimeError("VieNeu Intel XPU runtime requires PyTorch XPU, which is not installed.")
