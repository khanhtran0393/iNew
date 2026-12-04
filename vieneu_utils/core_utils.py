"""Core audio mathematics, framing, text chunking, and crossfading utilities."""

import math
import re
from typing import List, Tuple
import numpy as np

CODEC_SAMPLES_PER_FRAME = 320
ENCODER_PAD_CODE = -1
MAX_FRAMES_PER_PHONE = 4
SINGLE_WORD_MAX_FRAMES = 50


def pad_to_codec_frame(wav: np.ndarray, sr: int = 24000) -> np.ndarray:
    n_samp = len(wav)
    rem = n_samp % CODEC_SAMPLES_PER_FRAME
    if rem != 0:
        pad = CODEC_SAMPLES_PER_FRAME - rem
        wav = np.concatenate([wav, np.zeros(pad, dtype=np.float32)])
    return wav


def strip_encoder_pad_frame(codes: np.ndarray) -> np.ndarray:
    if codes.ndim > 0 and codes.shape[-1] > 0 and codes[..., -1] == ENCODER_PAD_CODE:
        return codes[..., :-1]
    return codes


def is_cue_only(phonemes: str) -> bool:
    clean = re.sub(r"<\|.*?\|>", "", phonemes or "")
    clean = re.sub(r"\[[^\]]*\]", "", clean).strip()
    return not any(c.isalpha() for c in clean)


def max_expected_frames(phonemes: str) -> int:
    stripped = re.sub(r"<\|.*?\|>", "", phonemes or "")
    eff_len = len(stripped.split())
    if eff_len <= 1:
        return SINGLE_WORD_MAX_FRAMES
    return int(math.ceil(eff_len * MAX_FRAMES_PER_PHONE) + 20)


def trim_and_fade(wav: np.ndarray, sr: int = 24000, thresh_db: float = -45.0, fade_s: float = 0.01) -> np.ndarray:
    if len(wav) == 0:
        return wav
    fade_len = int(fade_s * sr)
    if fade_len > 0 and len(wav) > fade_len * 2:
        ramp = 0.5 * (1.0 - np.cos(np.linspace(0, np.pi, fade_len)))
        wav = wav.copy()
        wav[:fade_len] *= ramp
        wav[-fade_len:] *= ramp[::-1]
    return wav


def join_audio_chunks(chunks: list, sr: int = 24000, silence_p: float = 0.1) -> np.ndarray:
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    silence = np.zeros(int(silence_p * sr), dtype=np.float32)
    out = []
    for i, c in enumerate(chunks):
        out.append(c)
        if i < len(chunks) - 1:
            out.append(silence)
    return np.concatenate(out)


def split_into_sentences(text: str) -> List[str]:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return []
    parts = re.split(r"(?<=[.?!;…])\s+", cleaned)
    return [p.strip() for p in parts if p.strip()]


def split_text_into_chunks(text: str, max_chars: int = 220) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    chunks: List[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            chunks.append(para)
            continue
        sentences = split_into_sentences(para)
        cur = ""
        for s in sentences:
            if len(s) > max_chars:
                if cur:
                    chunks.append(cur)
                    cur = ""
                clauses = [c.strip() for c in re.split(r"(?<=[,:])\s+", s) if c.strip()]
                for c in clauses:
                    if len(c) > max_chars:
                        for w in c.split():
                            if len(cur) + len(w) + 1 <= max_chars:
                                cur = f"{cur} {w}".strip()
                            else:
                                if cur:
                                    chunks.append(cur)
                                cur = w
                    elif len(cur) + len(c) + 1 <= max_chars:
                        cur = f"{cur} {c}".strip()
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = c
            elif len(cur) + len(s) + 1 <= max_chars:
                cur = f"{cur} {s}".strip()
            else:
                if cur:
                    chunks.append(cur)
                cur = s
        if cur:
            chunks.append(cur)
    return chunks


def split_text_into_chunks_with_gaps(
    text: str,
    max_chars: int = 220,
    sentence_gap: float = 0.12,
    paragraph_gap: float = 0.28,
) -> List[Tuple[str, float]]:
    text = (text or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    items: List[Tuple[str, float]] = []
    for pi, para in enumerate(paragraphs):
        sub_chunks = split_text_into_chunks(para, max_chars=max_chars)
        for ci, chunk in enumerate(sub_chunks):
            is_last_in_para = ci == len(sub_chunks) - 1
            is_last_para = pi == len(paragraphs) - 1
            if is_last_para and is_last_in_para:
                gap = 0.0
            elif is_last_in_para:
                gap = paragraph_gap
            else:
                gap = sentence_gap
            items.append((chunk, gap))
    return items
