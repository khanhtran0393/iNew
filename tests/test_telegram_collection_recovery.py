import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from telethon.tl.types import (
    Document,
    MessageMediaDocument,
    MessageMediaPhoto,
    Photo,
)

from app.database import SessionLocal
from app.models import MediaItem, RawPost, SourceChannel
from app.services import telegram_ingestion, telegram_web_collector
from app.services.media_storage import file_sha256
from tests.test_harness import (
    IsolatedDatabaseHarness,
    create_sample_png_bytes,
    create_test_client,
)


class _FakeMessage:
    def __init__(self, message_id, *, text="", media=None, payload=b""):
        self.id = message_id
        self.message = text
        self.media = media
        self.date = datetime.now(timezone.utc)
        self.payload = payload

    async def download_media(self, *, file):
        Path(file).write_bytes(self.payload)
        return file


class _FakeMtprotoClient:
    def __init__(self, messages):
        self.messages = messages

    def is_connected(self):
        return True

    async def get_entity(self, _identifier):
        return object()

    async def get_messages(self, _entity, *, limit):
        return self.messages[:limit]


class _FakeHttpResponse:
    def __init__(self, body):
        self.status_code = 200
        self.text = body


class _FakeHttpClient:
    async def get(self, _url):
        return _FakeHttpResponse(self.body)


class TestTelegramCollectionRecovery:
    def setup_method(self):
        self.harness = IsolatedDatabaseHarness(seed=True)

    def teardown_method(self):
        self.harness.teardown()

    def _source(self, *, username="news_channel"):
        db = self.harness.get_session()
        try:
            source = SourceChannel(
                title="Isolated Telegram source",
                source_type="telegram",
                username=username,
                is_active=True,
            )
            db.add(source)
            db.flush()
            db.commit()
            return source.id
        finally:
            db.close()

    def test_mtproto_catchup_persists_and_deduplicates_downloaded_media(self, tmp_path):
        source_id = self._source()
        image = create_sample_png_bytes()
        photo = MessageMediaPhoto(
            photo=Photo(
                id=1,
                access_hash=1,
                file_reference=b"test",
                date=datetime.now(timezone.utc),
                sizes=[],
                dc_id=1,
            )
        )
        service = telegram_ingestion.TelegramIngestionService()
        service._running = True
        service.client = _FakeMtprotoClient([
            _FakeMessage(1001, text="First source post", media=photo, payload=image),
            _FakeMessage(1002, text="Second source post", media=photo, payload=image),
        ])

        def target_path(post_id, filename):
            path = tmp_path / f"{post_id}_{filename}"
            return path

        with patch.object(telegram_ingestion, "prepare_media_target_path", side_effect=target_path):
            result = asyncio.run(service.catch_up_missed_messages(limit_per_channel=10))

        with SessionLocal() as db:
            posts = db.query(RawPost).filter(RawPost.source_id == source_id).order_by(RawPost.id).all()
            media = db.query(MediaItem).join(RawPost).filter(RawPost.source_id == source_id).all()

        assert result["new_posts"] == 2
        assert len(posts) == 2
        assert len(media) == 1
        assert media[0].media_type == "photo"
        assert Path(media[0].file_path).is_file()
        assert media[0].file_sha256

    def test_preview_parser_extracts_direct_video_url(self):
        html = '''
        <div class="tgme_widget_message" data-post="news_channel/200">
          <time datetime="2026-12-11T08:00:00+00:00"></time>
          <div class="tgme_widget_message_text">Video report</div>
          <video><source src="https://cdn.example.net/clip.mp4" type="video/mp4"></video>
        </div>
        '''

        items = telegram_web_collector.parse_preview_page(html, "news_channel")

        assert items[0]["has_video"] is True
        assert items[0]["video_url"] == "https://cdn.example.net/clip.mp4"

    def test_public_collector_downloads_and_attaches_preview_video(self, tmp_path):
        source_id = self._source()
        client = _FakeHttpClient()
        client.body = '''
        <div class="tgme_widget_message" data-post="news_channel/201">
          <time datetime="2026-12-11T08:00:00+00:00"></time>
          <div class="tgme_widget_message_text">Public video post</div>
          <video src="https://cdn.example.net/clip.mp4"></video>
        </div>
        '''
        downloaded = []

        async def fake_download(url, target_path, *, client):
            downloaded.append(url)
            Path(target_path).write_bytes(b"validated-video")
            return True

        def target_path(post_id, filename):
            return tmp_path / f"{post_id}_{filename}"

        with (
            patch.object(telegram_web_collector, "download_video_to_disk", new=fake_download, create=True),
            patch.object(telegram_web_collector, "prepare_media_target_path", side_effect=target_path),
            patch.object(telegram_web_collector, "queue_post_notifications"),
        ):
            result = asyncio.run(telegram_web_collector.sync_public_channels(client=client, source_id=source_id))

        with SessionLocal() as db:
            media = db.query(MediaItem).join(RawPost).filter(RawPost.source_id == source_id).all()

        assert result["new_posts"] == 1
        assert result["failed_channels"] == 0
        assert downloaded == ["https://cdn.example.net/clip.mp4"]
        assert len(media) == 1
        assert media[0].media_type == "video"
        assert Path(media[0].file_path).is_file()

    def test_public_collector_reports_video_without_downloadable_url(self):
        source_id = self._source()
        client = _FakeHttpClient()
        client.body = '''
        <div class="tgme_widget_message" data-post="news_channel/202">
          <time datetime="2026-12-11T08:00:00+00:00"></time>
          <div class="tgme_widget_message_text">Video without direct source</div>
          <i class="message_video_duration">00:10</i>
        </div>
        '''

        with patch.object(telegram_web_collector, "queue_post_notifications"):
            result = asyncio.run(telegram_web_collector.sync_public_channels(client=client, source_id=source_id))

        assert result["failed_channels"] == 1
        assert any("no direct downloadable video URL" in error["message"] for error in result["errors"])
        with SessionLocal() as db:
            source = db.query(SourceChannel).filter_by(id=source_id).one()
            assert source.error_count == 1

    def test_public_collector_deduplicates_video_and_removes_downloaded_duplicate(self, tmp_path):
        source_id = self._source()
        existing_path = tmp_path / "existing.mp4"
        existing_path.write_bytes(b"validated-video")
        with SessionLocal() as db:
            prior = RawPost(source_id=source_id, telegram_message_id=199, cleaned_text="prior")
            db.add(prior)
            db.flush()
            db.add(MediaItem(
                post_id=prior.id,
                media_type="video",
                file_path=str(existing_path),
                file_size=existing_path.stat().st_size,
                file_sha256=file_sha256(existing_path),
            ))
            db.commit()

        client = _FakeHttpClient()
        client.body = '''
        <div class="tgme_widget_message" data-post="news_channel/203">
          <time datetime="2026-12-11T08:00:00+00:00"></time>
          <div class="tgme_widget_message_text">Duplicate public video</div>
          <video src="https://cdn.example.net/duplicate.mp4"></video>
        </div>
        '''

        def target_path(post_id, filename):
            return tmp_path / f"{post_id}_{filename}"

        async def fake_download(_url, output_path, *, client):
            Path(output_path).write_bytes(b"validated-video")
            return True

        with (
            patch.object(telegram_web_collector, "download_video_to_disk", new=fake_download),
            patch.object(telegram_web_collector, "prepare_media_target_path", side_effect=target_path),
            patch.object(telegram_web_collector, "queue_post_notifications"),
        ):
            result = asyncio.run(telegram_web_collector.sync_public_channels(client=client, source_id=source_id))

        with SessionLocal() as db:
            media = db.query(MediaItem).join(RawPost).filter(RawPost.source_id == source_id).all()

        assert result["new_posts"] == 1
        assert len(media) == 1
        assert not list(tmp_path.glob("*_video_203.mp4"))

    def test_public_collector_applies_incoming_photo_size_to_source_quota(self, tmp_path):
        source_id = self._source()
        payload = create_sample_png_bytes()
        with SessionLocal() as db:
            source = db.query(SourceChannel).filter_by(id=source_id).one()
            source.quota_mb = 1
            source.used_mb = 0.9999
            db.commit()

        client = _FakeHttpClient()
        client.body = '''
        <div class="tgme_widget_message" data-post="news_channel/204">
          <time datetime="2026-12-11T08:00:00+00:00"></time>
          <div class="tgme_widget_message_text">Photo over quota</div>
          <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.net/photo.jpg')"></a>
        </div>
        '''

        def target_path(post_id, filename):
            return tmp_path / f"{post_id}_{filename}"

        async def fake_download(_url, output_path, *, client):
            Path(output_path).write_bytes(payload)
            return True

        with (
            patch.object(telegram_web_collector, "download_image_to_disk", new=fake_download),
            patch.object(telegram_web_collector, "prepare_media_target_path", side_effect=target_path),
            patch.object(telegram_web_collector, "queue_post_notifications"),
        ):
            result = asyncio.run(telegram_web_collector.sync_public_channels(client=client, source_id=source_id))

        with SessionLocal() as db:
            media = db.query(MediaItem).join(RawPost).filter(RawPost.source_id == source_id).all()
            source = db.query(SourceChannel).filter_by(id=source_id).one()

        assert result["failed_channels"] == 1
        assert any("source storage quota blocks photo attachment" in error["message"]
                   for error in result["errors"])
        assert media == []
        assert not list(tmp_path.iterdir())
        assert abs(source.used_mb - 0.9999) < 1e-6

    def test_telegram_settings_exposes_repeated_public_source_errors(self):
        source_id = self._source()
        db = self.harness.get_session()
        try:
            source = db.query(SourceChannel).filter_by(id=source_id).one()
            source.error_count = 7
            db.commit()
        finally:
            db.close()
        client = create_test_client(self.harness)

        response = client.get("/settings/telegram")

        assert response.status_code == 200
        assert "Isolated Telegram source" in response.text
        assert "7 lỗi" in response.text

