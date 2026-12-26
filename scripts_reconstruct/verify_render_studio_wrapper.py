"""Check the actual >48-layer dispatch with original saved cue times and media."""
import hashlib
import json
from pathlib import Path

from verify_render_trim_repair import OUT, ROOT, probe
from app.services.video_editor_service import render_custom_edited_video

audit = Path.home() / "AppData/Local/Temp/inew-audit-20261207/workflow-qa"
project_path = audit / "data/studio/projects/6874.json"
before = hashlib.sha256(project_path.read_bytes()).hexdigest()
project = json.loads(project_path.read_text(encoding="utf-8"))
original = audit / "data/raw_media/6874/media_688.jpg"
# These are normal image-layer edits using the actual saved subtitle intervals.
# No provider, fake source image, artificial audio or success response is used.
layers = [{"png": str(original), "start": cue["start"], "end": cue["end"]}
          for cue in project["subtitle_cues"]]
assert len(layers) > 48
output = render_custom_edited_video({
    "post_id": 6874, "output_path": str(OUT / "studio-wrapper-fractional.mp4"),
    "aspect_ratio": "9:16", "studio_canvas": True, "background_source": "asset",
    "source_media": [str(original)], "voiceover_audio": project["voice_audio_path"],
    "layers": layers, "voice_volume": 1.0, "original_volume": 0.0,
    "start_time": 20.125, "end_time": 24.234,
})
data = probe(output)
assert abs(float(data["format"]["duration"])-4.109) <= .2
assert {"video", "audio"} <= {s["codec_type"] for s in data["streams"]}
assert hashlib.sha256(project_path.read_bytes()).hexdigest() == before
result = {"check": "studio_wrapper_over_48_layers_fractional_trim", "passed": True,
          "layer_count": len(layers), "requested": [20.125, 24.234], "expected_duration": 4.109,
          "probe": data, "saved_project_sha256_unchanged": before}
print(json.dumps(result, ensure_ascii=False), flush=True)
(OUT / "studio-wrapper-results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
