"""Check real saved Studio layers and library selections without database writes or publishing.

Run from the repository root with its Python environment. Inputs come exclusively
from the existing post 6874 project, exported PNG layers and original SQLite DB.
"""
import asyncio
import base64
import inspect
import json
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.models import GeneratedVideo, User
from app.services.studio_store import store_layers
from app.web.routes.api_routes import PublishVideoRequest, publish_video_endpoint
from app.web.routes.posts import _review_url, post_detail_view
from app.web.routes.videos import videos_view


POST_ID = 6874
VIDEO_ID = 849


def real_request(path):
    parsed = urlparse(path)
    return Request({"type": "http", "method": "GET", "scheme": "http",
                    "server": ("127.0.0.1", 8000), "path": parsed.path,
                    "query_string": parsed.query.encode(), "headers": []})


def verify_untimed_layers():
    project = json.loads((ROOT / "data/studio/projects/6874.json").read_text(encoding="utf-8"))
    exported = ROOT / "data/outputs/layers_1796480773600"
    layers = []
    for index, obj in enumerate(project["objects"]):
        png = exported / f"layer_{index:02d}.png"
        assert png.is_file(), f"Missing original exported layer {png}"
        layers.append({"png": "data:image/png;base64," + base64.b64encode(png.read_bytes()).decode(),
                       "start": obj.get("inewStart", 0), "end": obj.get("inewEnd")})
    with tempfile.TemporaryDirectory(prefix="inew_real_layers_") as folder:
        stored = store_layers(layers, 1080, 1920, Path(folder))
        permanent = [layer for obj, layer in zip(project["objects"], stored) if obj.get("inewEnd") is None]
        assert permanent and all(layer["end"] is None for layer in permanent), (
            f"Untimed saved layers were capped: {[layer['end'] for layer in permanent]}"
        )
        timed = [(obj, layer) for obj, layer in zip(project["objects"], stored) if obj.get("inewEnd") is not None]
        assert all(abs(layer["end"] - obj["inewEnd"]) <= .0051 for obj, layer in timed)
        print(f"REAL_STUDIO_LAYERS={len(stored)} UNTIMED_WITHOUT_CAP={len(permanent)} TIMED_PRESERVED={len(timed)}")


def post_view(db, user, post_id, video_id=None):
    request = real_request(f"/posts/{post_id}" + (f"?video_id={video_id}" if video_id else ""))
    kwargs = {"post_id": post_id, "request": request, "msg": None, "err": None, "user": user, "db": db}
    if "video_id" in inspect.signature(post_detail_view).parameters:
        kwargs["video_id"] = video_id
    return post_detail_view(**kwargs)


def verify_selection(db, user):
    selected = db.query(GeneratedVideo).filter_by(id=VIDEO_ID, raw_post_id=POST_ID, status="ready").one()
    response = post_view(db, user, POST_ID, VIDEO_ID)
    assert response.context["latest_video"].id == VIDEO_ID, (
        f"Requested video {VIDEO_ID}; review selected {response.context['latest_video'].id}"
    )
    html = response.body.decode()
    selected_path = json.dumps(selected.file_path, ensure_ascii=False)
    assert re.search(r"let currentRemixVideoPath\s*=\s*" + re.escape(selected_path), html)
    assert re.search(r"let currentVideoId\s*=\s*849\s*;", html), "Publish selection lost library video ID"
    actions = re.findall(r'<form[^>]+action="([^"]+)"', html)
    post_actions = [url for url in actions if url.startswith(f"/posts/{POST_ID}/")]
    assert post_actions and all(parse_qs(urlparse(url).query).get("video_id") == [str(VIDEO_ID)] for url in post_actions), (
        f"Review/save actions lost selected video: {post_actions}"
    )
    assert _review_url(db, POST_ID, VIDEO_ID) == f"/posts/{POST_ID}?video_id={VIDEO_ID}"
    assert _review_url(db, POST_ID) == f"/posts/{POST_ID}"
    print(f"SELECTED_REVIEW_VIDEO={VIDEO_ID} POST={POST_ID} SELECTED_PUBLISH_PATH_MATCHES=True FORMS_KEEP_SELECTION={len(post_actions)}")
    latest = db.query(GeneratedVideo).filter_by(raw_post_id=POST_ID, status="ready").order_by(GeneratedVideo.id.desc()).first()
    assert post_view(db, user, POST_ID).context["latest_video"].id == latest.id
    print(f"DEFAULT_REVIEW_STILL_SELECTS_LATEST={latest.id}")
    different = db.query(GeneratedVideo).filter(GeneratedVideo.raw_post_id != POST_ID,
                                              GeneratedVideo.raw_post_id.is_not(None),
                                              GeneratedVideo.status == "ready").first()
    assert different is not None, "Need an existing video from another actual post"
    try:
        post_view(db, user, POST_ID, different.id)
    except HTTPException as error:
        assert error.status_code == 404
    else:
        raise AssertionError("Review accepted a video from another actual post")
    print(f"CROSS_POST_REVIEW_REJECTED=404 EXISTING_OTHER_VIDEO={different.id}")
    library = videos_view(request=real_request("/videos"), tab="generated", media="all", state="all",
                          source_id=None, page=1, user=user, db=db)
    links = re.findall(r'href="(/posts/\d+\?video_id=\d+)"', library.body.decode())
    assert links, "Library Duyet links omit selected video_id"
    for url in links:
        post_id = int(urlparse(url).path.rsplit("/", 1)[-1])
        video_id = int(parse_qs(urlparse(url).query)["video_id"][0])
        assert db.query(GeneratedVideo).filter_by(id=video_id, raw_post_id=post_id).count() == 1
    print(f"REAL_LIBRARY_REVIEW_LINKS_WITH_CORRECT_POST_VIDEO={len(links)}")


async def verify_publish_validation(db, user):
    selected = db.query(GeneratedVideo).filter_by(id=VIDEO_ID, raw_post_id=POST_ID).one()
    different = db.query(GeneratedVideo).filter(GeneratedVideo.raw_post_id != POST_ID,
                                              GeneratedVideo.raw_post_id.is_not(None),
                                              GeneratedVideo.status == "ready").first()
    for video_id, video_path, expected in (
        (different.id, selected.file_path, 404),
        (VIDEO_ID, different.file_path, 422),
        (VIDEO_ID, selected.file_path, 400),
    ):
        # Empty target IDs unconditionally prevent the original endpoint from
        # dispatching to any external channel, even before the regression fix.
        request = PublishVideoRequest(post_id=POST_ID, video_id=video_id,
                                      video_path=video_path, target_ids=[])
        try:
            await publish_video_endpoint(request, user=user, db=db)
        except HTTPException as error:
            assert error.status_code == expected, f"video_id={video_id}: expected {expected}, got {error.status_code}"
        else:
            raise AssertionError("Publishing unexpectedly accepted no selected targets")
    print("PUBLISH_POST_VIDEO_ASSOCIATION=404 MISMATCHED_PATH=422 VALID_SELECTION_WITHOUT_TARGETS=400 NO_PUBLICATION=True")


def verify_actual_layer_render():
    from PIL import Image
    from app.services import proc
    from app.services.video_editor_service import render_layered_video

    project = json.loads((ROOT / "data/studio/projects/6874.json").read_text(encoding="utf-8"))
    obj = project["objects"][12]
    png = ROOT / "data/outputs/layers_1796480773600/layer_12.png"
    audio = ROOT / "data/outputs/one_click_recovery_component_check/actual-tts-excerpt.mp3"
    assert not obj.get("inewAutoGenerated") and obj.get("inewEnd") is None and audio.is_file()
    with tempfile.TemporaryDirectory(prefix="inew_real_layer_render_") as folder:
        folder = Path(folder)
        layers = store_layers([{"png": "data:image/png;base64," + base64.b64encode(png.read_bytes()).decode(),
                                "start": obj["inewStart"], "end": obj["inewEnd"],
                                "x": int(obj["left"]), "y": int(obj["top"])}], 1080, 1920, folder / "layers")
        video = render_layered_video([str(ROOT / "data/studio_to_video.png")], str(audio),
                                     folder / "actual-studio-layer.mp4", layers=layers)
        result = proc.run([proc.FFPROBE_BIN, "-v", "error", "-show_entries",
                           "format=duration:stream=codec_name,codec_type", "-of", "json", str(video)])
        assert result.returncode == 0, result.stderr
        probe = json.loads(result.stdout)
        assert {s["codec_type"]: s["codec_name"] for s in probe["streams"]} == {"video": "h264", "audio": "aac"}
        assert 4.8 < float(probe["format"]["duration"]) < 5.3
        frame = folder / "last-frame.png"
        result = proc.run([proc.FFMPEG_BIN, "-v", "error", "-y", "-ss", "4.6", "-i", str(video),
                           "-frames:v", "1", str(frame)])
        assert result.returncode == 0, result.stderr
        with Image.open(frame) as actual:
            red, green, blue = actual.convert("RGB").getpixel((100, 100))
        assert red > green * 2 and red > blue * 2, f"Saved red header missing from final frame: {(red, green, blue)}"
        print(f"ACTUAL_STUDIO_LAYER_RENDER=H264_AAC DURATION={probe['format']['duration']} FINAL_FRAME_SAVED_HEADER_RGB={red},{green},{blue}")


def main():
    engine = create_engine(f"sqlite:///file:{(ROOT / 'data/ak_news.db').as_posix()}?mode=ro&uri=true")
    failures = []
    with Session(engine) as db:
        db.connection().exec_driver_sql("PRAGMA query_only=ON")
        user = db.query(User).filter_by(id=1, is_active=True).one()
        for name, check in (("untimed layers", verify_untimed_layers),
                            ("library selection", lambda: verify_selection(db, user)),
                            ("publish validation", lambda: asyncio.run(verify_publish_validation(db, user)))):
            try:
                check()
            except Exception as error:
                failures.append(name)
                print(f"FAIL {name}: {type(error).__name__}: {error}")
    engine.dispose()
    if failures:
        raise SystemExit(1)
    if "--render" in sys.argv:
        verify_actual_layer_render()
    print("STUDIO_LIBRARY_REAL_DATA_REGRESSION_CHECKS_PASSED DATABASE_READ_ONLY=True")


if __name__ == "__main__":
    main()
