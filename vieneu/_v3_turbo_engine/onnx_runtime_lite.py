"""Lightweight Torch-Free ONNX Runtime Engine for VieNeu V3 Turbo."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
import numpy as np

from .configuration_v3_turbo import VieNeuV3TurboConfig
from .hub_load_v3_turbo import resolve_moss_codec_paths, resolve_v3_turbo_paths
from .speaker import OnnxSpeakerEncoder


class OnnxV3LiteEngine:
    """Manages VieNeu-TTS-v3-Turbo ONNX weights, presets, speaker encoder, and MOSS codec."""

    def __init__(
        self,
        assets_dir: Optional[Path] = None,
        precision: str = "fp32",
        local_files_only: bool = True,
    ):
        self.assets_dir = Path(assets_dir) if assets_dir else Path(__file__).resolve().parents[1] / "assets"
        self.precision = (precision or "fp32").strip().lower()
        self.local_files_only = bool(local_files_only)

        self.v3_paths = resolve_v3_turbo_paths(precision=self.precision, local_files_only=self.local_files_only)
        self.codec_paths = resolve_moss_codec_paths(local_files_only=self.local_files_only)

        cfg_path = self.v3_paths.get("config")
        self.config = VieNeuV3TurboConfig.from_json(cfg_path) if cfg_path else VieNeuV3TurboConfig()
        self.sample_rate = self.config.audio_sample_rate

        self.presets: Dict[str, Dict[str, Any]] = {}
        self.aliases: Dict[str, str] = {}
        self.default_voice: str = "Hải Đăng"
        self._load_presets()

        self._speaker_encoder: Optional[OnnxSpeakerEncoder] = None
        self._codec_decode_sess = None
        self._codec_encode_sess = None

    def _load_presets(self) -> None:
        pfile = self.assets_dir / "voices_v3_turbo.json"
        if not pfile.is_file():
            return
        data = json.loads(pfile.read_text(encoding="utf-8"))
        self.default_voice = str(data.get("default_voice") or "Hải Đăng")
        presets = data.get("presets") or {}
        if isinstance(presets, dict):
            self.presets = presets
            for name, info in presets.items():
                self.aliases[name.lower()] = name
                for al in info.get("aliases") or []:
                    self.aliases[str(al).lower()] = name

    def weights_available(self) -> bool:
        return bool(self.v3_paths.get("onnx_dir") and self.codec_paths.get("decode_full"))

    def list_presets(self) -> List[str]:
        return list(self.presets.keys())

    def get_preset(self, name: Optional[str]) -> Optional[Dict[str, Any]]:
        if not self.presets:
            return None
        key = (name or self.default_voice).strip()
        if key in self.presets:
            return self.presets[key]
        canonical = self.aliases.get(key.lower())
        if canonical and canonical in self.presets:
            return self.presets[canonical]
        return None

    def encode_speaker(self, audio_path: str | Path) -> np.ndarray:
        spk_path = self.v3_paths.get("speaker_encoder")
        if not spk_path:
            raise FileNotFoundError("speaker_encoder.onnx not found in local VieNeu-TTS-v3-Turbo cache")
        if self._speaker_encoder is None:
            self._speaker_encoder = OnnxSpeakerEncoder(spk_path)
        return self._speaker_encoder.extract_from_file(audio_path)

    def decode_codes(self, codes: np.ndarray) -> np.ndarray:
        dec_path = self.codec_paths.get("decode_full")
        if not dec_path:
            raise FileNotFoundError("moss_audio_tokenizer_decode_full.onnx not found in local HF cache")
        if self._codec_decode_sess is None:
            import onnxruntime as ort
            self._codec_decode_sess = ort.InferenceSession(str(dec_path), providers=["CPUExecutionProvider"])
        arr = np.asarray(codes, dtype=np.int32)
        if arr.ndim == 2:
            arr = arr[None, :, :]
        lengths = np.array([arr.shape[1]], dtype=np.int32)
        wav, wav_lens = self._codec_decode_sess.run(None, {"audio_codes": arr, "audio_code_lengths": lengths})
        n = int(wav_lens[0])
        return np.asarray(wav[0, 0, :n], dtype=np.float32)

    def synthesize(
        self,
        text: str,
        voice_key: str = "",
        speed: float = 1.0,
        ref_audio: Optional[str | Path] = None,
        **kwargs: Any,
    ) -> np.ndarray:
        if not (text or "").strip():
            raise ValueError("Cannot synthesize empty text")
        if not self.weights_available():
            raise RuntimeError("VieNeu-TTS-v3-Turbo ONNX weights are not available in local HuggingFace cache")
        raise RuntimeError(
            "VieNeu-TTS-v3-Turbo ONNX autoregressive prompt layout is not finalized for standalone synthesis; "
            "caller should route through fallback Edge-TTS."
        )

    def close(self) -> None:
        self._speaker_encoder = None
        self._codec_decode_sess = None
        self._codec_encode_sess = None


OnnxSessionWrapper = OnnxV3LiteEngine
