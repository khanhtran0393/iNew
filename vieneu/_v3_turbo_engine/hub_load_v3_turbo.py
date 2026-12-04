"""HuggingFace Hub weights and ONNX model path resolver."""

import os
from pathlib import Path
from typing import Dict, Optional

V3_TURBO_REPO_ID = "pnnbao-ump/VieNeu-TTS-v3-Turbo"
MOSS_CODEC_ONNX_REPO_ID = "OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX"


def _offline_only() -> bool:
    return os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in ("1", "true", "yes")


def load_model_from_hub(
    repo_id: str,
    local_dir: Optional[Path] = None,
    local_files_only: Optional[bool] = None,
) -> Optional[Path]:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return None
    offline = _offline_only() if local_files_only is None else bool(local_files_only)
    kwargs: Dict[str, object] = {"repo_id": repo_id, "local_files_only": offline}
    if local_dir is not None:
        kwargs["local_dir"] = str(local_dir)
    try:
        return Path(snapshot_download(**kwargs))
    except Exception:
        if not offline:
            try:
                kwargs["local_files_only"] = True
                return Path(snapshot_download(**kwargs))
            except Exception:
                return None
        return None


def resolve_v3_turbo_paths(precision: str = "fp32", local_files_only: bool = True) -> Dict[str, Optional[Path]]:
    root = load_model_from_hub(V3_TURBO_REPO_ID, local_files_only=local_files_only)
    if root is None or not root.is_dir():
        return {"root": None, "onnx_dir": None, "speaker_encoder": None, "denoiser": None, "config": None, "tokenizer": None}

    prec = (precision or "fp32").strip().lower()
    candidates = ["onnx_int8", "onnx_update", "onnx"] if prec == "int8" else ["onnx_update", "onnx", "onnx_int8"]
    onnx_dir: Optional[Path] = None
    for sub in candidates:
        cand = root / sub
        if (cand / "vieneu_prefill.onnx").is_file() and (cand / "vieneu_v3_heads.npz").is_file():
            onnx_dir = cand
            break

    config_path = (onnx_dir / "config.json") if (onnx_dir and (onnx_dir / "config.json").is_file()) else (root / "config.json")
    tok_path = (onnx_dir / "tokenizer.json") if (onnx_dir and (onnx_dir / "tokenizer.json").is_file()) else (root / "tokenizer.json")
    spk_path = root / "speaker_encoder.onnx"
    den_path = root / "denoiser.onnx"
    return {
        "root": root,
        "onnx_dir": onnx_dir,
        "speaker_encoder": spk_path if spk_path.is_file() else None,
        "denoiser": den_path if den_path.is_file() else None,
        "config": config_path if config_path.is_file() else None,
        "tokenizer": tok_path if tok_path.is_file() else None,
    }


def resolve_moss_codec_paths(local_files_only: bool = True) -> Dict[str, Optional[Path]]:
    root = load_model_from_hub(MOSS_CODEC_ONNX_REPO_ID, local_files_only=local_files_only)
    if root is None or not root.is_dir():
        return {"root": None, "decode_full": None, "decode_step": None, "encode": None, "meta": None}
    return {
        "root": root,
        "decode_full": root / "moss_audio_tokenizer_decode_full.onnx" if (root / "moss_audio_tokenizer_decode_full.onnx").is_file() else None,
        "decode_step": root / "moss_audio_tokenizer_decode_step.onnx" if (root / "moss_audio_tokenizer_decode_step.onnx").is_file() else None,
        "encode": root / "moss_audio_tokenizer_encode.onnx" if (root / "moss_audio_tokenizer_encode.onnx").is_file() else None,
        "meta": root / "codec_browser_onnx_meta.json" if (root / "codec_browser_onnx_meta.json").is_file() else None,
    }
