"""Turbo ONNX / GGUF Runtime TTS Engine."""

import numpy as np
from .base import BaseVieNeuTTS


class TurboVieNeuTTS(BaseVieNeuTTS):
    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0, **kwargs) -> np.ndarray:
        raise RuntimeError("VieNeu legacy turbo runtime requires llama_cpp/neucodec, which are not installed.")


class TurboGPUVieNeuTTS(TurboVieNeuTTS):
    pass
