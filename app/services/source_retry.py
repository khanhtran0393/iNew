"""Shared bounded retry scheduling for background source collectors."""
from datetime import datetime, timedelta, timezone


MAX_SOURCE_BACKOFF_SECONDS = 60 * 60


def source_scan_due(*, last_fetched_at, error_count, interval_seconds, now=None,
                    max_backoff_seconds=MAX_SOURCE_BACKOFF_SECONDS):
    """Return whether a source may be scanned without retrying too aggressively.

    Database timestamps are stored as naive UTC values. A failed scan doubles
    the normal polling interval, up to the configured cap. A source with no
    previous attempt is immediately eligible.
    """
    if last_fetched_at is None:
        return True

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)

    previous = last_fetched_at
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    else:
        previous = previous.astimezone(timezone.utc)

    base_interval = max(1, int(interval_seconds))
    failures = max(0, int(error_count or 0))
    exponent = min(failures, 20)
    delay = min(max(1, int(max_backoff_seconds)), base_interval * (2 ** exponent))
    return current >= previous + timedelta(seconds=delay)
