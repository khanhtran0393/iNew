"""Pure-NumPy Kaldi-compatible 80-bin log-mel filterbank extractor."""

import numpy as np


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 1127.0 * np.log(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (np.exp(mel / 1127.0) - 1.0)


def _mel_filterbank(sr: int = 16000, n_fft: int = 512, num_bins: int = 80, low_freq: float = 20.0, high_freq: float = 7600.0) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sr / 2.0, n_freqs)
    mel_low = _hz_to_mel(np.array([low_freq]))[0]
    mel_high = _hz_to_mel(np.array([high_freq]))[0]
    mel_pts = np.linspace(mel_low, mel_high, num_bins + 2)
    hz_pts = _mel_to_hz(mel_pts)

    fb = np.zeros((num_bins, n_freqs), dtype=np.float32)
    for b in range(num_bins):
        left, center, right = hz_pts[b], hz_pts[b + 1], hz_pts[b + 2]
        up = (fft_freqs - left) / max(center - left, 1e-8)
        down = (right - fft_freqs) / max(right - center, 1e-8)
        fb[b] = np.maximum(0.0, np.minimum(up, down))
    return fb


def extract_speaker_fbank(wav: np.ndarray, sr: int = 16000, num_mel_bins: int = 80) -> np.ndarray:
    audio = np.asarray(wav, dtype=np.float32).reshape(-1)
    if audio.size < 400:
        raise ValueError("Reference audio is too short for speaker fbank extraction")

    frame_len = int(0.025 * sr)   # 400
    frame_step = int(0.010 * sr)  # 160
    n_fft = 512
    num_frames = 1 + max(0, (audio.size - frame_len) // frame_step)
    if num_frames <= 0:
        raise ValueError("Reference audio produced zero fbank frames")

    idx = np.arange(frame_len)[None, :] + np.arange(num_frames)[:, None] * frame_step
    frames = audio[idx]
    frames = frames - frames.mean(axis=1, keepdims=True)
    # Pre-emphasis
    pre = np.empty_like(frames)
    pre[:, 0] = frames[:, 0]
    pre[:, 1:] = frames[:, 1:] - 0.97 * frames[:, :-1]
    win = np.hanning(frame_len).astype(np.float32)
    pre *= win[None, :]

    spec = np.fft.rfft(pre, n=n_fft, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    fb = _mel_filterbank(sr=sr, n_fft=n_fft, num_bins=num_mel_bins)
    mel_energy = np.maximum(power @ fb.T, 1e-10)
    fbank = np.log(mel_energy).astype(np.float32)
    fbank = fbank - fbank.mean(axis=0, keepdims=True)
    return fbank
