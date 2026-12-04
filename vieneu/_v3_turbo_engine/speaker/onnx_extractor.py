"""ONNX Speaker Embedding Extractor (CAM++ / ECAPA-TDNN)."""

from pathlib import Path
from typing import Optional
import numpy as np
from .audio_utils import load_audio_pcm
from .fbank import extract_speaker_fbank


class OnnxSpeakerEncoder:
    def __init__(self, model_path: str | Path):
        import onnxruntime as ort
        self.model_path = Path(model_path)
        if not self.model_path.is_file():
            raise FileNotFoundError(f"Speaker encoder ONNX not found: {self.model_path}")
        self.session = ort.InferenceSession(str(self.model_path), providers=["CPUExecutionProvider"])
        self._input_name = self.session.get_inputs()[0].name

    def extract_from_array(self, wav: np.ndarray, sr: int = 16000) -> np.ndarray:
        fbank = extract_speaker_fbank(wav, sr=sr, num_mel_bins=80)
        inp = fbank[None, :, :].astype(np.float32)
        out = self.session.run(None, {self._input_name: inp})[0]
        emb = np.asarray(out[0], dtype=np.float32)
        norm = float(np.linalg.norm(emb))
        return emb / norm if norm > 1e-8 else emb

    def extract_from_file(self, audio_path: str | Path) -> np.ndarray:
        wav, sr = load_audio_pcm(audio_path, target_sr=16000, channels=1)
        return self.extract_from_array(wav, sr=sr)


SpeakerEmbeddingExtractor = OnnxSpeakerEncoder
