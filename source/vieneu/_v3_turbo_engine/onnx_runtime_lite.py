"""Compatibility facade over pinned official VieNeu v3 Turbo CPU inference.

The existing V3 wrapper/Base API stays intact. Models are resolved through the
existing public HuggingFace cache resolver; no fallback provider is used here.
"""
import json
import math
from pathlib import Path
import tempfile
import threading
from typing import Any, Dict, List, Optional

import numpy as np

from .configuration_v3_turbo import VieNeuV3TurboConfig
from .hub_load_v3_turbo import resolve_moss_codec_paths, resolve_v3_turbo_paths


class OnnxV3LiteEngine:
    def __init__(self, assets_dir: Optional[Path] = None, precision: str = "fp32",
                 local_files_only: bool = True):
        self.assets_dir = Path(assets_dir) if assets_dir else Path(__file__).resolve().parents[1] / "assets"
        self.precision = (precision or "fp32").strip().lower()
        if self.precision not in {"fp32", "int8"}:
            raise ValueError("VieNeu CPU precision must be fp32 or int8")
        self.local_files_only = bool(local_files_only)
        self.v3_paths = resolve_v3_turbo_paths(precision=self.precision, local_files_only=self.local_files_only)
        self.codec_paths = resolve_moss_codec_paths(local_files_only=self.local_files_only)
        # Keep the requested precision: never silently substitute the other graph.
        root = self.v3_paths.get("root")
        if root:
            selected = Path(root) / ("onnx_int8" if self.precision == "int8" else "onnx_update")
            self.v3_paths.update({"onnx_dir": selected, "config": selected / "config.json", "tokenizer": selected / "tokenizer.json"})
        cfg = self.v3_paths.get("config")
        self.config = VieNeuV3TurboConfig.from_json(cfg) if cfg and Path(cfg).is_file() else VieNeuV3TurboConfig()
        self.sample_rate = self.config.audio_sample_rate
        self.presets: Dict[str, Dict[str, Any]] = {}
        self.aliases: Dict[str, str] = {}
        self.default_voice = "Hải Đăng"
        preset_file = self.assets_dir / "voices_v3_turbo.json"
        if preset_file.is_file():
            data = json.loads(preset_file.read_text(encoding="utf-8"))
            self.default_voice = str(data.get("default_voice") or self.default_voice)
            self.presets = data.get("presets") or {}
            for name, info in self.presets.items():
                self.aliases[name.lower()] = name
                for alias in info.get("aliases") or []:
                    self.aliases[str(alias).lower()] = name
        self._backend = None
        self._lock = threading.RLock()

    def weights_available(self) -> bool:
        graph_dir, codec_dir = self.v3_paths.get("onnx_dir"), self.codec_paths.get("root")
        if not graph_dir or not codec_dir or not self.presets:
            return False
        graphs = ("vieneu_prefill.onnx", "vieneu_decode_step.onnx", "vieneu_acoustic_cached.onnx",
                  "vieneu_backbone_shared.data", "vieneu_v3_heads.npz", "config.json", "tokenizer.json")
        codecs = ("moss_audio_tokenizer_decode_full.onnx", "moss_audio_tokenizer_decode_shared.data",
                  "moss_audio_tokenizer_decode_step.onnx", "codec_browser_onnx_meta.json",
                  "moss_audio_tokenizer_encode.onnx", "moss_audio_tokenizer_encode.data")
        return all((Path(folder) / name).is_file() and (Path(folder) / name).stat().st_size > 0
                   for folder, names in ((graph_dir, graphs), (codec_dir, codecs)) for name in names)

    def _ensure_backend(self):
        with self._lock:
            if self._backend is None:
                if not self.weights_available():
                    raise RuntimeError("The selected VieNeu CPU graph set and MOSS codec are incomplete in the local public model cache")
                from vieneu._vendor_v3.v3turbo import V3TurboVieNeuTTS
                self._backend = V3TurboVieNeuTTS(backbone_repo=str(self.v3_paths["root"]),
                    onnx_dir=str(self.v3_paths["onnx_dir"]), codec_dir=str(self.codec_paths["root"]),
                    precision=self.precision, backend="onnx", device="cpu")
            return self._backend

    def list_presets(self) -> List[str]:
        return list(self.presets)

    def get_preset(self, name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        key = (name or self.default_voice).strip()
        return self.presets.get(key) or self.presets.get(self.aliases.get(key.lower(), ""))

    def encode_speaker(self, audio_path) -> np.ndarray:
        with self._lock:
            return self._ensure_backend().engine._ensure_speaker_encoder().extract_from_file(str(audio_path))

    def decode_codes(self, codes: np.ndarray) -> np.ndarray:
        values = np.asarray(codes)
        if values.ndim == 3 and values.shape[0] == 1:
            values = values[0]
        if values.ndim != 2:
            raise ValueError("VieNeu codec codes must have shape (frames, codebooks)")
        with self._lock:
            return self._ensure_backend().engine._decode_codes(values)

    def _apply_speed(self, waveform: np.ndarray, speed: float) -> np.ndarray:
        if math.isclose(speed, 1.0):
            return waveform
        import soundfile as sf
        from app.services import proc
        factors = []
        remaining = speed
        while remaining > 2.0:
            factors.append(2.0)
            remaining /= 2.0
        while remaining < .5:
            factors.append(.5)
            remaining /= .5
        factors.append(remaining)
        with tempfile.TemporaryDirectory(prefix="inew_vieneu_atempo_") as temp:
            source, target = Path(temp) / "original.wav", Path(temp) / "stretched.wav"
            sf.write(str(source), waveform, self.sample_rate, subtype="FLOAT")
            result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-i", str(source), "-filter:a",
                ",".join(f"atempo={value:.10g}" for value in factors), "-c:a", "pcm_f32le", "-ar",
                str(self.sample_rate), str(target)], timeout=120)
            if result.returncode or not target.is_file():
                raise RuntimeError("FFmpeg could not apply the requested VieNeu speaking speed: " + result.stderr[-1000:])
            audio, sample_rate = sf.read(str(target), dtype="float32")
            if sample_rate != self.sample_rate or np.asarray(audio).ndim != 1:
                raise RuntimeError("FFmpeg returned an invalid VieNeu waveform format")
            return np.asarray(audio, dtype=np.float32)

    def synthesize(self, text: str, voice_key: str = "", speed: float = 1.0,
                   ref_audio=None, **kwargs: Any) -> np.ndarray:
        if not (text or "").strip():
            raise ValueError("Cannot synthesize empty text")
        speed = float(speed)
        if not math.isfinite(speed) or speed <= 0:
            raise ValueError("VieNeu speaking speed must be finite and positive")
        with self._lock:
            backend = self._ensure_backend()
            voice = None
            if ref_audio is None:
                from vieneu._vendor_v3._helpers.core_utils import strip_encoder_pad_frame
                preset = self.get_preset(voice_key)
                if not preset or preset.get("speaker_emb") is None:
                    raise ValueError("The selected VieNeu preset voice has no speaker embedding")
                voice = {**preset, "speaker_emb": np.asarray(preset["speaker_emb"], dtype=np.float32),
                         "codes": strip_encoder_pad_frame(np.asarray(preset["codes"], dtype=np.int64)) if preset.get("codes") is not None else None}
            waveform = np.asarray(backend.infer(text, voice=voice, ref_audio=ref_audio, **kwargs), dtype=np.float32).reshape(-1)
            if waveform.size == 0 or not np.isfinite(waveform).all():
                raise RuntimeError("VieNeu returned an empty or non-finite waveform")
            return self._apply_speed(waveform, speed)

    def close(self) -> None:
        with self._lock:
            if self._backend is not None:
                self._backend.close()
                self._backend = None


OnnxSessionWrapper = OnnxV3LiteEngine
