#!/usr/bin/env python3
"""
Tier 4: Real-World Newsroom Production Scenarios for iNew (TEST_INFRA.md Scenarios 1-6).

Zero-Mocking Policy:
- Zero unittest.mock, zero fake byte literals, zero dummy placeholder files.
- Exercises live external services (VnExpress RSS, trafilatura/bs4, edge-tts,
  keyless Pollinations LLM, Bing/DDG image search) and bundled FFmpeg/FFprobe.
- Always run with `-B` / `PYTHONDONTWRITEBYTECODE=1`.
"""
import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import base64
import hashlib
import io
import json
import sqlite3
import subprocess
import time
import unittest
import zipfile
from pathlib import Path
from PIL import Image

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent
for _p in (str(E2E_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from e2e_harness import (  # noqa: E402
    FFMPEG_BIN,
    IsolatedServer,
    assert_valid_audio,
    assert_valid_image,
    assert_valid_srt,
    assert_valid_video,
    copy_sample_photos,
    find_forbidden_pyc,
    run_isolated_json,
    scan_cleanroom_symmetry,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _seed_post_sqlite(
    db_path: Path,
    title: str,
    original_text: str,
    edited_text: str = "",
    article_text: str = "",
    status: str = "new",
    workflow_status: str = "claimed",
    source_url: str = "https://vnexpress.net/scenario-test.html",
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            """
            INSERT INTO raw_posts (
                source_url, title, original_text, edited_text, article_text,
                status, workflow_status, is_source_edited, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                source_url,
                title,
                original_text,
                edited_text or None,
                article_text or None,
                status,
                workflow_status,
                now_str,
                now_str,
            ),
        )
        post_id = int(cur.lastrowid)
        conn.commit()
        return post_id
    finally:
        conn.close()


def _attach_media_sqlite(
    db_path: Path,
    post_id: int,
    file_path: str,
    media_type: str = "photo",
    origin: str = "source",
) -> int:
    p = Path(file_path)
    fsize = p.stat().st_size if p.is_file() else 0
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            """
            INSERT INTO media_items (
                raw_post_id, media_type, file_path, file_size_bytes, origin, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (post_id, media_type, file_path, fsize, origin, now_str),
        )
        mid = int(cur.lastrowid)
        conn.commit()
        return mid
    finally:
        conn.close()


def _ensure_publish_target_sqlite(db_path: Path, platform: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT id FROM publish_targets WHERE platform = ? AND is_active = 1 LIMIT 1",
            (platform,),
        ).fetchone()
        if row:
            return int(row[0])
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            """
            INSERT INTO publish_targets (platform, name, target_id, is_active, created_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (platform, f"Scenario {platform.title()}", f"scenario_{platform}", now_str),
        )
        tid = int(cur.lastrowid)
        conn.commit()
        return tid
    finally:
        conn.close()


class TestTier4RealWorldScenarios(unittest.TestCase):
    """6 End-to-End Real-World Newsroom Production Scenarios."""

    def test_scenario_1_live_newsroom_rss_to_video(self):
        """
        Scenario 1: Live Newsroom RSS-to-Video Production
        Fresh isolated server -> login -> live RSS sync (vnexpress.net) -> fetch full article ->
        extract Vietnamese voiceover -> synthesize real audio (edge-tts) -> attach real photos ->
        POST /api/produce-video -> verify .mp4, .srt, HUONG_DAN_CAPCUT.txt, and /media/download.
        """
        with IsolatedServer(copy_db=False, startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=150.0))
            try:
                sync_resp = http.post("/sources/sync-rss", timeout=90.0)
                self.assertIn(sync_resp.status_code, (200, 303))

                feed_resp = http.get("/feed")
                self.assertEqual(feed_resp.status_code, 200)

                conn = sqlite3.connect(str(srv.db_path))
                try:
                    candidates = conn.execute(
                        """
                        SELECT id, source_url
                        FROM raw_posts
                        WHERE source_url IS NOT NULL AND source_url != ''
                        ORDER BY CASE WHEN source_url LIKE '%vnexpress.net%' THEN 0 ELSE 1 END, id DESC
                        LIMIT 6
                        """
                    ).fetchall()
                finally:
                    conn.close()
                self.assertGreater(len(candidates), 0, "No RSS posts ingested from live feeds")

                post_id = None
                for pid, _url in candidates:
                    fa = http.post(f"/api/posts/{pid}/fetch-article", timeout=60.0)
                    if fa.status_code == 200 and fa.json().get("ok"):
                        post_id = pid
                        break
                self.assertIsNotNone(post_id, "Failed to extract full article text from live RSS items")

                ext = http.post(
                    "/api/ai/extract-voiceover",
                    json={"post_id": post_id, "save_to_post": True},
                )
                self.assertEqual(ext.status_code, 200, ext.text)
                voiceover = (ext.json().get("voiceover") or "").strip()
                self.assertGreater(len(voiceover), 20)

                # Trim voiceover to a crisp newsroom bulletin so TTS + Ken Burns run swiftly and cleanly
                bulletin_words = voiceover.split()[:45]
                bulletin_text = " ".join(bulletin_words)
                conn = sqlite3.connect(str(srv.db_path))
                try:
                    conn.execute(
                        "UPDATE raw_posts SET edited_text = ? WHERE id = ?",
                        (bulletin_text, post_id),
                    )
                    conn.commit()
                finally:
                    conn.close()

                vjob = http.post(
                    "/api/voice/jobs",
                    json={
                        "text": bulletin_text,
                        "voice_key": "edge:vi-VN-HoaiMyNeural",
                        "post_id": post_id,
                    },
                )
                self.assertEqual(vjob.status_code, 200, vjob.text)
                vjob_id = vjob.json()["job_id"]

                deadline = time.monotonic() + 60.0
                vstate = None
                while time.monotonic() < deadline:
                    poll = http.get(f"/api/voice/jobs/{vjob_id}")
                    self.assertEqual(poll.status_code, 200)
                    vstate = poll.json()["job"]
                    if vstate["status"] in ("done", "failed"):
                        break
                    time.sleep(0.5)
                self.assertIsNotNone(vstate)
                self.assertEqual(vstate["status"], "done", f"Voice job failed: {vstate}")

                vaudio = http.get(f"/api/voice/jobs/{vjob_id}/audio")
                self.assertEqual(vaudio.status_code, 200)
                vaudio_file = srv.temp_dir / "s1_voiceover.mp3"
                vaudio_file.write_bytes(vaudio.content)
                assert_valid_audio(vaudio_file, min_duration=1.0, check_non_silent=True)

                photos = copy_sample_photos(srv.data_dir / "raw_media" / str(post_id), count=2)
                for ph in photos:
                    _attach_media_sqlite(srv.db_path, post_id, str(ph), media_type="photo")

                prod = http.post(
                    "/api/produce-video",
                    json={
                        "post_id": post_id,
                        "theme": "red",
                        "voice": "edge:vi-VN-HoaiMyNeural",
                        "language": "vi",
                        "aspect_ratio": "9:16",
                    },
                    timeout=180.0,
                )
                self.assertEqual(prod.status_code, 200, prod.text)
                pdata = prod.json()
                self.assertTrue(pdata.get("ok"), f"produce-video failed: {pdata}")

                mp4_path = Path(pdata["file_path"])
                srt_path = Path(pdata["subtitles_srt"])
                capcut_path = Path(pdata["capcut_guide"])

                assert_valid_video(mp4_path, require_audio=True, min_duration=1.0, check_non_silent=True)
                assert_valid_srt(srt_path)
                self.assertTrue(capcut_path.is_file())
                self.assertEqual(capcut_path.name, "HUONG_DAN_CAPCUT.txt")
                self.assertGreater(len(capcut_path.read_text(encoding="utf-8").strip()), 20)

                dl = http.get(pdata["video_url"], timeout=60.0)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(_sha256_bytes(dl.content), _sha256_file(mp4_path))
            finally:
                http.close()

    def test_scenario_2_smart_video_remix_with_subtitles(self):
        """
        Scenario 2: Smart Video Remix with Burned Subtitles & Script
        Isolated server with real post + real source video (produced via ffmpeg from real copied photos
        + real edge-tts audio) -> POST /api/remix-video -> verify video_path, srt_path,
        duration_seconds > 0, assert_valid_video, assert_valid_srt, and /media/download.
        """
        with IsolatedServer(copy_db=False, startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=180.0))
            try:
                photos = copy_sample_photos(srv.temp_dir / "s2_src", count=1)
                photo_path = photos[0]
                seed_audio = srv.data_dir / "voices" / "s2_seed_voice.mp3"
                source_mp4 = srv.data_dir / "raw_media" / "s2_source_clip.mp4"

                synth = run_isolated_json(
                    f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file

async def run():
    ok = await synthesize_to_file(
        "Cảnh quay thực tế ghi nhận tại hiện trường vào sáng nay.",
        "edge:vi-VN-NamMinhNeural",
        Path({str(seed_audio)!r}),
    )
    print(json.dumps({{"ok": ok}}))

asyncio.run(run())
""",
                    srv.temp_dir,
                    copy_db=False,
                )
                self.assertTrue(synth["ok"])
                assert_valid_audio(seed_audio, min_duration=0.5, check_non_silent=True)

                ff = subprocess.run(
                    [
                        str(FFMPEG_BIN),
                        "-y",
                        "-loop", "1",
                        "-i", str(photo_path),
                        "-i", str(seed_audio),
                        "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                        "-c:v", "libx264",
                        "-tune", "stillimage",
                        "-c:a", "aac",
                        "-shortest",
                        str(source_mp4),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                self.assertEqual(ff.returncode, 0, ff.stderr)
                assert_valid_video(source_mp4, require_audio=True, min_duration=0.5, check_non_silent=True)

                news_text = (
                    "Bản tin thời sự tổng hợp: Giao thông khu vực trung tâm thông thoáng nhờ giải pháp "
                    "điều tiết thông minh bằng camera trí tuệ nhân tạo trong giờ cao điểm."
                )
                post_id = _seed_post_sqlite(
                    srv.db_path,
                    title="Điều tiết giao thông bằng AI tại trung tâm",
                    original_text=news_text,
                    edited_text=news_text,
                )
                _attach_media_sqlite(srv.db_path, post_id, str(source_mp4), media_type="video")

                remix = http.post(
                    "/api/remix-video",
                    json={
                        "post_id": post_id,
                        "language": "vi",
                        "aspect_ratio": "9:16",
                        "voice": "edge:vi-VN-HoaiMyNeural",
                    },
                    timeout=180.0,
                )
                self.assertEqual(remix.status_code, 200, remix.text)
                rdata = remix.json()
                self.assertTrue(rdata.get("ok"), f"remix-video failed: {rdata}")
                self.assertTrue(rdata.get("success"))
                self.assertIn("video_path", rdata)
                self.assertIn("srt_path", rdata)
                self.assertGreater(float(rdata.get("duration_seconds") or 0.0), 0.0)

                out_mp4 = Path(rdata["video_path"])
                out_srt = Path(rdata["srt_path"])
                assert_valid_video(out_mp4, require_audio=True, min_duration=1.0, check_non_silent=True)
                assert_valid_srt(out_srt)

                dl = http.get(rdata["video_url"], timeout=60.0)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(_sha256_bytes(dl.content), _sha256_file(out_mp4))
            finally:
                http.close()

    def test_scenario_3_web_image_search_to_layered_editor(self):
        """
        Scenario 3: Live Web Image Search -> Layered Video Editor
        Live Bing/DDG image search -> download valid image -> /api/voice/preview ->
        /api/video-editor/render with overlay layers -> verify output .mp4 and /media/download.
        """
        with IsolatedServer(copy_db=False, startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=150.0))
            try:
                search_resp = http.post(
                    "/api/image-search",
                    json={"query": "Ho Chi Minh City skyline Vietnam", "engines": ["bing", "duckduckgo"], "max_results": 12},
                    timeout=45.0,
                )
                self.assertEqual(search_resp.status_code, 200, search_resp.text)
                results = search_resp.json().get("results") or []
                self.assertGreater(len(results), 0)

                img_path = None
                for cand in results[:6]:
                    url = cand.get("image_url")
                    if not url:
                        continue
                    dl = http.post("/api/image-search/download", json={"image_url": url}, timeout=30.0)
                    if dl.status_code == 200 and dl.json().get("ok"):
                        p = Path(dl.json()["file_path"])
                        try:
                            assert_valid_image(p, min_bytes=500)
                            img_path = p
                            break
                        except AssertionError:
                            continue
                self.assertIsNotNone(img_path, "No downloadable valid image from live search")

                prev_resp = http.post(
                    "/api/voice/preview",
                    json={
                        "voice_key": "edge:vi-VN-HoaiMyNeural",
                        "text": "Thành phố Hồ Chí Minh đẩy mạnh phát triển đô thị xanh bền vững.",
                    },
                    timeout=60.0,
                )
                self.assertEqual(prev_resp.status_code, 200, prev_resp.text)
                prev_mp3 = srv.data_dir / "outputs" / "s3_preview.mp3"
                prev_mp3.write_bytes(prev_resp.content)
                assert_valid_audio(prev_mp3, min_duration=0.5, check_non_silent=True)

                # Build a real RGBA overlay badge from a real copied news photo (encoded PNG data URI)
                badge_src = copy_sample_photos(srv.temp_dir / "s3_badge", count=1)[0]
                with Image.open(badge_src) as badge_img:
                    badge = badge_img.convert("RGBA").resize((440, 110))
                    buf = io.BytesIO()
                    badge.save(buf, format="PNG")
                badge_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

                ren = http.post(
                    "/api/video-editor/render",
                    json={
                        "image_paths": [str(img_path)],
                        "voiceover_path": str(prev_mp3),
                        "aspect_ratio": "9:16",
                        "header_text": "TIN TỨC 24H",
                        "footer_text": "iNew Studio",
                        "theme": "blue",
                        "layers": [
                            {"data": badge_uri, "x": 60, "y": 200, "width": 440, "height": 110, "start": 0, "end": 15}
                        ],
                    },
                    timeout=120.0,
                )
                self.assertEqual(ren.status_code, 200, ren.text)
                rdata = ren.json()
                self.assertTrue(rdata.get("ok"))
                self.assertGreater(float(rdata.get("duration_seconds") or 0.0), 0.5)

                out_mp4 = Path(rdata["file_path"])
                assert_valid_video(out_mp4, require_audio=True, min_duration=0.5, check_non_silent=True)

                dl_vid = http.get(rdata["video_url"], timeout=60.0)
                self.assertEqual(dl_vid.status_code, 200)
                self.assertEqual(_sha256_bytes(dl_vid.content), _sha256_file(out_mp4))
            finally:
                http.close()

    def test_scenario_4_voice_queue_to_lipsync_pip_composite(self):
        """
        Scenario 4: Voice Studio Async Job Queue -> Talking Photo Lip-Sync & PIP Composite
        Login -> POST /api/voice/jobs -> poll GET /api/voice/jobs/{id} until done ->
        verify audio -> upload real avatar -> POST /api/lipsync/render -> poll ->
        POST /api/lipsync/composite -> verify final .mp4 via assert_valid_video.
        """
        with IsolatedServer(copy_db=False, startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=150.0))
            try:
                vjob = http.post(
                    "/api/voice/jobs",
                    json={
                        "text": "Chào mừng quý vị đến với chuyên mục công nghệ và đời sống của iNew.",
                        "voice_key": "edge:vi-VN-HoaiMyNeural",
                    },
                )
                self.assertEqual(vjob.status_code, 200, vjob.text)
                vjob_id = vjob.json()["job_id"]

                deadline = time.monotonic() + 60.0
                vstatus = None
                while time.monotonic() < deadline:
                    r = http.get(f"/api/voice/jobs/{vjob_id}")
                    self.assertEqual(r.status_code, 200)
                    vstatus = r.json()["job"]
                    if vstatus["status"] in ("done", "failed"):
                        break
                    time.sleep(0.5)
                self.assertEqual(vstatus["status"], "done", f"Voice job failed: {vstatus}")

                audio_resp = http.get(f"/api/voice/jobs/{vjob_id}/audio")
                self.assertEqual(audio_resp.status_code, 200)
                job_audio = srv.data_dir / "voices" / f"s4_job_{vjob_id}.mp3"
                job_audio.write_bytes(audio_resp.content)
                assert_valid_audio(job_audio, min_duration=1.0, check_non_silent=True)

                avatar_photo = copy_sample_photos(srv.temp_dir / "s4_photos", count=1)[0]
                bg_photos = copy_sample_photos(srv.data_dir / "outputs" / "s4_lipsync_bg", count=2)
                bg_photo = bg_photos[1] if len(bg_photos) > 1 else bg_photos[0]

                with open(avatar_photo, "rb") as fh:
                    up = http.post(
                        "/api/lipsync/avatars/upload",
                        files={"file": (avatar_photo.name, fh, "image/jpeg")},
                        data={"name": "MC Thời Sự"},
                    )
                self.assertEqual(up.status_code, 200, up.text)
                avatar_id = up.json()["avatar"]["id"]

                lren = http.post(
                    "/api/lipsync/render",
                    json={
                        "mode": "talking_photo",
                        "avatar_id": avatar_id,
                        "audio_path": str(job_audio),
                        "layout": "pip_br",
                    },
                )
                self.assertEqual(lren.status_code, 200, lren.text)
                ljob_id = lren.json()["job_id"]

                deadline2 = time.monotonic() + 60.0
                lstatus = None
                while time.monotonic() < deadline2:
                    r = http.get(f"/api/lipsync/jobs/{ljob_id}")
                    self.assertEqual(r.status_code, 200)
                    lstatus = r.json()
                    if lstatus["status"] in ("done", "failed"):
                        break
                    time.sleep(0.5)
                self.assertEqual(lstatus["status"], "done", f"Lipsync render failed: {lstatus}")
                assert_valid_video(Path(lstatus["output_path"]), require_audio=True, min_duration=1.0, check_non_silent=True)

                comp = http.post(
                    "/api/lipsync/composite",
                    json={
                        "talking_video_path": lstatus["output_path"],
                        "background_media_path": str(bg_photo),
                        "layout": "pip_br",
                        "aspect_ratio": "9:16",
                    },
                    timeout=90.0,
                )
                self.assertEqual(comp.status_code, 200, comp.text)
                cdata = comp.json()
                self.assertTrue(cdata.get("ok"))

                final_dl = http.get(cdata["video_url"], timeout=60.0)
                self.assertEqual(final_dl.status_code, 200)
                final_mp4 = srv.temp_dir / "s4_final_composite.mp4"
                final_mp4.write_bytes(final_dl.content)
                assert_valid_video(final_mp4, require_audio=True, min_duration=1.0, check_non_silent=True)
            finally:
                http.close()

    def test_scenario_5_keyless_ai_copilot_media_and_publish(self):
        """
        Scenario 5: Keyless AI Copilot + AI Media Analysis + Publish Manual Pack & Diagnostics
        Login -> live keyless pollinations /api/ai-assist + /api/ai/script-scenes ->
        POST /api/ai-media on real image -> /api/publish-video (youtube/tiktok manual pack) ->
        verify PublishLog/ActionLog, GET /support/diagnostics.zip, and GET /benchmark.
        """
        with IsolatedServer(copy_db=False, startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=120.0))
            try:
                news_body = (
                    "Chiều 26/11, Bộ Khoa học và Công nghệ công bố chương trình hỗ trợ doanh nghiệp khởi nghiệp "
                    "ứng dụng trí tuệ nhân tạo vào sản xuất nông nghiệp công nghệ cao tại Đồng bằng sông Cửu Long."
                )
                post_id = _seed_post_sqlite(
                    srv.db_path,
                    title="Ứng dụng AI trong nông nghiệp công nghệ cao",
                    original_text=news_body,
                    article_text=news_body,
                    status="approved",
                    workflow_status="approved",
                )
                photos = copy_sample_photos(srv.data_dir / "raw_media" / str(post_id), count=1)
                photo_path = photos[0]
                _attach_media_sqlite(srv.db_path, post_id, str(photo_path), media_type="photo")

                yt_id = _ensure_publish_target_sqlite(srv.db_path, "youtube")
                tt_id = _ensure_publish_target_sqlite(srv.db_path, "tiktok")

                assist = http.post(
                    "/api/ai-assist",
                    json={
                        "post_id": post_id,
                        "action": "integrated_script",
                        "language": "vi",
                        "script_length": "shorts_60s",
                        "aspect_ratio": "9:16",
                    },
                    timeout=90.0,
                )
                self.assertEqual(assist.status_code, 200, assist.text)
                assist_body = assist.json()
                self.assertTrue(assist_body.get("ok"))
                script_txt = (assist_body.get("result") or "").strip()
                self.assertTrue(script_txt)
                self.assertNotIn("Chưa cấu hình API", script_txt)
                self.assertNotIn("Lỗi kết nối tới nhà cung cấp AI", script_txt)

                scenes_resp = http.post(
                    "/api/ai/script-scenes",
                    json={"post_id": post_id, "script_text": script_txt, "aspect_ratio": "9:16"},
                    timeout=90.0,
                )
                self.assertEqual(scenes_resp.status_code, 200, scenes_resp.text)
                scenes_data = scenes_resp.json()
                self.assertTrue(scenes_data.get("ok"))
                self.assertIsInstance(scenes_data.get("scenes"), list)
                self.assertGreaterEqual(len(scenes_data["scenes"]), 1)

                aim = http.post(
                    "/api/ai-media",
                    json={"post_id": post_id, "action": "image_describe", "media_path": str(photo_path)},
                    timeout=90.0,
                )
                self.assertEqual(aim.status_code, 200, aim.text)
                aim_data = aim.json()
                self.assertIn("ok", aim_data)
                self.assertTrue(aim_data.get("job_id"))
                self.assertEqual(aim_data.get("media_path"), str(photo_path))
                if aim_data.get("ok"):
                    self.assertTrue((aim_data.get("description") or "").strip())
                else:
                    self.assertEqual(aim_data.get("status"), "failed")
                    self.assertIn("Vision/OCR", str(aim_data.get("error") or ""))

                # Produce genuine MP4 for publishing using edge-tts + real photo + ffmpeg
                voice_mp3 = srv.data_dir / "voices" / "s5_pub_voice.mp3"
                pub_mp4 = srv.data_dir / "outputs" / "s5_pub_video.mp4"
                synth = run_isolated_json(
                    f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file

async def run():
    ok = await synthesize_to_file(
        "Ứng dụng trí tuệ nhân tạo trong nông nghiệp công nghệ cao.",
        "edge:vi-VN-HoaiMyNeural",
        Path({str(voice_mp3)!r}),
    )
    print(json.dumps({{"ok": ok}}))

asyncio.run(run())
""",
                    srv.temp_dir,
                    copy_db=False,
                )
                self.assertTrue(synth["ok"])
                ff = subprocess.run(
                    [
                        str(FFMPEG_BIN),
                        "-y",
                        "-loop", "1",
                        "-i", str(photo_path),
                        "-i", str(voice_mp3),
                        "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                        "-c:v", "libx264",
                        "-tune", "stillimage",
                        "-c:a", "aac",
                        "-shortest",
                        str(pub_mp4),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                self.assertEqual(ff.returncode, 0, ff.stderr)
                assert_valid_video(pub_mp4, require_audio=True, min_duration=0.3, check_non_silent=True)

                pub = http.post(
                    "/api/publish-video",
                    json={
                        "post_id": post_id,
                        "video_rel_path": "outputs/s5_pub_video.mp4",
                        "target_ids": [yt_id, tt_id],
                        "script_data": {"hook_title": "AI Nông Nghiệp Công Nghệ Cao"},
                    },
                )
                self.assertEqual(pub.status_code, 200, pub.text)
                pub_data = pub.json()
                self.assertTrue(pub_data.get("ok"))
                self.assertEqual(len(pub_data["results"]), 2)
                for res in pub_data["results"]:
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["status"], "manual_ready")

                conn = sqlite3.connect(str(srv.db_path))
                try:
                    pub_count = conn.execute(
                        "SELECT COUNT(*) FROM publish_logs WHERE raw_post_id = ? AND status = 'manual_ready'",
                        (post_id,),
                    ).fetchone()[0]
                    act_rows = conn.execute(
                        "SELECT action FROM action_logs WHERE entity_type = 'raw_post' AND entity_id = ?",
                        (post_id,),
                    ).fetchall()
                finally:
                    conn.close()
                self.assertEqual(pub_count, 2)
                actions = {r[0] for r in act_rows}
                self.assertIn("ai_assist", actions)
                self.assertIn("ai_media", actions)

                diag = http.get("/support/diagnostics.zip")
                self.assertEqual(diag.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(diag.content)) as zf:
                    self.assertIn("diagnostics.json", zf.namelist())

                bench = http.get("/benchmark")
                self.assertEqual(bench.status_code, 200)
            finally:
                http.close()

    def test_scenario_6_cleanroom_entrypoint_and_hygiene_audit(self):
        """
        Scenario 6: Full Clean-Room Entrypoint, Unified Data Root & Hygiene Verification
        Launch IsolatedServer(entrypoint="main") -> verify /health/live, /health/ready,
        INEW_PORT / INEW_DATA_DIR unification -> verify scan_cleanroom_symmetry(),
        find_forbidden_pyc() == [], and 0 mock/dummy files in data/outputs/ or D:\\AK_News_Data\\.
        """
        with IsolatedServer(copy_db=False, entrypoint="main", startup_timeout=40.0) as srv:
            http = srv.login_admin(srv.client(timeout=30.0))
            try:
                live = http.get("/health/live")
                self.assertEqual(live.status_code, 200)
                self.assertEqual(live.json().get("status"), "ok")

                ready = http.get("/health/ready")
                self.assertEqual(ready.status_code, 200)
                self.assertEqual(ready.json().get("status"), "ready")

                self.assertNotEqual(srv.port, 8000)
                self.assertTrue(srv.db_path.is_file())
                self.assertGreater(srv.db_path.stat().st_size, 0)

                diag = http.get("/support/diagnostics.zip")
                self.assertEqual(diag.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(diag.content)) as zf:
                    diag_json = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                self.assertEqual(Path(diag_json["data_dir"]).resolve(), srv.data_dir.resolve())
            finally:
                http.close()

        sym = scan_cleanroom_symmetry()
        self.assertEqual(sym["missing"], [], f"Missing in source/app: {sym['missing']}")
        self.assertEqual(sym["extra"], [], f"Extra in source/app: {sym['extra']}")
        self.assertEqual(sym["mismatched"], [], f"SHA-256 mismatch: {sym['mismatched']}")
        self.assertEqual(find_forbidden_pyc(REPO_ROOT), [])

        # Audit data/outputs/ and D:\AK_News_Data\ for mock/dummy artifacts or 0-byte media files
        forbidden_tokens = ("mock", "dummy", "empty_synth", "fallback_lavfi")
        media_exts = {".mp4", ".mp3", ".png", ".jpg", ".jpeg", ".wav"}
        bad_files: list[str] = []

        for scan_root in (REPO_ROOT / "data" / "outputs", Path("D:/AK_News_Data")):
            if not scan_root.is_dir():
                continue
            for f in scan_root.rglob("*"):
                if not f.is_file():
                    continue
                lower_name = f.name.lower()
                if any(tok in lower_name for tok in forbidden_tokens):
                    bad_files.append(f"mock/dummy filename: {f}")
                elif f.suffix.lower() in media_exts and f.stat().st_size == 0:
                    bad_files.append(f"0-byte media file: {f}")

        self.assertEqual(
            bad_files,
            [],
            "Forbidden mock/dummy or 0-byte media files found on disk:\n" + "\n".join(bad_files[:30]),
        )


if __name__ == "__main__":
    unittest.main()
