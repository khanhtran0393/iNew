"""V3 Turbo Neural TTS Model Implementation."""

from pathlib import Path
from typing import Any, Dict, List, Optional
import numpy as np

from .base import BaseVieNeuTTS
from ._v3_turbo_engine.onnx_runtime_lite import OnnxV3LiteEngine


class V3TurboVieNeuTTS(BaseVieNeuTTS):
    sample_rate: int = 48000

    def __init__(
        self,
        assets_dir: Optional[str] = None,
        precision: str = "fp32",
        local_files_only: bool = True,
        **kwargs: Any,
    ):
        super().__init__(assets_dir=assets_dir, **kwargs)
        self.precision = (precision or "fp32").strip().lower()
        self.engine = OnnxV3LiteEngine(
            assets_dir=self.assets_dir,
            precision=self.precision,
            local_files_only=local_files_only,
        )
        self.sample_rate = self.engine.sample_rate
        self._preset_voices = dict(self.engine.presets)

    def weights_available(self) -> bool:
        return self.engine.weights_available()

    def list_preset_voices(self) -> List[str]:
        return self.engine.list_presets()

    def get_preset(self, voice_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self.engine.get_preset(voice_key)

    def encode_reference(self, audio_path: str | Path) -> np.ndarray:
        return self.engine.encode_speaker(audio_path)

    def decode_codes(self, codes: np.ndarray) -> np.ndarray:
        return self.engine.decode_codes(codes)

    def synthesize(
        self,
        text: str,
        voice_key: str = "",
        speed: float = 1.0,
        ref_audio: Optional[str | Path] = None,
        **kwargs: Any,
    ) -> np.ndarray:
        return self.engine.synthesize(
            text=text,
            voice_key=voice_key,
            speed=speed,
            ref_audio=ref_audio,
            **kwargs,
        )

    def close(self) -> None:
        self.engine.close()
