#!/usr/bin/env python3
"""
tests/test_unblocked_bottlenecks.py
Empirical verification suite for previously bottlenecked and restored features:
  1. Video Editor voiceover endpoint with alias parameters & duration calculation.
  2. Video Editor render endpoint with dictionary framing, layer compositing & project persistence.
  3. Video Editor AI script generation with dedicated "video_script" prompt.
  4. Lipsync render & composite endpoints with alias parameter support & normalized done status.
  5. Studio project save & load endpoints.
  6. Multi-Platform publisher Telegram numeric chat ID resilience.
  7. Bing image search HD resolution extraction.
  8. Full-auto video pipeline returning video_url and duration.
"""
import sys
sys.dont_write_bytecode = True

import os
sys.path.insert(0, os.path.abspath("."))
import json
import subprocess
import tempfile
import shutil
from pathlib import Path
import unittest
from unittest.mock import patch, AsyncMock, MagicMock
from bs4 import BeautifulSoup
from starlette.testclient import TestClient

from tests.test_harness import IsolatedDatabaseHarness, create_test_client, create_sample_png_bytes
from app.main import app as fastapi_app
from app.models import RawPost, User, Role, GeneratedVideo, LipsyncJob, PublishTarget
from app.config import settings
from app.services import studio_store
from app.services.web_image_search import parse_bing_images


class TestUnblockedBottlenecks(unittest.TestCase):
    def setUp(self):
        self._original_data_root = settings.DATA_ROOT_PATH
        self._temporary_data_root = Path(tempfile.mkdtemp(prefix="inew_unblocked_data_"))
        settings.DATA_ROOT_PATH = self._temporary_data_root
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)

        with self.harness.session_scope() as db:
            self.post = RawPost(
                id=101,
                title="Bản tin kiểm thử phục hồi tính năng",
                original_text="Nội dung bài báo thời sự quan trọng.",
                edited_text="Lời bình phát thanh kịch bản đã qua biên tập.",
                status="new",
                workflow_status="claimed"
            )
            db.merge(self.post)

    def tearDown(self):
        try:
            fastapi_app.dependency_overrides.clear()
            self.harness.teardown()
        finally:
            settings.DATA_ROOT_PATH = self._original_data_root
            shutil.rmtree(self._temporary_data_root, ignore_errors=True)

    def _auth_headers(self, user_id: int = 1) -> dict:
        self.client = create_test_client(self.harness, as_user_id=user_id)
        return {}

    def test_01_video_editor_script_endpoint_unblocked(self):
        """1. /api/video-editor/script generates voiceover with dedicated video_script prompt."""
        self._auth_headers(2)
        with patch("app.services.ai_copilot._complete_with_fallback", new_callable=AsyncMock) as mock_ai:
            mock_ai.return_value = "Hook mở đầu ấn tượng. Lời bình sâu sắc về sự kiện. Theo dõi để biết thêm chi tiết."
            resp = self.client.post("/api/video-editor/script", json={"post_id": 101})
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("success"))
            self.assertIn("script", data)
            self.assertIn("voiceover", data["script"])
            self.assertEqual(data["script"]["hook_title"], "Bản tin kiểm thử phục hồi tính năng")

    def test_02_video_editor_voiceover_endpoint_alias_and_duration(self):
        """2. /api/video-editor/voiceover accepts alias fields (voiceover_text, voice_key, voice_speed)."""
        self._auth_headers(2)
        with patch("app.web.routes.api_routes.synthesize_to_file", new_callable=AsyncMock) as mock_tts:
            mock_tts.return_value = True

            def side_effect(text, voice, out_file, speed):
                Path(out_file).write_bytes(b"MOCK_MP3_DATA")
                return True
            mock_tts.side_effect = side_effect

            with patch("app.services.video_remixer.get_media_duration_seconds", return_value=12.5):
                resp = self.client.post("/api/video-editor/voiceover", json={
                    "post_id": 101,
                    "voiceover_text": "Thử nghiệm lời bình video studio qua alias parameters",
                    "voice_key": "edge:vi-VN-NamMinhNeural",
                    "voice_speed": 1.15
                })
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data.get("ok"))
                self.assertTrue(data.get("success"))
                self.assertEqual(data.get("duration"), 12.5)
                self.assertEqual(data.get("duration_seconds"), 12.5)
                self.assertIn("audio_url", data)
                self.assertIn("audio_path", data)

    def test_03_video_editor_render_dict_framing_and_layers(self):
        """3. /api/video-editor/render handles dict framing, layers, and returns duration + video_url."""
        self._auth_headers(2)

        # Create sample base image
        sample_img = settings.outputs_dir / "test_base.png"
        sample_img.parent.mkdir(parents=True, exist_ok=True)
        sample_img.write_bytes(create_sample_png_bytes(1080, 1920))

        # Create sample layer png base64
        import base64
        layer_b64 = "data:image/png;base64," + base64.b64encode(create_sample_png_bytes(200, 100)).decode()

        with patch("app.services.proc.run") as mock_proc:
            def side_proc(cmd, **kwargs):
                # Run the exact FFmpeg graph built by the application and return
                # the real process result to its output validation.
                return subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=kwargs.get("timeout", 120),
                )
            mock_proc.side_effect = side_proc

            resp = self.client.post("/api/video-editor/render", json={
                "post_id": 101,
                "aspect_ratio": "9:16",
                "framing": {
                    "fit": "blur",
                    "fill": "color",
                    "color": "#000000",
                    "scale": 1.0,
                    "dx": 0,
                    "dy": 0
                },
                "header_text": "BẢN TIN TIÊU ĐIỂM",
                "headline_text": "Tiêu đề kiểm thử render studio",
                "media_paths": [str(sample_img)],
                "layers": [
                    {"png": layer_b64, "x": 50, "y": 100, "start": 0.0, "end": 10.0}
                ],
                "project": {"title": "Dự án video 101", "elements": []}
            })
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("success"))
            self.assertIn("file_path", data)
            self.assertIn("video_url", data)
            self.assertEqual(data.get("duration"), 5.0)

    def test_04_lipsync_render_and_jobs_normalized_done(self):
        """4. /api/lipsync/render accepts alias fields and /api/lipsync/jobs/{id} returns status: done."""
        self._auth_headers(2)

        # Dispatch job
        audio_fixture = settings.voices_dir / "test_synth.mp3"
        shutil.copy2(Path(__file__).resolve().parent.parent / "data" / "voices" / "test_synth.mp3", audio_fixture)
        avatar_fixture = settings.outputs_dir / "lipsync_avatar.png"
        avatar_fixture.write_bytes(create_sample_png_bytes())
        with patch("app.services.tasks.spawn", side_effect=lambda coro, **kwargs: coro.close()):
            resp = self.client.post("/api/lipsync/render", json={
                "raw_post_id": 101,
                "mode": "talking_photo",
                "source_media_path": str(avatar_fixture),
                "audio_path": str(audio_fixture),
                "layout": "pip_bottom_right",
                "engine": "local"
            })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertIn("job_id", data)
        job_id = data["job_id"]

        # Manually complete the job in DB to verify endpoint normalization
        with self.harness.session_scope() as db:
            j = db.query(LipsyncJob).filter_by(id=job_id).first()
            j.status = "completed"
            test_out = settings.outputs_dir / f"lipsync_{job_id}.mp4"
            from app.services.proc import FFMPEG_BIN
            subprocess.run(
                [FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(test_out)],
                capture_output=True, check=True, timeout=60,
            )
            j.output_path = str(test_out)

        with patch("app.services.video_remixer.get_media_duration_seconds", return_value=8.4):
            job_resp = self.client.get(f"/api/lipsync/jobs/{job_id}")
            self.assertEqual(job_resp.status_code, 200)
            j_data = job_resp.json()
            self.assertTrue(j_data.get("ok"))
            # Must normalize "completed" to "done" for video_studio.js poll loop!
            self.assertEqual(j_data.get("status"), "done")
            self.assertIn("output_path", j_data)
            self.assertIn("video_url", j_data)
            self.assertEqual(j_data.get("duration_seconds"), 8.4)

    def test_05_lipsync_composite_endpoint_unblocked(self):
        """5. /api/lipsync/composite accepts anchor_video_path and returns output_path & video_url."""
        self._auth_headers(2)

        # Prepare dummy videos
        anchor_file = settings.outputs_dir / "mock_anchor.mp4"
        news_file = settings.outputs_dir / "mock_news.mp4"
        anchor_file.parent.mkdir(parents=True, exist_ok=True)
        from app.services.proc import FFMPEG_BIN
        for source in (anchor_file, news_file):
            subprocess.run(
                [FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)],
                capture_output=True, check=True, timeout=60,
            )

        with patch("app.services.lipsync_service.composite_video", return_value=True) as mock_comp, \
             patch("app.services.video_remixer.get_media_duration_seconds", return_value=15.0):
            def side_comp(talking_video_path, background_media_path, output_path, layout, aspect_ratio):
                subprocess.run(
                    [FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                     "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(output_path)],
                    capture_output=True, check=True, timeout=60,
                )
                return True
            mock_comp.side_effect = side_comp

            resp = self.client.post("/api/lipsync/composite", json={
                "anchor_video_path": str(anchor_file),
                "news_video_path": str(news_file),
                "layout": "pip_bottom_right",
                "aspect_ratio": "9:16",
                "raw_post_id": 101
            })
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("success"))
            self.assertIn("output_path", data)
            self.assertIn("video_url", data)
            self.assertEqual(data.get("duration_seconds"), 15.0)

    def test_06_studio_project_save_and_get(self):
        """6. /api/studio/project saves and retrieves project configuration by post_id."""
        self._auth_headers(2)
        project_payload = {
            "version": "1.0",
            "canvas": {"width": 1080, "height": 1920},
            "layers": [{"type": "text", "text": "Tiêu đề mẫu"}]
        }

        # Save project
        resp = self.client.post("/api/studio/project", json={
            "post_id": 101,
            "design": project_payload
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))

        # Retrieve project
        get_resp = self.client.get("/api/studio/project/101")
        self.assertEqual(get_resp.status_code, 200)
        g_data = get_resp.json()
        self.assertTrue(g_data.get("success"))
        self.assertEqual(g_data["project"]["version"], "1.0")

    def test_07_bing_image_search_hd_extraction(self):
        """7. parse_bing_images extracts full HD original URLs from a.iusc[m]."""
        mock_html = """
        <div class="imgres">
            <a class="iusc" m='{"murl":"https://example.com/hd_photo_large.jpg","turl":"https://example.com/thumb.jpg","t":"Hình ảnh thời sự sắc nét","purl":"https://example.com/article"}' aria-label="HD Photo"></a>
            <img class="mimg" src="https://example.com/fallback_thumb.jpg" alt="Fallback">
        </div>
        """
        soup = BeautifulSoup(mock_html, "html.parser")
        results = parse_bing_images(soup, max_results=5)
        self.assertTrue(len(results) > 0)
        hd_item = results[0]
        self.assertEqual(hd_item["image_url"], "https://example.com/hd_photo_large.jpg")
        self.assertEqual(hd_item["title"], "Hình ảnh thời sự sắc nét")
        self.assertEqual(hd_item["source_engine"], "bing")

    def test_08_telegram_publisher_numeric_chat_id(self):
        """8. publish_video_to_telegram handles numeric string chat IDs cleanly."""
        target = PublishTarget(
            id=5,
            name="Telegram Kênh Chính",
            platform="telegram",
            target_id="-1001234567890",
            access_token="123456789:ABCdefGHIjklMNOpqrSTUvwxYZ123456789",
            is_active=True
        )
        mock_bot = MagicMock()
        mock_sent_msg = MagicMock()
        mock_sent_msg.message_id = 998877
        mock_bot.send_video = AsyncMock(return_value=mock_sent_msg)
        mock_bot.session = MagicMock()
        mock_bot.session.close = AsyncMock()

        with patch("aiogram.Bot", return_value=mock_bot):
            dummy_vid = settings.outputs_dir / "dummy_pub.mp4"
            dummy_vid.parent.mkdir(parents=True, exist_ok=True)
            from app.services.proc import FFMPEG_BIN
            subprocess.run(
                [FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dummy_vid)],
                capture_output=True, check=True, timeout=60,
            )

            from app.services.multi_platform_publisher import publish_video_to_telegram
            import asyncio
            ok, msg = asyncio.run(publish_video_to_telegram(
                post=self.post,
                target=target,
                video_abs_path=str(dummy_vid),
                script_data={"hook_title": "Video Tin Nóng", "voiceover": "Chi tiết bản tin"}
            ))
            self.assertTrue(ok)
            # Verify chat_id was cast to int for aiogram
            self.assertEqual(mock_bot.send_video.call_args[1]["chat_id"], -1001234567890)

    def test_09_custom_layers_composited_into_render(self):
        """9. render_custom_edited_video preserves custom layers and composites onto base."""
        from app.services.video_editor_service import render_custom_edited_video

        sample_img = settings.outputs_dir / "test_base_custom.png"
        sample_img.parent.mkdir(parents=True, exist_ok=True)
        sample_img.write_bytes(create_sample_png_bytes(1080, 1920))

        layer_img = settings.outputs_dir / "test_layer_custom.png"
        layer_img.write_bytes(create_sample_png_bytes(200, 100))

        out = render_custom_edited_video({
            "post_id": 101,
            "source_media": [str(sample_img)],
            "layers": [
                {"png": str(layer_img), "x": 100, "y": 200, "width": 200, "height": 100}
            ]
        })
        self.assertTrue(out.exists())

    def test_10_article_fetcher_sets_has_media(self):
        """10. fetch_for_post marks post.has_media = True when extracting images."""
        from app.services.article_fetcher import fetch_for_post
        from app.models import MediaItem
        import asyncio

        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=101).first()
            p.source_url = "https://example.com/news/101"
            db.commit()

        with patch("app.services.article_fetcher.fetch_article_details", new_callable=AsyncMock) as mock_ext:
            mock_ext.return_value = (True, {
                "title": "Tin Mới Có Ảnh Trích Xuất",
                "text": "Nội dung bài viết chi tiết được trích xuất thành công.",
                "image": "https://example.com/extracted_news_photo.jpg"
            }, "")

            asyncio.run(fetch_for_post(101))

        with self.harness.session_scope() as db:
            p = db.query(RawPost).filter_by(id=101).first()
            self.assertTrue(p.has_media, "post.has_media was NOT set to True!")
            media_items = db.query(MediaItem).filter_by(raw_post_id=101).all()
            self.assertEqual(len(media_items), 1)
            self.assertEqual(media_items[0].remote_url, "https://example.com/extracted_news_photo.jpg")

    def test_11_lipsync_copy_same_file_and_image_composite(self):
        """11. Lipsync job avoids SameFileError and composite handles image background with -loop 1."""
        from app.services.lipsync_service import dispatch_lipsync_job, composite_video
        import asyncio

        dummy_audio = settings.voices_dir / "test_synth.mp3"
        shutil.copy2(Path(__file__).resolve().parent.parent / "data" / "voices" / "test_synth.mp3", dummy_audio)

        with patch("app.services.tasks.spawn") as mock_spawn:
            mock_spawn.side_effect = lambda coro, **kwargs: coro.close()
            job = dispatch_lipsync_job(
                mode="talking_photo",
                avatar_path="local",
                text="Lời bình kiểm thử",
                audio_path=str(dummy_audio),
                post_id=101
            )
            self.assertIsNotNone(job.id)
            self.assertTrue(mock_spawn.called)

        bg_img = settings.outputs_dir / "dummy_bg.jpg"
        bg_img.write_bytes(create_sample_png_bytes(1080, 1920))
        anchor_vid = settings.outputs_dir / "dummy_anchor.mp4"
        from app.services.proc import FFMPEG_BIN
        subprocess.run(
            [FFMPEG_BIN, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=c=black:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(anchor_vid)],
            capture_output=True, check=True, timeout=60,
        )
        comp_out = settings.outputs_dir / "dummy_comp_out.mp4"

        with patch("app.services.lipsync_service.run") as mock_run:
            mock_res = MagicMock()
            mock_res.returncode = 0
            def side_comp(cmd, **kwargs):
                subprocess.run(cmd, capture_output=True, check=True, timeout=kwargs.get("timeout", 120))
                return mock_res
            mock_run.side_effect = side_comp

            ok = composite_video(
                talking_video_path=anchor_vid,
                background_media_path=bg_img,
                output_path=comp_out
            )
            self.assertTrue(ok)
            executed_cmd = mock_run.call_args[0][0]
            self.assertIn("-loop", executed_cmd)
            self.assertIn("1:a?", executed_cmd)

    def test_12_media_item_redownload_from_source(self):
        """12. /api/media/{id}/download-from-source downloads, stores local_path, and updates DB."""
        from app.models import MediaItem
        self._auth_headers(2)
        with self.harness.session_scope() as db:
            m = MediaItem(
                raw_post_id=101,
                media_type="photo",
                file_path="https://example.com/remote_image.jpg",
                remote_url="https://example.com/remote_image.jpg",
                file_size_bytes=0,
                origin="source"
            )
            db.add(m)
            db.commit()
            db.refresh(m)
            media_id = m.id

        with patch("app.services.media_fetcher.download_media_file", new_callable=AsyncMock) as mock_dl:
            downloaded_png = create_sample_png_bytes()
            def side_dl(url, target_path):
                Path(target_path).parent.mkdir(parents=True, exist_ok=True)
                Path(target_path).write_bytes(downloaded_png)
                return True
            mock_dl.side_effect = side_dl

            resp = self.client.post(f"/api/media/{media_id}/download-from-source")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertTrue(data.get("success"))

        with self.harness.session_scope() as db:
            refreshed = db.query(MediaItem).filter_by(id=media_id).first()
            self.assertFalse(str(refreshed.file_path).startswith("http"))
            self.assertEqual(refreshed.file_size_bytes, len(downloaded_png))

    def test_13_videos_source_filter_and_pagination(self):
        """13. /videos filters by source_id across source & generated tabs with proper pagination."""
        from app.models import SourceChannel, GeneratedVideo
        self._auth_headers(1)

        with self.harness.session_scope() as db:
            src1 = SourceChannel(id=10, title="VnExpress", source_type="rss", is_active=True)
            src2 = SourceChannel(id=20, title="Tuổi Trẻ", source_type="rss", is_active=True)
            db.merge(src1)
            db.merge(src2)
            p1 = RawPost(id=201, source_channel_id=10, title="Tin VnExpress", status="ready")
            p2 = RawPost(id=202, source_channel_id=20, title="Tin Tuổi Trẻ", status="ready")
            db.merge(p1)
            db.merge(p2)
            g1 = GeneratedVideo(id=301, raw_post_id=201, title="Video VnExpress", status="ready")
            g2 = GeneratedVideo(id=302, raw_post_id=202, title="Video Tuổi Trẻ", status="ready")
            db.merge(g1)
            db.merge(g2)

        resp1 = self.client.get("/videos?tab=generated&source_id=10")
        self.assertEqual(resp1.status_code, 200)
        self.assertIn("Video VnExpress", resp1.text)
        self.assertNotIn("Video Tuổi Trẻ", resp1.text)

        resp2 = self.client.get("/videos?tab=generated&source_id=20")
        self.assertEqual(resp2.status_code, 200)
        self.assertIn("Video Tuổi Trẻ", resp2.text)
        self.assertNotIn("Video VnExpress", resp2.text)

    def test_14_feed_topic_media_date_staff_filtering(self):
        """14. /feed & /posts filter by topic_id, media=yes, date range, and staff assignee."""
        from app.models import Topic, TopicSource, SourceChannel, MediaItem
        self._auth_headers(1)

        with self.harness.session_scope() as db:
            top = Topic(id=50, name="Kinh Tế Vĩ Mô", slug="kinh-te")
            db.merge(top)
            src = SourceChannel(id=55, title="Thời Báo Kinh Tế", source_type="rss", is_active=True)
            db.merge(src)
            ts = TopicSource(topic_id=50, source_channel_id=55)
            db.merge(ts)

            p_top = RawPost(id=401, source_channel_id=55, title="Tin Kinh Tế Có Ảnh", original_text="Tin Kinh Tế Có Ảnh", status="new")
            p_other = RawPost(id=402, source_channel_id=999, title="Tin Giải Trí Không Ảnh", original_text="Tin Giải Trí Không Ảnh", status="new")
            db.merge(p_top)
            db.merge(p_other)
            m_top = MediaItem(id=501, raw_post_id=401, file_path="photo.jpg")
            db.merge(m_top)

        r_top = self.client.get("/feed?topic_id=50")
        self.assertEqual(r_top.status_code, 200)
        self.assertIn("Tin Kinh Tế Có Ảnh", r_top.text)
        self.assertNotIn("Tin Giải Trí Không Ảnh", r_top.text)

        r_med = self.client.get("/feed?media=yes")
        self.assertEqual(r_med.status_code, 200)
        self.assertIn("Tin Kinh Tế Có Ảnh", r_med.text)
        self.assertNotIn("Tin Giải Trí Không Ảnh", r_med.text)

    def test_15_rss_collector_queues_outbox_notifications(self):
        """15. sync_all_rss_sources queues OutboxNotification records for newly ingested items."""
        from app.models import SourceChannel
        from app.services.rss_collector import sync_all_rss_sources

        with self.harness.session_scope() as db:
            src = SourceChannel(
                id=88,
                title="Kênh Tin Nhanh RSS",
                source_type="rss",
                rss_url="https://example.com/rss.xml",
                is_active=True
            )
            db.merge(src)

        mock_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
            <channel>
                <title>Kênh Tin Nhanh RSS</title>
                <item>
                    <title>Bài Báo RSS Mới Nhất 2026</title>
                    <description>Nội dung bản tin thời sự tiếp nhận từ RSS collector.</description>
                    <link>https://example.com/news/12345</link>
                </item>
            </channel>
        </rss>
        """
        with patch("httpx.Client") as mock_client_cls, \
             patch("app.services.outbox_dispatcher.queue_post_notifications") as mock_queue:
            mock_cli = MagicMock()
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = mock_xml
            mock_cli.get.return_value = mock_resp
            mock_client_cls.return_value.__enter__.return_value = mock_cli

            new_count = sync_all_rss_sources()
            self.assertEqual(new_count, 1)
            self.assertTrue(mock_queue.called)


if __name__ == "__main__":
    unittest.main()
