"""Process-local non-blocking locks for source fetch operations."""
import threading


_registry_lock = threading.Lock()
_source_locks = {}


def try_acquire_source_scan(source_type: str, source_id: int):
    """Claim one collector/source pair or return None if a scan is in flight."""
    key = (str(source_type or "").strip().lower(), int(source_id))
    with _registry_lock:
        lock = _source_locks.setdefault(key, threading.Lock())
    return lock if lock.acquire(blocking=False) else None
