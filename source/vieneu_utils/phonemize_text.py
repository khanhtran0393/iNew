"""Vietnamese Phonemizer with emotion tags, normalization, and chunking."""

import re
from typing import List, Optional, Tuple
from .core_utils import split_text_into_chunks, split_text_into_chunks_with_gaps

_EMOTION_TAG_TO_K = {
    "vui": "<|emotion_happy|>",
    "buồn": "<|emotion_sad|>",
    "giận": "<|emotion_angry|>",
    "ngạc nhiên": "<|emotion_surprised|>",
}

_BRACKET_CUES = {
    "[cười]": "<|emotion_1|>",
    "[thở dài]": "<|emotion_2|>",
    "[hắng giọng]": "<|emotion_3|>",
    "[ngạc nhiên]": "<|emotion_4|>",
}

_G2P_SINGLETON = None
_NORMALIZER_SINGLETON = None
_PIPELINE_SINGLETON = None


def _get_g2p(lang: str = "vi"):
    global _G2P_SINGLETON
    if _G2P_SINGLETON is None or getattr(_G2P_SINGLETON, "lang", None) != lang:
        from sea_g2p import G2P
        _G2P_SINGLETON = G2P(lang=lang)
    return _G2P_SINGLETON


def _get_normalizer(lang: str = "vi"):
    global _NORMALIZER_SINGLETON
    if _NORMALIZER_SINGLETON is None or getattr(_NORMALIZER_SINGLETON, "lang", None) != lang:
        from sea_g2p import Normalizer
        _NORMALIZER_SINGLETON = Normalizer(lang=lang)
    return _NORMALIZER_SINGLETON


def _get_pipeline(lang: str = "vi"):
    global _PIPELINE_SINGLETON
    if _PIPELINE_SINGLETON is None or getattr(_PIPELINE_SINGLETON, "lang", None) != lang:
        from sea_g2p import SEAPipeline
        _PIPELINE_SINGLETON = SEAPipeline(lang=lang)
    return _PIPELINE_SINGLETON


class PuncNormalizer:
    def __init__(self, lang: str = "vi"):
        self.lang = lang

    def normalize(self, text: str) -> str:
        t = re.sub(r'[\"\'“”‘’]', "", text or "")
        t = re.sub(r"\s+", " ", t).strip()
        return t

    def normalize_batch(self, texts: List[str]) -> List[str]:
        return [self.normalize(t) for t in texts]


def _phonemize_cached(text: str, punc_norm: bool = True, lang: str = "vi") -> str:
    cleaned = PuncNormalizer(lang=lang).normalize(text) if punc_norm else (text or "").strip()
    if not cleaned:
        return ""
    norm = _get_normalizer(lang).normalize(cleaned, punc_norm=False)
    return _get_g2p(lang).phonemize(norm, punc_norm=punc_norm)


def phonemize_text(text: str, punc_norm: bool = True, lang: str = "vi") -> str:
    return _phonemize_cached(text, punc_norm=punc_norm, lang=lang)


def phonemize_text_with_emotions(text: str, punc_norm: bool = True, lang: str = "vi") -> str:
    if not text:
        return ""
    pattern = r"(<\|.*?\|>|\[[^\[\]]+\])"
    parts = [p for p in re.split(pattern, text) if p]
    last_text_idx = max((i for i, p in enumerate(parts) if not (p.startswith("<|") and p.endswith("|>")) and not (p.startswith("[") and p.endswith("]"))), default=-1)
    out: List[str] = []
    for idx, p in enumerate(parts):
        if p.startswith("<|") and p.endswith("|>"):
            out.append(p)
        elif p.startswith("[") and p.endswith("]"):
            cue_key = p.strip().lower()
            out.append(_BRACKET_CUES.get(cue_key, p.strip()))
        else:
            ph = phonemize_text(p, punc_norm=(punc_norm and idx == last_text_idx), lang=lang)
            if ph:
                out.append(ph)
    return " ".join(out).strip()


def phonemize_batch(texts: List[str], punc_norm: bool = True, lang: str = "vi") -> List[str]:
    return [phonemize_text(t, punc_norm=punc_norm, lang=lang) for t in texts]


def normalize_to_chunks_v3(text: str, max_chars: int = 220, lang: str = "vi") -> List[str]:
    chunks = split_text_into_chunks(text, max_chars=max_chars)
    norm_fn = _get_normalizer(lang).normalize
    return [norm_fn(c, punc_norm=True) for c in chunks if c.strip()]


def normalize_to_chunks_v3_with_gaps(
    text: str,
    max_chars: int = 220,
    sentence_gap: float = 0.12,
    paragraph_gap: float = 0.28,
    lang: str = "vi",
) -> List[Tuple[str, float]]:
    items = split_text_into_chunks_with_gaps(
        text,
        max_chars=max_chars,
        sentence_gap=sentence_gap,
        paragraph_gap=paragraph_gap,
    )
    norm_fn = _get_normalizer(lang).normalize
    return [(norm_fn(chunk, punc_norm=True), gap) for chunk, gap in items if chunk.strip()]


def phonemize_to_chunks(text: str, max_chars: int = 220, punc_norm: bool = True, lang: str = "vi") -> List[str]:
    chunks = split_text_into_chunks(text, max_chars=max_chars)
    return [phonemize_text_with_emotions(c, punc_norm=punc_norm, lang=lang) for c in chunks if c.strip()]
