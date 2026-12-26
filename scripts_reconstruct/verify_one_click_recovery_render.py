"""Validate recovery FFmpeg against retained real TTS, not generated test audio."""
import hashlib
import json
import asyncio
from pathlib import Path

from app.config import settings
from app.services import proc
from app.services.one_click_recovery import create_news_card, render_simple_video, verify_video, _stamp
from app.services.video_remixer import get_media_duration_seconds, parse_srt_subtitles


def main():
    original = settings.outputs_dir / "one_click/244b402df4ac4fdaaabb6f0a7e09b890"
    source_audio = original / "02-voice.mp3"
    before = hashlib.sha256(source_audio.read_bytes()).hexdigest()
    cues = parse_srt_subtitles((original / "02-subtitles.srt").read_text(encoding="utf-8"))[:2]
    folder = settings.outputs_dir / "one_click_recovery_component_check"
    folder.mkdir(parents=True, exist_ok=True)
    audio = folder / "actual-tts-excerpt.mp3"
    result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-i", str(source_audio), "-t",
                       str(cues[-1]["end"]), "-c:a", "libmp3lame", "-q:a", "2", str(audio)])
    if result.returncode:
        raise RuntimeError(result.stderr)
    duration = get_media_duration_seconds(str(audio))
    scenes = []
    for index, cue in enumerate(cues):
        image = folder / f"actual-narration-card-{index}.png"
        create_news_card("Lời bình đã lưu của bài viết", cue["text"], image, "9:16")
        scenes.append({"path": str(image), "start": 0 if index == 0 else cue["start"],
                       "end": cues[index+1]["start"] if index+1 < len(cues) else duration})
    srt = "\n".join(f"{i+1}\n{_stamp(c['start'])} --> {_stamp(c['end'])}\n{c['text']}\n" for i, c in enumerate(cues))
    data = {"voice_audio_path": str(audio), "voice_duration": duration, "timeline_images": scenes,
            "subtitle_cues": cues, "subtitles_srt": srt, "aspect_ratio": "9:16"}
    output = render_simple_video(data, folder / "actual-recovery-check.mp4")
    verified = verify_video(output, duration)
    frame = folder / "actual-recovery-frame.png"
    result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", "1", "-i", str(output), "-frames:v", "1", str(frame)])
    if result.returncode:
        raise RuntimeError(result.stderr)
    assert hashlib.sha256(source_audio.read_bytes()).hexdigest() == before
    evidence = {"audio_source": str(source_audio), "original_audio_unchanged": True, "duration": verified,
                "video": str(output), "frame": str(frame), "validation": "H264 video + AAC real narration + burned SRT"}
    # Exercise the original render API with actual inputs while deferring its
    # library write to the durable one-click completion step.
    from app.database import SessionLocal
    from app.models import User, GeneratedVideo
    from app.web.routes.api_routes import CustomVideoRenderRequest, custom_video_render_endpoint
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(id=1).first()
        req = CustomVideoRenderRequest(post_id=6874, aspect_ratio="9:16", layers=[],
            voiceover_audio=str(audio), timeline_images=scenes, subtitles_srt=srt,
            require_library_save=True, defer_library_save=True)
        rendered = asyncio.run(custom_video_render_endpoint(req, user, db))
        count = db.query(GeneratedVideo).filter(GeneratedVideo.file_path == rendered["file_path"]).count()
        assert rendered["success"] and rendered["video_id"] is None and count == 0
        evidence["original_render_api_success"] = True
        evidence["original_render_api_deferred_library_write"] = count == 0
        evidence["deferred_api_video"] = rendered["file_path"]
    finally:
        db.close()
    (folder / "prepared.json").write_text(json.dumps({**data, "headline": "Kiểm tra khôi phục lưu Kho video"},
        ensure_ascii=False, indent=2), encoding="utf-8")
    (folder / "verification.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
