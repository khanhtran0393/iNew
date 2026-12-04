"""Remote Cloud API TTS Client."""

import numpy as np
from .base import BaseVieNeuTTS


class RemoteVieNeuTTS(BaseVieNeuTTS):
    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        raise NotImplementedError("VieNeu remote TTS endpoint is not configured.")
