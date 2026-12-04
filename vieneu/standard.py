"""Standard PyTorch TTS Engine."""

import numpy as np
from .base import BaseVieNeuTTS


class VieNeuTTS(BaseVieNeuTTS):
    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        raise RuntimeError("VieNeu standard PyTorch runtime requires torch/transformers, which are not installed.")
