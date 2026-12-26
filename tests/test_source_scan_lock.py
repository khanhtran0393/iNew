import asyncio
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from app.database import SessionLocal
from app.models import SourceChannel
from app.services import rss_collector, telegram_web_collector, web_news_collector
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


def _source_lock(module):
    acquire = getattr(module, "try_acquire_source_scan", None)
    assert callable(acquire), "source collectors must share a non-blocking scan lock"
    return acquire


def test_source_collectors_share_nonblocking_locks_per_source():
    modules = (rss_collector, telegram_web_collector, web_news_collector)
    acquire = [_source_lock(module) for module in modules]
    assert acquire[0] is acquire[1] is acquire[2]

    first = acquire[0]("rss", 9123)
    assert first is not None
    try:
        assert acquire[1]("rss", 9123) is None
        other_source = acquire[2]("rss", 9124)
        assert other_source is not None
        other_source.release()
        other_type = acquire[2]("telegram", 9123)
        assert other_type is not None
        other_type.release()
    finally:
        first.release()


def test_source_scan_lock_can_be_reacquired_after_release():
    acquire = _source_lock(rss_collector)
    first = acquire("web", 9125)
    assert first is not None
    first.release()

    second = acquire("web", 9125)
    assert second is not None
    second.release()


def test_rss_collection_skips_a_source_with_an_existing_scan():
    harness = IsolatedDatabaseHarness(seed=False)
    db = SessionLocal()
    try:
        source = SourceChannel(title="RSS lock source", source_type="rss", rss_url="https://news.example/rss", is_active=True)
        db.add(source)
        db.commit()
        source_id = source.id
    finally:
        db.close()

    scan_lock = rss_collector.try_acquire_source_scan("rss", source_id)
    try:
        with patch.object(rss_collector, "fetch_and_ingest_rss", side_effect=AssertionError("duplicate RSS scan started")) as fetch:
            assert rss_collector.sync_all_rss_sources(source_id=source_id) == 0
            fetch.assert_not_called()
    finally:
        scan_lock.release()
        harness.teardown()


def test_web_and_telegram_collectors_skip_the_same_source_scan_in_flight():
    harness = IsolatedDatabaseHarness(seed=False)
    db = SessionLocal()
    try:
        web = SourceChannel(title="Web lock source", source_type="web", url="https://news.example", is_active=True)
        telegram = SourceChannel(title="Telegram lock source", source_type="telegram", username="news_channel", is_active=True)
        db.add_all([web, telegram])
        db.commit()
        web_id, telegram_id = web.id, telegram.id
    finally:
        db.close()

    web_lock = web_news_collector.try_acquire_source_scan("web", web_id)
    telegram_lock = telegram_web_collector.try_acquire_source_scan("telegram", telegram_id)

    class Client:
        requests = []

        async def get(self, url):
            self.requests.append(url)
            raise AssertionError("duplicate Telegram scan started")

    client = Client()
    try:
        with patch.object(web_news_collector, "collect_source", new=AsyncMock(side_effect=AssertionError("duplicate web scan started"))) as collect:
            assert asyncio.run(web_news_collector.sync_web_sources_async(source_id=web_id)) == {"new": 0, "duplicate": 0}
            collect.assert_not_awaited()
        result = asyncio.run(telegram_web_collector.sync_public_channels(client=client, source_id=telegram_id))
        assert result["new_posts"] == 0
        assert client.requests == []
    finally:
        web_lock.release()
        telegram_lock.release()
        harness.teardown()


def test_web_source_http_failure_is_reported_by_manual_sync_route():
    harness = IsolatedDatabaseHarness(seed=True)
    db = SessionLocal()
    try:
        source = SourceChannel(title="Failing web source", source_type="web", url="https://news.example", is_active=True)
        db.add(source)
        db.commit()
        source_id = source.id
    finally:
        db.close()

    class FailedResponseClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=503)

    client = create_test_client(harness, as_user_id=1)
    try:
        with patch.object(web_news_collector.httpx, "AsyncClient", return_value=FailedResponseClient()):
            response = client.post(f"/sources/{source_id}/sync", follow_redirects=False)

        assert response.status_code == 303
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert "error" in query and "notice" not in query
        with SessionLocal() as check_db:
            source = check_db.get(SourceChannel, source_id)
            assert source.error_count == 1
            assert source.last_fetched_at is not None
    finally:
        client.close()
        harness.teardown()
