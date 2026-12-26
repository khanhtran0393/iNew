"""Resolve declared bundled CPU models first, then the fixed public HF snapshots."""
import json
import os
from pathlib import Path
import sys
from typing import Dict, Optional

V3_TURBO_REPO_ID = "pnnbao-ump/VieNeu-TTS-v3-Turbo"
MOSS_CODEC_ONNX_REPO_ID = "OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX"
PUBLIC_MODEL_SPECS = {
    V3_TURBO_REPO_ID: {"revision": "61b85e3d937fbbacb387714180e8182823512523", "directory": "models/vieneu-v3-turbo"},
    MOSS_CODEC_ONNX_REPO_ID: {"revision": "ceff0d0749bfb3fa2d61149794ec6feef0d1e1ae", "directory": "models/moss-codec"},
}


def _offline_only() -> bool:
    return os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in ("1", "true", "yes")


def _bundled_model_root(repo_id: str) -> Optional[Path]:
    spec = PUBLIC_MODEL_SPECS.get(repo_id)
    if spec is None:
        return None
    bases = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        bases.append(Path(sys._MEIPASS))
    project = Path(__file__).resolve().parents[2]
    bases.extend([project, Path(sys.executable).resolve().parent])
    if project.name == "source":
        bases.append(project.parent)
    for base in dict.fromkeys(bases):
        folder = (base / spec["directory"]).resolve()
        manifest_path = base / "models/MODEL-MANIFEST.json"
        if not folder.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            declared = next((item for item in manifest.get("models", [])
                             if item.get("repo_id") == repo_id and item.get("revision") == spec["revision"]
                             and item.get("directory") == spec["directory"]), None)
            files = [item for item in manifest.get("files", []) if item.get("repo_id") == repo_id and item.get("kind") == "weight"]
            if declared is None or not files:
                continue
            valid = True
            for item in files:
                path = (base / item["path"]).resolve()
                if (not path.is_relative_to(folder) or not path.is_file()
                        or path.stat().st_size != item["bytes"]):
                    valid = False
                    break
            if valid:
                return folder
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def load_model_from_hub(repo_id: str, local_dir: Optional[Path] = None,
                        local_files_only: Optional[bool] = None) -> Optional[Path]:
    if local_dir is None:
        bundled = _bundled_model_root(repo_id)
        if bundled is not None:
            return bundled
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return None
    offline = _offline_only() if local_files_only is None else bool(local_files_only)
    kwargs: Dict[str, object] = {"repo_id": repo_id, "local_files_only": offline}
    if repo_id in PUBLIC_MODEL_SPECS:
        kwargs["revision"] = PUBLIC_MODEL_SPECS[repo_id]["revision"]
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
    prec = (precision or "fp32").strip().lower()
    if prec not in {"fp32", "int8"}:
        raise ValueError("VieNeu CPU precision must be fp32 or int8")
    root = load_model_from_hub(V3_TURBO_REPO_ID, local_files_only=local_files_only)
    if root is None or not root.is_dir():
        return {"root": None, "onnx_dir": None, "speaker_encoder": None, "denoiser": None, "config": None, "tokenizer": None}
    onnx_dir = root / ("onnx_int8" if prec == "int8" else "onnx_update")
    config, tokenizer = onnx_dir / "config.json", onnx_dir / "tokenizer.json"
    speaker, denoiser = root / "speaker_encoder.onnx", root / "denoiser.onnx"
    return {"root": root, "onnx_dir": onnx_dir if onnx_dir.is_dir() else None,
            "speaker_encoder": speaker if speaker.is_file() else None,
            "denoiser": denoiser if denoiser.is_file() else None,
            "config": config if config.is_file() else None,
            "tokenizer": tokenizer if tokenizer.is_file() else None}


def resolve_moss_codec_paths(local_files_only: bool = True) -> Dict[str, Optional[Path]]:
    root = load_model_from_hub(MOSS_CODEC_ONNX_REPO_ID, local_files_only=local_files_only)
    if root is None or not root.is_dir():
        return {"root": None, "decode_full": None, "decode_step": None, "encode": None, "meta": None}
    def existing(name):
        path = root / name
        return path if path.is_file() else None
    return {"root": root, "decode_full": existing("moss_audio_tokenizer_decode_full.onnx"),
            "decode_step": existing("moss_audio_tokenizer_decode_step.onnx"),
            "encode": existing("moss_audio_tokenizer_encode.onnx"), "meta": existing("codec_browser_onnx_meta.json")}
