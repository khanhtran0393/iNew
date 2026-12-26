"""Actual offline VieNeu CPU checks using public cached models and original narration.

No engine/provider/API substitutes, Edge fallback, model downloads or production
DB writes. Outputs are new verification artifacts, never completed-run outputs.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def inspect_pcm_audio(path, ffmpeg):
    """Decode actual output bytes and require finite, non-silent mono PCM."""
    import numpy as np
    result = subprocess.run([str(ffmpeg), "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "pipe:1"],
        capture_output=True, check=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    values = np.frombuffer(result.stdout, dtype="<f4")
    assert values.size > 24000 and np.isfinite(values).all()
    rms = float(np.sqrt(np.mean(values ** 2)));peak = float(np.max(np.abs(values)))
    assert rms > .0001 and peak > .001
    return {"decoded_samples": len(values), "all_finite": True, "rms": rms, "peak": peak}


def verify_cold_cache(args):
    args.output.mkdir(parents=True, exist_ok=True)
    work = args.resume_work.resolve() if args.resume_work else Path(tempfile.mkdtemp(prefix="cold-cache-", dir=args.output.resolve()))
    cache = work / "empty-hf-home/hub"
    os.environ.update({"HF_HOME": str(cache.parent), "HF_HUB_CACHE": str(cache),
        "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "DATA_ROOT_PATH": str(work / "isolated-data"), "DATABASE_URL": "sqlite:///" + (work / "isolated-db/qa.db").as_posix()})
    attempts = []
    def reject_external(event, values):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            attempts.append(event)
            raise RuntimeError("Cold-cache offline verification blocked network access")
    sys.addaudithook(reject_external)
    import numpy as np
    import soundfile as sf
    from vieneu import Vieneu
    from app.services import proc
    text = " ".join(args.text_file.read_text(encoding="utf-8").split()[:18])
    assert len(text) > 35
    engine = Vieneu(mode="v3turbo", precision="fp32", local_files_only=True)
    evidence = {"work": str(work), "weights_bundled": True, "text_excerpt_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "model_paths": {"v3": {k: str(v) if v is not None else None for k, v in engine.engine.v3_paths.items()},
                        "codec": {k: str(v) if v is not None else None for k, v in engine.engine.codec_paths.items()}},
        "hf_home": str(cache.parent), "hf_hub_cache": str(cache), "developer_cache_used": False}
    def check_audio(wav, name):
        values = np.asarray(wav, dtype=np.float32).reshape(-1)
        assert values.size > 24000 and np.isfinite(values).all()
        rms = float(np.sqrt(np.mean(values ** 2)));peak = float(np.max(np.abs(values)))
        assert rms > .0001 and peak > .001
        target = work / name
        engine.save_wav(values, str(target), sr=engine.sample_rate)
        probe = proc.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration,size:stream=sample_rate,codec_name", "-of", "json", str(target)])
        assert probe.returncode == 0, probe.stderr
        return {"path": str(target), "samples": len(values), "duration": len(values) / engine.sample_rate,
                "rms": rms, "peak": peak, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "ffprobe": json.loads(probe.stdout)}
    checkpoint = work / "cold-checkpoint.json"
    try:
        assert engine.weights_available(), "Bundled models were not resolved with the developer cache empty"
        for key, paths in (("v3", engine.engine.v3_paths), ("codec", engine.engine.codec_paths)):
            assert Path(paths["root"]).resolve().is_relative_to(ROOT / "models"), (key, paths)
        if checkpoint.is_file():
            previous = json.loads(checkpoint.read_text(encoding="utf-8"))
            assert previous["text_excerpt_sha256"] == evidence["text_excerpt_sha256"]
            actual = Path(previous["preset"]["path"])
            assert hashlib.sha256(actual.read_bytes()).hexdigest() == previous["preset"]["sha256"]
            wav, sr = sf.read(str(actual), dtype="float32")
            assert sr == 48000 and np.isfinite(wav).all()
            evidence["preset"] = previous["preset"]
            print("COMPLETED_COLD_PRESET_REUSED_HASH_VERIFIED=True", flush=True)
        else:
            np.random.seed(3867)
            evidence["preset"] = check_audio(engine.infer(text, voice="Hải Đăng"), "cold-cache-preset.wav")
            checkpoint.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            print("ACTUAL_EMPTY_CACHE_BUNDLED_PRESET_SECONDS=" + str(evidence["preset"]["duration"]), flush=True)
        if args.clone_reference:
            reference = args.clone_reference.resolve()
            assert reference.is_file() and reference.stat().st_size > 1000
            evidence["clone_reference"] = {"path": str(reference), "sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                                           "claim": "technical reference-audio inference only; speaker similarity not assessed"}
            evidence["clone"] = check_audio(engine.infer(text, ref_audio=reference), "cold-cache-reference-clone.wav")
            print("ACTUAL_EMPTY_CACHE_BUNDLED_REFERENCE_CLONE_SECONDS=" + str(evidence["clone"]["duration"]), flush=True)
        else:
            evidence["clone"] = {"verified": False, "reason": "No actual reference file supplied"}
        evidence["onnx_providers"] = engine.engine._backend.engine.sess_pre.get_providers() if engine.engine._backend else ["CPUExecutionProvider from prior preset checkpoint"]
    finally:
        engine.close()
    assert not attempts, attempts
    assert not any(name in sys.modules for name in ("edge_tts", "torch", "torchaudio", "transformers", "librosa"))
    assert not cache.exists() or not any(p.is_file() for p in cache.rglob("*")), "Cold-cache verification populated a model cache"
    evidence.update({"external_network_attempts": attempts, "empty_hf_cache_remains_empty": True,
                     "timestamped_srt_verified": False, "edge_imported": False, "torch_imported": False})
    (work / "verification.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "latest-cold-cache-verification.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("BUNDLED_MODEL_PATHS=" + json.dumps({k: v["root"] for k, v in evidence["model_paths"].items()}), flush=True)
    print("ACTUAL_COLD_CACHE_BUNDLED_CPU_VERIFICATION_PASSED NETWORK_ATTEMPTS=0 EDGE=False TORCH=False", flush=True)
    print("EVIDENCE=" + str(work), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output/integration-1.0.6/vieneu-verification")
    parser.add_argument("--cold-cache", action="store_true", help="Verify bundled model paths with an empty HuggingFace cache")
    parser.add_argument("--clone-reference", type=Path, help="Existing actual audio file for technical cloning-path verification")
    parser.add_argument("--resume-work", type=Path, help="Recheck completed WAV artifacts and resume only the remaining voice-studio check")
    parser.add_argument("--text-file", type=Path,
        default=ROOT / "data/outputs/one_click/79b37bab1db641adb3e20cbc69528122/02-narration.txt")
    args = parser.parse_args()
    if args.cold_cache:
        return verify_cold_cache(args)
    args.output.mkdir(parents=True, exist_ok=True)
    work = args.resume_work.resolve() if args.resume_work else Path(tempfile.mkdtemp(prefix="actual-vieneu-", dir=args.output.resolve()))
    assert work.is_dir(), "Missing original verification folder"
    os.environ.update({"HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
        "DATA_ROOT_PATH": str(work / "isolated-data"),
        "DATABASE_URL": "sqlite:///" + (work / "isolated-database/qa.db").as_posix(),
        "VOICE_ENGINE_MODE": "v3turbo", "VOICE_ENGINE_PRECISION": "fp32",
        "PYTHONDONTWRITEBYTECODE": "1"})
    attempts = []
    loopback_ipc = []
    def network_audit(event, values):
        if event == "socket.connect":
            address = values[1]
            if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
                loopback_ipc.append("socket.connect loopback")
                return  # Windows asyncio uses a real local socketpair for its wakeup pipe.
            attempts.append(event)
            raise RuntimeError("Offline verification blocked an unexpected external connection")
        if event == "socket.getaddrinfo":
            if values[0] in {"127.0.0.1", "::1", "localhost"}:
                loopback_ipc.append("socket.getaddrinfo loopback")
                return
            attempts.append(event)
            raise RuntimeError("Offline verification blocked an unexpected external DNS lookup")
    sys.addaudithook(network_audit)
    import numpy as np
    from vieneu import Vieneu
    from app.services import proc
    source = args.text_file.read_text(encoding="utf-8")
    text = " ".join(source.split()[:18])
    assert len(text) > 35, "Need an actual original narration excerpt"
    results = []
    def validate(wav, name, sample_rate):
        audio = np.asarray(wav, dtype=np.float32).reshape(-1)
        assert len(audio) > sample_rate / 2, name
        assert np.isfinite(audio).all(), name
        peak = float(np.max(np.abs(audio)))
        rms = float(np.sqrt(np.mean(audio ** 2)))
        assert peak > .001 and rms > .0001, (name, peak, rms)
        return {"name": name, "samples": len(audio), "sample_rate": sample_rate,
                "duration": len(audio) / sample_rate, "peak": peak, "rms": rms,
                "waveform_sha256": hashlib.sha256(audio.tobytes()).hexdigest()}
    def probe(path):
        value = subprocess.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries",
            "format=duration,size:stream=codec_name,codec_type,sample_rate,channels", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(value.stdout)
    if args.resume_work:
        import soundfile as sf
        for voice, filename in (("Hải Đăng", "preset-hai-dang.wav"),
                                ("Trúc Ly", "preset-truc-ly.wav"),
                                ("Hải Đăng speed=1.25", "preset-hai-dang-speed-1.25.wav")):
            path = work / filename
            waveform, sample_rate = sf.read(str(path), dtype="float32")
            item = validate(waveform, voice, sample_rate)
            item.update({"path": str(path), "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                         "ffprobe": probe(path), "resumed_artifact_recheck": True})
            results.append(item)
            print("ORIGINAL_COMPLETED_WAV_RECHECK=" + filename + " SECONDS=" + str(round(item["duration"], 3)), flush=True)
        assert results[0]["waveform_sha256"] != results[1]["waveform_sha256"]
        assert abs(results[2]["duration"] - results[0]["duration"] / 1.25) < .12
        providers = None
    else:
        engine = Vieneu(mode="v3turbo", precision="fp32", local_files_only=True)
        try:
            assert engine.weights_available(), "Missing complete local public model graphs"
            assert {"Hải Đăng", "Trúc Ly"}.issubset(engine.list_preset_voices())
            for voice in ("Hải Đăng", "Trúc Ly"):
                np.random.seed(3867)
                started = time.monotonic()
                waveform = engine.infer(text, voice=voice, speed=1.0)
                item = validate(waveform, voice, engine.sample_rate)
                item["elapsed_seconds"] = round(time.monotonic() - started, 3)
                path = work / ("preset-hai-dang.wav" if voice == "Hải Đăng" else "preset-truc-ly.wav")
                engine.save_wav(waveform, str(path), sr=engine.sample_rate)
                item.update({"path": str(path), "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "ffprobe": probe(path)})
                assert item["ffprobe"]["streams"][0]["sample_rate"] == "48000"
                results.append(item)
                print("ACTUAL_OFFLINE_PRESET=" + voice + " SECONDS=" + str(round(item["duration"], 3)) +
                      " RMS=" + str(round(item["rms"], 6)), flush=True)
            assert results[0]["waveform_sha256"] != results[1]["waveform_sha256"], "Distinct actual presets returned identical waveform"
            np.random.seed(3867)
            faster = engine.infer(text, voice="Hải Đăng", speed=1.25)
            speed = validate(faster, "Hải Đăng speed=1.25", engine.sample_rate)
            assert abs(speed["duration"] - results[0]["duration"] / 1.25) < .12, (results[0]["duration"], speed["duration"])
            speed_path = work / "preset-hai-dang-speed-1.25.wav"
            engine.save_wav(faster, str(speed_path), sr=engine.sample_rate)
            speed.update({"path": str(speed_path), "file_sha256": hashlib.sha256(speed_path.read_bytes()).hexdigest(), "ffprobe": probe(speed_path)})
            results.append(speed)
            native = engine.engine._backend.engine
            providers = native.sess_pre.get_providers()
            assert providers == ["CPUExecutionProvider"], providers
            print("ACTUAL_FFMPEG_ATEMPO_1.25_DURATION_RATIO=" + str(round(results[0]["duration"] / speed["duration"], 4)), flush=True)
        finally:
            engine.close()
    from app.services import voice_studio
    target = work / "actual-voice-studio-no-fallback.mp3"
    try:
        ok = asyncio.run(voice_studio.synthesize_to_file(text, "vieneu:Hải Đăng", target,
            speed=1.0, allow_fallback=False, raise_on_error=True))
        assert ok and target.is_file() and target.stat().st_size > 1000
        verified, duration, reason = voice_studio._verify_audio_file(target)
        assert verified, reason
        providers = voice_studio._engine_instance.engine._backend.engine.sess_pre.get_providers()
        assert providers == ["CPUExecutionProvider"], providers
        mp3 = probe(target)
        assert mp3["streams"][0]["codec_name"] == "mp3", mp3
        mp3_pcm = inspect_pcm_audio(target, proc.FFMPEG_BIN)
        print("ORIGINAL_VOICE_STUDIO_ALLOW_FALLBACK_FALSE_ACTUAL_MP3_OK DURATION=" + str(round(duration, 3)), flush=True)
    finally:
        if voice_studio._engine_instance is not None:
            voice_studio._engine_instance.close()
            voice_studio._engine_instance = None
    assert not attempts, attempts
    assert "edge_tts" not in sys.modules, "Edge was imported during explicit no-fallback verification"
    assert not any(name in sys.modules for name in ("torch", "torchaudio", "transformers", "librosa")), "CPU verification loaded a heavy fallback"
    assert not (work / "isolated-database/qa.db").exists(), "DB-free voice verification initialized its isolated database"
    evidence = {"text_source": str(args.text_file.resolve()), "text_excerpt_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "work": str(work), "presets_and_speed": results, "onnx_providers": providers,
        "voice_studio_mp3": {"path": str(target), "sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "ffprobe": mp3, "decoded_pcm": mp3_pcm},
        "external_network_attempts": attempts, "local_loopback_ipc_events": loopback_ipc,
        "resumed_completed_wavs": bool(args.resume_work), "edge_imported": False, "torch_imported": False,
        "lifespan_or_workers_started": False, "database_initialized": False, "timestamped_srt_verified": False,
        "weights_bundled": False, "weights_source": "existing public local HuggingFace cache"}
    (work / "verification.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "latest-verification.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ACTUAL_VIENEU_CPU_TWO_PRESETS_SPEED_AND_ORIGINAL_VOICE_STUDIO_PASSED=True", flush=True)
    print("EXTERNAL_NETWORK_ATTEMPTS=0 LOCAL_LOOPBACK_IPC_EVENTS=" + str(len(loopback_ipc)) + " EDGE_IMPORTED=False TORCH_IMPORTED=False ESTIMATED_SRT_CLAIM=False", flush=True)
    print("EVIDENCE=" + str(work), flush=True)


if __name__ == "__main__":
    main()
