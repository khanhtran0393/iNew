from datetime import datetime, timedelta, timezone

from app.services import telegram_web_collector


def _source_scan_due(**kwargs):
    schedule = getattr(telegram_web_collector, "source_scan_due", None)
    assert callable(schedule), "the public Telegram worker must expose the shared source retry schedule"
    return schedule(**kwargs)


def test_source_scan_due_uses_normal_interval_before_any_errors():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    assert not _source_scan_due(
        last_fetched_at=now - timedelta(minutes=4),
        error_count=0,
        interval_seconds=300,
        now=now,
    )
    assert _source_scan_due(
        last_fetched_at=now - timedelta(minutes=5),
        error_count=0,
        interval_seconds=300,
        now=now,
    )


def test_source_scan_due_backs_off_failures_and_caps_the_delay():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    assert not _source_scan_due(
        last_fetched_at=now - timedelta(minutes=9),
        error_count=1,
        interval_seconds=300,
        now=now,
    )
    assert _source_scan_due(
        last_fetched_at=now - timedelta(minutes=10),
        error_count=1,
        interval_seconds=300,
        now=now,
    )
    assert not _source_scan_due(
        last_fetched_at=now - timedelta(minutes=59),
        error_count=1000,
        interval_seconds=300,
        now=now,
    )
    assert _source_scan_due(
        last_fetched_at=now - timedelta(hours=1),
        error_count=1000,
        interval_seconds=300,
        now=now,
    )


def test_source_scan_due_handles_naive_utc_database_timestamps():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    assert _source_scan_due(
        last_fetched_at=(now - timedelta(minutes=10)).replace(tzinfo=None),
        error_count=1,
        interval_seconds=300,
        now=now,
    )
