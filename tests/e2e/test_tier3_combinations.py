#!/usr/bin/env python3
"""
Tier 3: Pairwise Cross-Feature Combination E2E Tests for iNew (F1-F10).

Zero-Mocking Policy:
- Zero unittest.mock, zero fake byte literals, zero dummy placeholder files.
- All runs execute inside isolated temp directories and ephemeral TCP ports.
- Always run with `-B` / `PYTHONDONTWRITEBYTECODE=1`.
"""
import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from urllib.parse import quote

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
    source_url: str = "https://vnexpress.net/tin-tuc-test.html",
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            """
            INSERT INTO raw_posts (
                source_url, title, original_text, edited_text, article_text,
                status, workflow_status, is_source_edited, fetched_at, has_media,
                media_count, is_source_deleted, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, 0, ?, ?)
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
                raw_post_id, media_type, file_path, file_size, origin, sort_order, created_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (post_id, media_type, file_path, fsize, origin, now_str),
        )
        mid = int(cur.lastrowid)
        conn.commit()
        return mid
    finally:
        conn.close()


def _ensure_publish_target_sqlite(db_path: Path, platform: str = "youtube") -> int:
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
            INSERT INTO publish_targets (platform, name, target_id, extra_config, is_active, created_at, updated_at)
            VALUES (?, ?, ?, '{"publish_mode":"manual"}', 1, ?, ?)
            """,
            (platform, f"E2E {platform.title()} Manual Pack", f"e2e_{platform}_target", now_str, now_str),
        )
        tid = int(cur.lastrowid)
        conn.commit()
        return tid
    finally:
        conn.close()


class TestTier3ConfigSymmetryAndStorage(unittest.TestCase):
    """Pairwise tests for F1+F2 and F2+F3."""

    def test_01_f1_f2_isolated_data_root_db_unification_and_symmetry(self):
        """F1 + F2: DATA_ROOT_PATH & DATABASE_URL unification + app/<->source/app/ symmetry + 0 .pyc."""
        with tempfile.TemporaryDirectory(prefix="inew_t3_f1f2_") as td:
            tmp_path = Path(td)
            snippet = """
import json
from pathlib import Path
from sqlalchemy import inspect
from app.config import settings
from app.database import engine
from app.init_db import init_db

init_db()
tables = sorted(inspect(engine).get_table_names())
print(json.dumps({
    "data_dir": str(settings.data_dir.resolve()),
    "database_url": settings.DATABASE_URL,
    "db_exists": (settings.data_dir / "ak_news.db").is_file(),
    "db_size": (settings.data_dir / "ak_news.db").stat().st_size,
    "tables": tables,
}))
"""
            res = run_isolated_json(snippet, tmp_path, copy_db=False, timeout=60)
            expected_data = (tmp_path / "data").resolve()
            self.assertEqual(Path(res["data_dir"]), expected_data)
            self.assertIn(expected_data.as_posix(), res["database_url"])
            self.assertTrue(res["db_exists"])
            self.assertGreater(res["db_size"], 0)
            for tbl in ("raw_posts", "source_channels", "users", "generated_videos", "publish_targets"):
                self.assertIn(tbl, res["tables"])

            sym = scan_cleanroom_symmetry()
            self.assertEqual(sym["missing"], [], f"Missing files in source/app: {sym['missing']}")
            self.assertEqual(sym["extra"], [], f"Extra files in source/app: {sym['extra']}")
            self.assertEqual(sym["mismatched"], [], f"Mismatched SHA-256: {sym['mismatched']}")
            self.assertGreaterEqual(sym["total_checked"], 100)

    def test_02_f2_f3_media_download_data_root_sha256_and_traversal_block(self):
        """F2 + F3: Real media under isolated settings.data_dir served via both download routes; traversal blocked."""
        with IsolatedServer(copy_db=False) as srv:
            http = srv.login_admin()
            try:
                target_dir = srv.data_dir / "final_outputs" / "post_777"
                photos = copy_sample_photos(target_dir, count=1)
                photo_path = photos[0]
                expected_sha = _sha256_file(photo_path)
                rel_path = photo_path.relative_to(srv.data_dir).as_posix()

                for route in ("/media/download", "/api/media/download"):
                    resp = http.get(route, params={"path": rel_path})
                    self.assertEqual(resp.status_code, 200, f"{route} failed: {resp.text}")
                    self.assertTrue(resp.headers.get("content-type", "").startswith("image/"))
                    self.assertEqual(_sha256_bytes(resp.content), expected_sha)

                for bad_path in ("../../.env", "..%2f..%2f.env", "..\\app\\config.py"):
                    for route in ("/media/download", "/api/media/download"):
                        bad = http.get(route, params={"path": bad_path})
                        self.assertIn(
                            bad.status_code,
                            (400, 403, 404),
                            f"Traversal {bad_path!r} on {route} returned {bad.status_code}",
                        )
                        self.assertNotIn("SECRET_KEY", bad.text)
            finally:
                http.close()


class TestTier3IngestionAIAndMedia(unittest.TestCase):
    """Pairwise tests for F3+F4, F4+F6, F5+F6, and F6+F7 against a shared isolated server."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, startup_timeout=40.0)
        cls.server.start()
        try:
            cls.http = cls.server.login_admin(cls.server.client(timeout=90.0))
        except Exception:
            cls.server.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if getattr(cls, "http", None) is not None:
                cls.http.close()
        finally:
            if getattr(cls, "server", None) is not None:
                cls.server.stop()

    def test_03_f3_f4_rss_sync_feed_fetch_article_and_disk_usage(self):
        """F3 + F4: Authenticated /sources/sync-rss -> /feed & /posts -> /api/posts/{id}/fetch-article -> disk usage."""
        sync_resp = self.http.post("/sources/sync-rss", timeout=90.0)
        self.assertIn(sync_resp.status_code, (200, 303), f"Unexpected sync status: {sync_resp.status_code}")

        feed_resp = self.http.get("/feed")
        self.assertEqual(feed_resp.status_code, 200)
        posts_resp = self.http.get("/posts")
        self.assertEqual(posts_resp.status_code, 200)

        conn = sqlite3.connect(str(self.server.db_path))
        try:
            rows = conn.execute(
                """
                SELECT id, source_url, title
                FROM raw_posts
                WHERE source_url IS NOT NULL AND source_url != ''
                ORDER BY CASE WHEN source_url LIKE '%vnexpress.net%' THEN 0 ELSE 1 END, id DESC
                LIMIT 6
                """
            ).fetchall()
        finally:
            conn.close()

        self.assertGreater(len(rows), 0, "Live RSS sync produced 0 raw_posts with source_url")

        fetched_post_id = None
        for pid, url, _title in rows:
            r = self.http.post(f"/api/posts/{pid}/fetch-article", timeout=60.0)
            self.assertEqual(r.status_code, 200)
            body = r.json()
            if body.get("ok") and body.get("success"):
                fetched_post_id = pid
                break

        self.assertIsNotNone(fetched_post_id, "None of the synced RSS articles yielded full article text")

        conn = sqlite3.connect(str(self.server.db_path))
        try:
            row = conn.execute(
                "SELECT article_status, article_text FROM raw_posts WHERE id = ?",
                (fetched_post_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "ok")
        self.assertGreaterEqual(len((row[1] or "").strip()), 80)

        disk_res = run_isolated_json(
            """
import json
from app.services import media_storage
usage = media_storage.get_disk_usage()
print(json.dumps(usage))
""",
            self.server.temp_dir,
            copy_db=False,
        )
        self.assertGreater(disk_res["total_gb"], 0)
        self.assertGreater(disk_res["free_gb"], 0)
        self.assertGreaterEqual(disk_res["used_percent"], 0)
        self.assertLessEqual(disk_res["used_percent"], 100)

    def test_04_f4_f6_post_to_ai_action_assist_and_ai_history(self):
        """F4 + F6: Real Vietnamese post -> /api/ai/action & /api/ai-assist (live keyless pollinations) -> /api/posts/{id}/ai-history."""
        article = (
            "Sáng 26/11, tại Hà Nội, Bộ Giao thông Vận tải phối hợp cùng Ủy ban nhân dân thành phố "
            "chính thức vận hành thử nghiệm tuyến đường sắt đô thị kết nối khu công nghệ cao với trung tâm, "
            "giúp rút ngắn thời gian di chuyển của hàng chục nghìn hành khách mỗi ngày xuống còn 22 phút."
        )
        post_id = _seed_post_sqlite(
            self.server.db_path,
            title="Hà Nội vận hành thử nghiệm tuyến đường sắt đô thị mới",
            original_text=article,
            article_text=article,
        )

        act_resp = self.http.post(
            "/api/ai/action",
            json={"action": "summarize", "text": article},
            timeout=90.0,
        )
        self.assertEqual(act_resp.status_code, 200, act_resp.text)
        act_data = act_resp.json()
        self.assertTrue(act_data.get("ok"))
        act_text = (act_data.get("result") or "").strip()
        self.assertTrue(act_text)
        self.assertNotIn("Chưa cấu hình API", act_text)
        self.assertNotIn("Lỗi kết nối tới nhà cung cấp AI", act_text)

        assist_resp = self.http.post(
            "/api/ai-assist",
            json={"post_id": post_id, "action": "summarize", "language": "vi"},
            timeout=90.0,
        )
        self.assertEqual(assist_resp.status_code, 200, assist_resp.text)
        assist_data = assist_resp.json()
        self.assertTrue(assist_data.get("ok"))
        assist_text = (assist_data.get("result") or "").strip()
        self.assertTrue(assist_text)
        self.assertNotIn("Chưa cấu hình API", assist_text)
        self.assertNotIn("Lỗi kết nối tới nhà cung cấp AI", assist_text)

        hist_resp = self.http.get(f"/api/posts/{post_id}/ai-history")
        self.assertEqual(hist_resp.status_code, 200)
        hist_data = hist_resp.json()
        self.assertTrue(hist_data.get("ok"))
        items = hist_data.get("items") or []
        self.assertGreaterEqual(len(items), 1)
        self.assertEqual(items[0]["text"].strip(), assist_text)

    def test_05_f5_f6_ai_media_describe_job_and_history_consistency(self):
        """F5 + F6: Real copied photo -> POST /api/ai-media -> GET /api/ai-media/jobs/{id} & /api-media-history."""
        post_id = _seed_post_sqlite(
            self.server.db_path,
            title="Kiểm tra phân tích hình ảnh thời sự",
            original_text="Ảnh hiện trường sự kiện giao thông đô thị.",
        )
        photos = copy_sample_photos(self.server.data_dir / "raw_media" / str(post_id), count=1)
        photo_path = photos[0]
        media_id = _attach_media_sqlite(self.server.db_path, post_id, str(photo_path), media_type="photo")

        resp = self.http.post(
            "/api/ai-media",
            json={
                "post_id": post_id,
                "action": "media_describe",
                "media_item_id": media_id,
                "media_path": str(photo_path),
                "prompt": "Mô tả ngắn gọn nội dung ảnh tin tức.",
            },
            timeout=90.0,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIn("ok", body)
        job_id = body.get("job_id")
        self.assertTrue(job_id)
        self.assertEqual(body.get("media_path"), str(photo_path))
        if body.get("ok"):
            self.assertEqual(body.get("status"), "completed")
            self.assertTrue((body.get("result") or "").strip())
        else:
            self.assertEqual(body.get("status"), "failed")
            self.assertIn("Vision/OCR", str(body.get("error") or ""))

        job_resp = self.http.get(f"/api/ai-media/jobs/{job_id}")
        self.assertEqual(job_resp.status_code, 200)
        job_data = job_resp.json()["job"]
        self.assertEqual(job_data["id"], job_id)
        self.assertEqual(job_data["status"], body["status"])
        self.assertEqual(job_data["result"], body["result"])
        self.assertEqual(job_data["error"], body["error"])
        self.assertEqual(job_data["media_path"], str(photo_path))

        hist_resp = self.http.get(f"/api/posts/{post_id}/ai-media-history")
        self.assertEqual(hist_resp.status_code, 200)
        hist = hist_resp.json()
        self.assertTrue(hist.get("ok"))
        self.assertGreaterEqual(len(hist["items"]), 1)
        self.assertEqual(hist["items"][0]["status"], body["status"])
        self.assertEqual(hist["items"][0]["result"], body["result"])
        self.assertEqual(hist["items"][0]["error"], body["error"])
        self.assertEqual(hist["items"][0]["result_file"], str(photo_path))
        self.assertEqual(len(hist["media"]), 1)

    def test_06_f6_f7_extract_voiceover_to_voice_job_and_audio_check(self):
        """F6 + F7: /api/ai/extract-voiceover -> POST /api/voice/jobs (edge-tts) -> /api/voice/jobs/{id}/audio."""
        raw_script = (
            "# 🎙️ LỜI BÌNH KỊCH BẢN VOICE-OVER\n"
            "[00:00] *Nhạc nền nổi lên*\n"
            "- Thành phố Hồ Chí Minh đẩy mạnh chuyển đổi số trong quản lý giao thông công cộng.\n"
            "- Người dân có thể thanh toán vé xe buýt bằng thẻ căn cước gắn chip từ hôm nay.\n"
            "#tintuc #giaothong"
        )
        post_id = _seed_post_sqlite(
            self.server.db_path,
            title="Chuyển đổi số giao thông công cộng",
            original_text=raw_script,
            edited_text=raw_script,
        )

        ext_resp = self.http.post(
            "/api/ai/extract-voiceover",
            json={"post_id": post_id, "script_text": raw_script, "save_to_post": False},
        )
        self.assertEqual(ext_resp.status_code, 200, ext_resp.text)
        ext_data = ext_resp.json()
        self.assertTrue(ext_data.get("ok"))
        voiceover = (ext_data.get("voiceover") or "").strip()
        self.assertTrue(voiceover)
        self.assertNotIn("#tintuc", voiceover)

        job_resp = self.http.post(
            "/api/voice/jobs",
            json={
                "text": voiceover,
                "voice_key": "edge:vi-VN-HoaiMyNeural",
                "post_id": post_id,
            },
        )
        self.assertEqual(job_resp.status_code, 200, job_resp.text)
        job_id = job_resp.json()["job_id"]

        deadline = time.monotonic() + 60.0
        final_job = None
        while time.monotonic() < deadline:
            poll = self.http.get(f"/api/voice/jobs/{job_id}")
            self.assertEqual(poll.status_code, 200)
            final_job = poll.json()["job"]
            if final_job["status"] == "done":
                break
            if final_job["status"] == "failed":
                self.fail(f"Voice job {job_id} failed: {final_job}")
            time.sleep(0.5)
        self.assertIsNotNone(final_job)
        self.assertEqual(final_job["status"], "done", f"Voice job timed out: {final_job}")

        audio_resp = self.http.get(f"/api/voice/jobs/{job_id}/audio")
        self.assertEqual(audio_resp.status_code, 200)
        self.assertTrue(audio_resp.headers.get("content-type", "").startswith("audio/"))
        audio_out = self.server.temp_dir / f"t3_voice_{job_id}.mp3"
        audio_out.write_bytes(audio_resp.content)
        info = assert_valid_audio(audio_out, min_duration=0.5, check_non_silent=True)
        self.assertGreater(info["duration"], 0.5)


class TestTier3AudioVideoAndImagePipelines(unittest.TestCase):
    """Pairwise tests for F7+F9 (Editor & Producer), F8+F9, F3+F9, F7+F9+F3 (Lip-Sync), and F4+F3+F10."""

    def test_07_f7_f9_voice_to_layered_video_editor(self):
        """F7 + F9 (Editor): Real edge-tts audio + real copied photo -> render_layered_video -> valid MP4."""
        with tempfile.TemporaryDirectory(prefix="inew_t3_editor_") as td:
            tmp_path = Path(td)
            photos = copy_sample_photos(tmp_path / "photos", count=1)
            photo_path = photos[0]
            out_mp4 = tmp_path / "data" / "outputs" / "editor_layered.mp4"
            audio_mp3 = tmp_path / "data" / "voices" / "editor_voice.mp3"

            snippet = f"""
import asyncio, json
from pathlib import Path
from app.services import voice_studio, video_editor_service

async def run():
    ok = await voice_studio.synthesize_to_file(
        "Bản tin tổng hợp buổi trưa với nhiều thông tin kinh tế đáng chú ý.",
        "edge:vi-VN-HoaiMyNeural",
        Path({str(audio_mp3)!r}),
    )
    overlay = video_editor_service.create_editor_overlay_graphic(
        1080, 1920,
        header_text="TIN NÓNG",
        footer_text="iNew Newsroom",
        theme="red",
        output_png=Path({str(tmp_path / 'overlay.png')!r}),
    )
    rendered = video_editor_service.render_layered_video(
        source_media=[{str(photo_path)!r}],
        voiceover_audio={str(audio_mp3)!r},
        output_mp4=Path({str(out_mp4)!r}),
        aspect_ratio="9:16",
        layers=[{{"png": str(overlay), "x": 0, "y": 0, "width": 1080, "height": 1920}}],
    )
    print(json.dumps({{"tts_ok": ok, "rendered": str(rendered)}}))

asyncio.run(run())
"""
            res = run_isolated_json(snippet, tmp_path, copy_db=False, timeout=120)
            self.assertTrue(res["tts_ok"])
            assert_valid_audio(audio_mp3, min_duration=0.5, check_non_silent=True)
            vinfo = assert_valid_video(Path(res["rendered"]), require_audio=True, min_duration=0.5, check_non_silent=True)
            self.assertEqual((vinfo["width"], vinfo["height"]), (1080, 1920))

    def test_08_f7_f9_voice_to_full_video_producer_pipeline(self):
        """F7 + F9 (Producer): Real edge-tts audio + real copied photos -> produce_full_video_pipeline."""
        with tempfile.TemporaryDirectory(prefix="inew_t3_prod_") as td:
            tmp_path = Path(td)
            photos = copy_sample_photos(tmp_path / "photos", count=2)
            photo_list = [str(p) for p in photos]

            snippet = f"""
import asyncio, json
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost
from app.services.video_producer import produce_full_video_pipeline

init_db()
db = SessionLocal()
p = RawPost(
    title="Kinh tế số tăng trưởng mạnh trong quý tư",
    original_text="Thương mại điện tử và thanh toán không tiền mặt tiếp tục dẫn đầu đà tăng trưởng kinh tế số.",
)
db.add(p)
db.commit()
db.refresh(p)
pid = p.id
db.close()

async def run():
    res = await produce_full_video_pipeline(
        post_id=pid,
        script_text="Thương mại điện tử và thanh toán không tiền mặt tiếp tục tăng trưởng mạnh trong quý tư.",
        scene_images={photo_list!r},
        voice="edge:vi-VN-HoaiMyNeural",
        aspect_ratio="9:16",
        burn_subtitles=True,
    )
    print(json.dumps(res, ensure_ascii=False))

asyncio.run(run())
"""
            res = run_isolated_json(snippet, tmp_path, copy_db=False, timeout=150)
            self.assertTrue(res.get("ok"))
            self.assertTrue(res.get("success"))
            self.assertGreater(int(res.get("video_id", 0)), 0)
            assert_valid_video(Path(res["file_path"]), require_audio=True, min_duration=0.5, check_non_silent=True)
            assert_valid_srt(Path(res["subtitles_srt"]))
            capcut_path = Path(res["capcut_guide"])
            self.assertTrue(capcut_path.is_file())
            self.assertGreater(len(capcut_path.read_text(encoding="utf-8").strip()), 20)

    def test_09_f8_f9_web_image_search_download_to_flow_video(self):
        """F8 + F9: Live web_image_search + download -> /api/image-studio/create-video -> valid MP4."""
        with IsolatedServer(copy_db=False) as srv:
            http = srv.login_admin(srv.client(timeout=120.0))
            try:
                search_resp = http.post(
                    "/api/image-search",
                    json={"query": "Hanoi Vietnam Hoan Kiem lake", "engines": ["bing", "duckduckgo"], "max_results": 12},
                    timeout=45.0,
                )
                self.assertEqual(search_resp.status_code, 200, search_resp.text)
                sdata = search_resp.json()
                self.assertTrue(sdata.get("success"))
                results = sdata.get("results") or []
                self.assertGreater(len(results), 0, "Live Bing/DDG image search returned 0 results")

                downloaded_path = None
                for item in results[:6]:
                    url = item.get("image_url")
                    if not url:
                        continue
                    dl = http.post(
                        "/api/image-search/download",
                        json={"image_url": url},
                        timeout=30.0,
                    )
                    if dl.status_code == 200 and dl.json().get("ok"):
                        cand = Path(dl.json()["file_path"])
                        try:
                            assert_valid_image(cand, min_bytes=500)
                            downloaded_path = cand
                            break
                        except AssertionError:
                            continue

                self.assertIsNotNone(downloaded_path, "Could not download a valid image from top 6 live search results")

                vid_resp = http.post(
                    "/api/image-studio/create-video",
                    json={
                        "images": [str(downloaded_path)],
                        "title": "Toàn cảnh Hồ Hoàn Kiếm Hà Nội",
                        "script_text": "Hình ảnh thực tế ghi nhận tại trung tâm thủ đô Hà Nội ngày hôm nay.",
                        "voice": "edge:vi-VN-HoaiMyNeural",
                        "aspect_ratio": "9:16",
                    },
                    timeout=150.0,
                )
                self.assertEqual(vid_resp.status_code, 200, vid_resp.text)
                vdata = vid_resp.json()
                self.assertTrue(vdata.get("ok"), f"create-video failed: {vdata}")
                assert_valid_video(Path(vdata["file_path"]), require_audio=True, min_duration=0.5, check_non_silent=True)
            finally:
                http.close()

    def test_10_f3_f9_produce_video_http_db_and_media_download(self):
        """F3 + F9: POST /api/produce-video -> GeneratedVideo persisted -> GET /media/download valid MP4."""
        with IsolatedServer(copy_db=False) as srv:
            http = srv.login_admin(srv.client(timeout=150.0))
            try:
                post_id = _seed_post_sqlite(
                    srv.db_path,
                    title="Xuất bản video thời sự qua API",
                    original_text="Bản tin tổng hợp nhanh về hạ tầng giao thông trọng điểm quốc gia.",
                )
                photos = copy_sample_photos(srv.data_dir / "raw_media" / str(post_id), count=2)
                for p in photos:
                    _attach_media_sqlite(srv.db_path, post_id, str(p), media_type="photo")

                resp = http.post(
                    "/api/produce-video",
                    json={
                        "post_id": post_id,
                        "theme": "red",
                        "voice": "edge:vi-VN-HoaiMyNeural",
                        "language": "vi",
                        "aspect_ratio": "9:16",
                    },
                    timeout=150.0,
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertTrue(body.get("ok"), f"produce-video failed: {body}")
                self.assertGreater(int(body.get("video_id", 0)), 0)
                video_url = body.get("video_url") or body.get("download_url") or ""
                self.assertTrue(video_url.startswith("/media/download"))

                conn = sqlite3.connect(str(srv.db_path))
                try:
                    gv = conn.execute(
                        "SELECT id, status, output_path FROM generated_videos WHERE raw_post_id = ?",
                        (post_id,),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertIsNotNone(gv)
                self.assertEqual(gv[1], "ready")

                dl = http.get(video_url, timeout=60.0)
                self.assertEqual(dl.status_code, 200)
                dl_path = srv.temp_dir / "t3_produced_dl.mp4"
                dl_path.write_bytes(dl.content)
                assert_valid_video(dl_path, require_audio=True, min_duration=0.5, check_non_silent=True)
            finally:
                http.close()

    def test_11_f7_f9_f3_lipsync_avatar_render_and_composite(self):
        """F7 + F9 + F3: Real photo + edge-tts -> avatar upload -> lipsync render -> composite -> valid MP4."""
        with IsolatedServer(copy_db=False) as srv:
            http = srv.login_admin(srv.client(timeout=150.0))
            try:
                avatar_photo = copy_sample_photos(srv.temp_dir / "src_photos", count=1)[0]
                bg_photos = copy_sample_photos(srv.data_dir / "outputs" / "t3_lipsync_bg", count=2)
                bg_photo = bg_photos[1] if len(bg_photos) > 1 else bg_photos[0]

                with open(avatar_photo, "rb") as fh:
                    up = http.post(
                        "/api/lipsync/avatars/upload",
                        files={"file": (avatar_photo.name, fh, "image/jpeg")},
                        data={"name": "E2E MC Avatar"},
                    )
                self.assertEqual(up.status_code, 200, up.text)
                avatar_id = up.json()["avatar"]["id"]

                ren = http.post(
                    "/api/lipsync/render",
                    json={
                        "mode": "talking_photo",
                        "avatar_id": avatar_id,
                        "text": "Xin chào quý khán giả đang theo dõi bản tin nhanh.",
                        "voice": "edge:vi-VN-HoaiMyNeural",
                    },
                )
                self.assertEqual(ren.status_code, 200, ren.text)
                job_id = ren.json()["job_id"]

                deadline = time.monotonic() + 60.0
                job_res = None
                while time.monotonic() < deadline:
                    poll = http.get(f"/api/lipsync/jobs/{job_id}")
                    self.assertEqual(poll.status_code, 200)
                    job_res = poll.json()
                    if job_res["status"] == "done":
                        break
                    if job_res["status"] == "failed":
                        self.fail(f"Lipsync job {job_id} failed: {job_res}")
                    time.sleep(0.5)
                self.assertIsNotNone(job_res)
                self.assertEqual(job_res["status"], "done", f"Lipsync job timed out: {job_res}")
                self.assertGreater(job_res["duration_seconds"], 0.3)

                comp = http.post(
                    "/api/lipsync/composite",
                    json={
                        "talking_video_path": job_res["output_path"],
                        "background_media_path": str(bg_photo),
                        "layout": "pip_br",
                        "aspect_ratio": "9:16",
                    },
                    timeout=90.0,
                )
                self.assertEqual(comp.status_code, 200, comp.text)
                comp_data = comp.json()
                self.assertTrue(comp_data.get("ok"))
                self.assertGreater(comp_data["duration_seconds"], 0.3)

                dl = http.get(comp_data["video_url"], timeout=60.0)
                self.assertEqual(dl.status_code, 200)
                dl_mp4 = srv.temp_dir / "t3_lipsync_comp.mp4"
                dl_mp4.write_bytes(dl.content)
                assert_valid_video(dl_mp4, require_audio=True, min_duration=0.3, check_non_silent=True)
            finally:
                http.close()

    def test_12_f4_f3_f10_maintenance_diagnostics_benchmark_and_publish(self):
        """F4 + F3 + F10: /maintenance/run + /support/diagnostics.zip + /benchmark + /api/publish-video consistency."""
        with IsolatedServer(copy_db=False) as srv:
            http = srv.login_admin(srv.client(timeout=90.0))
            try:
                photos = copy_sample_photos(srv.temp_dir / "src_pub", count=1)
                photo_path = photos[0]
                voice_mp3 = srv.data_dir / "voices" / "t3_pub_voice.mp3"
                pub_mp4 = srv.data_dir / "outputs" / "t3_pub_video.mp4"

                synth_res = run_isolated_json(
                    f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file

async def run():
    ok = await synthesize_to_file(
        "Tin tức xuất bản đa nền tảng.",
        "edge:vi-VN-HoaiMyNeural",
        Path({str(voice_mp3)!r}),
    )
    print(json.dumps({{"ok": ok}}))

asyncio.run(run())
""",
                    srv.temp_dir,
                    copy_db=False,
                )
                self.assertTrue(synth_res["ok"])
                assert_valid_audio(voice_mp3, min_duration=0.3, check_non_silent=True)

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

                post_id = _seed_post_sqlite(
                    srv.db_path,
                    title="Xuất bản đa nền tảng iNew",
                    original_text="Nội dung bài viết sẵn sàng xuất bản.",
                    status="approved",
                    workflow_status="approved",
                )
                target_id = _ensure_publish_target_sqlite(srv.db_path, "youtube")

                conn = sqlite3.connect(str(srv.db_path))
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO generated_videos (
                            raw_post_id, hook_title, file_path, duration_seconds,
                            voice_used, status, mode, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'ready', 'manual', datetime('now'), datetime('now'))
                        """,
                        (post_id, "Xuất bản đa nền tảng", "outputs/t3_pub_video.mp4", 1.0,
                         "edge:vi-VN-HoaiMyNeural"),
                    )
                    video_id = int(cur.lastrowid)
                    conn.commit()
                finally:
                    conn.close()

                post_resp = http.get(f"/api/posts/{post_id}")
                self.assertEqual(post_resp.status_code, 200, post_resp.text)
                publish_payload = {
                    "post_id": post_id,
                    "video_id": video_id,
                    "video_rel_path": "outputs/t3_pub_video.mp4",
                    "target_ids": [target_id],
                    "script_data": {"hook_title": "Xuất bản đa nền tảng"},
                    "editorial_revision": post_resp.json()["post"]["revision"],
                }
                review_resp = http.post("/api/publish-video/preflight", json=publish_payload)
                self.assertEqual(review_resp.status_code, 200, review_resp.text)
                publish_payload["review_token"] = review_resp.json()["review_token"]

                pub_resp = http.post(
                    "/api/publish-video",
                    json=publish_payload,
                )
                self.assertEqual(pub_resp.status_code, 200, pub_resp.text)
                pub_body = pub_resp.json()
                self.assertTrue(pub_body.get("ok"))
                self.assertFalse(pub_body["results"][0]["ok"])
                self.assertEqual(pub_body["results"][0]["status"], "manual_ready")

                conn = sqlite3.connect(str(srv.db_path))
                try:
                    plog = conn.execute(
                        "SELECT status, platform_post_id FROM publish_logs WHERE raw_post_id = ?",
                        (post_id,),
                    ).fetchone()
                    # Compatibility check if column alias is external_post_id
                except sqlite3.OperationalError:
                    plog = conn.execute(
                        "SELECT status, external_post_id FROM publish_logs WHERE raw_post_id = ?",
                        (post_id,),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertIsNotNone(plog)
                self.assertEqual(plog[0], "manual_ready")

                maint_resp = http.post("/maintenance/run")
                self.assertIn(maint_resp.status_code, (200, 303))

                diag_resp = http.get("/support/diagnostics.zip")
                self.assertEqual(diag_resp.status_code, 200)
                self.assertIn("zip", diag_resp.headers.get("content-type", ""))
                with zipfile.ZipFile(io.BytesIO(diag_resp.content)) as zf:
                    self.assertIn("diagnostics.json", zf.namelist())
                    diag_json = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                self.assertEqual(Path(diag_json["data_dir"]).resolve(), srv.data_dir.resolve())
                self.assertTrue(diag_json["ffmpeg_status"]["ffmpeg_available"])

                bench_resp = http.get("/benchmark")
                self.assertEqual(bench_resp.status_code, 200)
                self.assertIn("html", bench_resp.headers.get("content-type", "").lower())
            finally:
                http.close()


if __name__ == "__main__":
    unittest.main()
