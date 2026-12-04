"""Model configuration for VieNeu V3 Turbo."""

import json
from pathlib import Path
from typing import Any, Dict, Optional


class VieNeuV3TurboConfig:
    def __init__(
        self,
        audio_sample_rate: int = 48000,
        hidden_size: int = 768,
        n_vq: int = 16,
        audio_vocab_size: int = 1024,
        text_vocab_size: int = 419,
        bos_token_id: int = 1,
        eos_token_id: int = 2,
        text_prompt_start_token_id: int = 3,
        text_prompt_end_token_id: int = 4,
        speech_generation_start_token_id: int = 5,
        speech_generation_end_token_id: int = 6,
        audio_ref_slot_token_id: int = 7,
        default_style_token_id: int = 16,
        speaker_embedding_dim: int = 192,
        **kwargs: Any,
    ):
        self.audio_sample_rate = int(kwargs.pop("sample_rate", audio_sample_rate))
        self.sample_rate = self.audio_sample_rate
        self.hidden_size = int(kwargs.pop("hidden_dim", hidden_size))
        self.hidden_dim = self.hidden_size
        self.n_vq = int(n_vq)
        self.audio_vocab_size = int(audio_vocab_size)
        self.text_vocab_size = int(text_vocab_size)
        self.bos_token_id = int(bos_token_id)
        self.eos_token_id = int(eos_token_id)
        self.text_prompt_start_token_id = int(text_prompt_start_token_id)
        self.text_prompt_end_token_id = int(text_prompt_end_token_id)
        self.speech_generation_start_token_id = int(speech_generation_start_token_id)
        self.speech_generation_end_token_id = int(speech_generation_end_token_id)
        self.audio_ref_slot_token_id = int(audio_ref_slot_token_id)
        self.default_style_token_id = int(default_style_token_id)
        self.speaker_embedding_dim = int(speaker_embedding_dim)
        self.style_labels: Dict[str, int] = dict(kwargs.get("style_labels") or {
            "tu_nhien": 16,
            "tin_tuc": 17,
            "doc_truyen": 18,
        })
        self.extra = kwargs

    @classmethod
    def from_json(cls, path: Path) -> "VieNeuV3TurboConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(**data)


V3TurboConfig = VieNeuV3TurboConfig
