import os
import time
import json
import asyncio
import logging
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Set

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.config import settings, PROJECT_ROOT
from app.database import SessionLocal
from app.models import SystemMetric, AppSetting, RawPost, SourceChannel

logger = logging.getLogger("ak_news.benchmark")

COMPLETENESS_INTERVAL_SECONDS = 7200
SAMPLE_INTERVAL_SECONDS = 5
METRICS_RETENTION_DAYS = 7
LATENCY_TARGET_SECONDS = 3.0
# Media trees can contain tens of thousands of files.  A bounded cache keeps
# telemetry from turning into a one-minute full-disk scan while retaining a
# predictable upper bound on staleness for the displayed size.
MEDIA_SIZE_CACHE_TTL_SECONDS = 300
MEDIA_SIZE_CACHE_MAX_ROOTS = 32

COMPLETENESS_KEY = "benchmark_last_completeness"
COMPLETENESS_HISTORY_KEY = "benchmark_completeness_history"
STARTED_KEY = "benchmark_started_at"
COMPLETENESS_RESULT_KEY = "benchmark_completeness_result"
_completeness_lock = threading.Lock()
_media_size_cache: Dict[str, tuple] = {}
_media_size_cache_lock = threading.Lock()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _SafeMetricDict(dict):
    """Dict subclass whose .get(key, default) returns `default` when stored value is None."""

    def get(self, key: Any, default: Any = None) -> Any:
        val = super().get(key, default)
        if val is None and default is not None:
            return default
        return val


def _measure_db_size_mb() -> float:
    db_url = getattr(settings, "DATABASE_URL", "") or ""
    db_path: Optional[Path] = None
    if db_url.startswith("sqlite:///"):
        raw = db_url[len("sqlite:///"):].split("?", 1)[0]
        if raw and raw != ":memory:":
            p = Path(raw)
            db_path = p if p.is_absolute() else (PROJECT_ROOT / p).resolve()
    else:
        db_path = settings.data_dir / "ak_news.db"

    total = 0
    if db_path:
        for candidate in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
            try:
                if candidate.is_file():
                    total += candidate.stat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


def clear_media_size_cache() -> None:
    """Clear the bounded media-size cache (used after bulk media changes/tests)."""
    with _media_size_cache_lock:
        _media_size_cache.clear()


def _measure_media_size_mb(*, force: bool = False) -> float:
    """Return media size with bounded staleness and no unbounded history scan.

    The worker samples telemetry once per minute, while a media tree scan is
    allowed at most once per five minutes.  ``force=True`` is available to
    diagnostics that need an immediate filesystem value.
    """
    roots = tuple(str(Path(root).resolve()) for root in (settings.raw_media_dir, settings.edited_media_dir))
    now = time.monotonic()
    with _media_size_cache_lock:
        cache_key = "|".join(roots)
        cached = _media_size_cache.get(cache_key)
        if not force and cached and now - cached[0] < MEDIA_SIZE_CACHE_TTL_SECONDS:
            return cached[1]

        total = 0
        for root in roots:
            try:
                root_path = Path(root)
                if root_path.is_dir():
                    for dirpath, _, filenames in os.walk(root_path):
                        for fn in filenames:
                            try:
                                total += os.path.getsize(os.path.join(str(dirpath), fn))
                            except OSError:
                                pass
            except OSError:
                pass
        result = round(total / (1024 * 1024), 2)
        if cache_key not in _media_size_cache and len(_media_size_cache) >= MEDIA_SIZE_CACHE_MAX_ROOTS:
            oldest = min(_media_size_cache, key=lambda key: _media_size_cache[key][0])
            _media_size_cache.pop(oldest, None)
        _media_size_cache[cache_key] = (now, result)
        return result


def _percentile(sorted_vals: List[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    val = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    return round(val, 2)


def _metric_summary(db: Session, name: str, cutoff: Optional[datetime]):
    """Aggregate a metric in SQLite instead of materializing its full history."""
    q = db.query(
        func.count(SystemMetric.metric_value),
        func.avg(SystemMetric.metric_value),
        func.max(SystemMetric.metric_value),
    ).filter(SystemMetric.metric_name == name)
    if cutoff is not None:
        q = q.filter(SystemMetric.created_at >= cutoff)
    count, average, maximum = q.one()
    return {"count": int(count or 0), "avg": average, "max": maximum}


def _metric_edges(db: Session, name: str, cutoff: Optional[datetime]):
    """Read only the first and last sample required by size-growth reporting."""
    q = db.query(SystemMetric.created_at, SystemMetric.metric_value).filter(
        SystemMetric.metric_name == name)
    if cutoff is not None:
        q = q.filter(SystemMetric.created_at >= cutoff)
    first = q.order_by(SystemMetric.created_at.asc(), SystemMetric.id.asc()).first()
    last = q.order_by(SystemMetric.created_at.desc(), SystemMetric.id.desc()).first()
    return first, last


class _Sampler:
    def __init__(self):
        try:
            import psutil
            self.psutil = psutil
            self.proc = psutil.Process(os.getpid())
            self.last_io = psutil.disk_io_counters()
            self.last_t = time.time()
        except Exception:
            self.psutil = None
            self.proc = None
            self.last_io = None
            self.last_t = time.time()

    def sample(self) -> Dict[str, Any]:
        read_iops = 0.0
        write_iops = 0.0
        if self.psutil:
            try:
                now_t = time.time()
                dt = max(0.001, now_t - self.last_t)
                cur_io = self.psutil.disk_io_counters()
                if cur_io and self.last_io and dt >= 0.05:
                    d_read = max(0, cur_io.read_count - self.last_io.read_count)
                    d_write = max(0, cur_io.write_count - self.last_io.write_count)
                    read_iops = round(d_read / dt, 1)
                    write_iops = round(d_write / dt, 1)
                self.last_io = cur_io
                self.last_t = now_t
            except Exception:
                pass

        if not self.proc:
            return {"cpu": 0.0, "ram_mb": 0.0, "threads": 1, "read_iops": read_iops, "write_iops": write_iops}
        try:
            cpu = self.proc.cpu_percent(interval=None)
            mem = self.proc.memory_info().rss / (1024 * 1024)
            threads = self.proc.num_threads()
            return {
                "cpu": round(float(cpu), 1),
                "ram_mb": round(float(mem), 1),
                "threads": int(threads),
                "read_iops": read_iops,
                "write_iops": write_iops,
            }
        except Exception:
            return {"cpu": 0.0, "ram_mb": 0.0, "threads": 1, "read_iops": read_iops, "write_iops": write_iops}


_sampler_instance = _Sampler()


def benchmark_started_at(db: Optional[Session] = None) -> Optional[datetime]:
    owns_db = False
    active_db = db
    if active_db is None:
        active_db = SessionLocal()
        owns_db = True
    try:
        setting = active_db.query(AppSetting).filter(AppSetting.key == STARTED_KEY).first()
        if setting and setting.value:
            try:
                dt = datetime.fromisoformat(setting.value)
                if dt.tzinfo is not None:
                    dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                return dt
            except Exception:
                pass
        first_metric = active_db.query(func.min(SystemMetric.created_at)).scalar()
        return first_metric
    finally:
        if owns_db:
            active_db.close()


def restart_benchmark() -> None:
    db: Session = SessionLocal()
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        setting = db.query(AppSetting).filter(AppSetting.key == STARTED_KEY).first()
        if not setting:
            setting = AppSetting(key=STARTED_KEY, value=now_iso)
            db.add(setting)
        else:
            setting.value = now_iso
        db.query(AppSetting).filter(AppSetting.key.in_(
            (COMPLETENESS_KEY, COMPLETENESS_HISTORY_KEY, COMPLETENESS_RESULT_KEY)
        )).delete(synchronize_session=False)
        db.commit()
        logger.info(f"Benchmark timer restarted at {now_iso}")
    finally:
        db.close()


def store_completeness(score: float) -> None:
    db: Session = SessionLocal()
    try:
        s_last = db.query(AppSetting).filter(AppSetting.key == COMPLETENESS_KEY).first()
        if not s_last:
            s_last = AppSetting(key=COMPLETENESS_KEY, value=str(score))
            db.add(s_last)
        else:
            s_last.value = str(score)

        s_hist = db.query(AppSetting).filter(AppSetting.key == COMPLETENESS_HISTORY_KEY).first()
        history = []
        if s_hist and s_hist.value:
            try:
                history = json.loads(s_hist.value)
            except Exception:
                history = []

        history.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "score": round(score, 2), "status": "score_only",
            "expected": None, "missing": None,
        })
        history = history[-100:]

        if not s_hist:
            s_hist = AppSetting(key=COMPLETENESS_HISTORY_KEY, value=json.dumps(history))
            db.add(s_hist)
        else:
            s_hist.value = json.dumps(history)

        db.commit()
    finally:
        db.close()


def completeness_history() -> List[Dict[str, Any]]:
    db: Session = SessionLocal()
    try:
        s_hist = db.query(AppSetting).filter(AppSetting.key == COMPLETENESS_HISTORY_KEY).first()
        if s_hist and s_hist.value:
            try:
                parsed = json.loads(s_hist.value)
                if isinstance(parsed, list):
                    return parsed
            except Exception:
                pass
        return []
    finally:
        db.close()


def last_completeness() -> float:
    db: Session = SessionLocal()
    try:
        s_last = db.query(AppSetting).filter(AppSetting.key == COMPLETENESS_KEY).first()
        if s_last and s_last.value:
            try:
                return float(s_last.value)
            except Exception:
                pass
        return 0.0
    finally:
        db.close()


def latency_stats(hours: int = 24) -> Dict[str, Any]:
    db: Session = SessionLocal()
    try:
        now = _utcnow()
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else benchmark_started_at(db)

        q = db.query(RawPost.created_at, RawPost.published_at_source, RawPost.ingest_method).join(
            SourceChannel, RawPost.source_id == SourceChannel.id
        ).filter(SourceChannel.source_type == "telegram")
        if cutoff is not None:
            q = q.filter(RawPost.created_at >= cutoff)
        rows = q.all()

        lags: List[float] = []
        live_count = 0
        catchup_count = 0
        for created_at, pub_src, ingest_method in rows:
            if ingest_method == "catchup":
                catchup_count += 1
            elif ingest_method == "live":
                live_count += 1
            if created_at and pub_src:
                c_naive = created_at.astimezone(timezone.utc).replace(tzinfo=None) if created_at.tzinfo else created_at
                p_naive = pub_src.astimezone(timezone.utc).replace(tzinfo=None) if pub_src.tzinfo else pub_src
                lag = (c_naive - p_naive).total_seconds()
                if 0.0 <= lag <= 86400.0:
                    lags.append(lag)

        lags.sort()
        total_events = live_count + catchup_count
        catchup_pct = round((catchup_count / total_events) * 100, 1) if total_events > 0 else None

        if not lags:
            return _SafeMetricDict({
                "p50": None,
                "p90": None,
                "p99": None,
                "under_target_percent": None,
                "live_count": live_count,
                "catchup_count": catchup_count,
                "recovered_by_catchup_percent": catchup_pct,
                "delivery_p50": None,
                "processing_p50": None,
                "target": LATENCY_TARGET_SECONDS,
            })

        p50 = _percentile(lags, 50)
        p90 = _percentile(lags, 90)
        p99 = _percentile(lags, 99)
        under_target = round((sum(1 for x in lags if x < LATENCY_TARGET_SECONDS) / len(lags)) * 100, 1)

        return _SafeMetricDict({
            "p50": p50,
            "p90": p90,
            "p99": p99,
            "under_target_percent": under_target,
            "live_count": live_count,
            "catchup_count": catchup_count,
            "recovered_by_catchup_percent": catchup_pct,
            "delivery_p50": p50,
                "processing_p50": None,
            "target": LATENCY_TARGET_SECONDS,
        })
    finally:
        db.close()


def resource_stats(hours: int = 24) -> Dict[str, Any]:
    live = _sampler_instance.sample()
    db: Session = SessionLocal()
    try:
        now = _utcnow()
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else benchmark_started_at(db)

        summaries = {
            name: _metric_summary(db, name, cutoff)
            for name in ("cpu_percent", "memory_rss_mb", "read_iops", "write_iops")
        }
        samples = max(summaries["cpu_percent"]["count"], summaries["memory_rss_mb"]["count"])

        cpu = summaries["cpu_percent"]
        rss = summaries["memory_rss_mb"]
        read = summaries["read_iops"]
        write = summaries["write_iops"]
        cpu_avg = round(cpu["avg"], 1) if cpu["avg"] is not None else float(live["cpu"])
        cpu_max = round(cpu["max"], 1) if cpu["max"] is not None else float(live["cpu"])
        ram_avg = round(rss["avg"], 1) if rss["avg"] is not None else float(live["ram_mb"])
        ram_max = round(rss["max"], 1) if rss["max"] is not None else float(live["ram_mb"])

        read_avg = round(read["avg"], 1) if read["avg"] is not None else float(live.get("read_iops", 0.0))
        read_max = round(read["max"], 1) if read["max"] is not None else float(live.get("read_iops", 0.0))
        write_avg = round(write["avg"], 1) if write["avg"] is not None else float(live.get("write_iops", 0.0))
        write_max = round(write["max"], 1) if write["max"] is not None else float(live.get("write_iops", 0.0))

        cur_db_mb = _measure_db_size_mb()
        cur_media_mb = _measure_media_size_mb()

        db_first, db_last = _metric_edges(db, "db_size_mb", cutoff)
        media_first, media_last = _metric_edges(db, "media_mb", cutoff)
        last_db_mb = round(float(db_last.metric_value), 2) if db_last else cur_db_mb
        last_media_mb = round(float(media_last.metric_value), 2) if media_last else cur_media_mb

        def _growth_per_day(first, last) -> float:
            if not first or not last or first.created_at == last.created_at:
                return 0.0
            dt_first, val_first = first.created_at, first.metric_value
            dt_last, val_last = last.created_at, last.metric_value
            if not dt_first or not dt_last:
                return 0.0
            days = (dt_last - dt_first).total_seconds() / 86400.0
            if days <= 0.001:
                return 0.0
            return round((float(val_last) - float(val_first)) / days, 2)

        media_growth = _growth_per_day(media_first, media_last) if media_last else None
        db_growth = _growth_per_day(db_first, db_last)

        tg_channels = db.query(SourceChannel).filter(
            SourceChannel.source_type == "telegram",
            SourceChannel.is_active == True,
            SourceChannel.is_deleted.is_(False),
        ).count()

        post_q = db.query(func.count(RawPost.id))
        if cutoff is not None:
            post_q = post_q.filter(RawPost.created_at >= cutoff)
        post_count = int(post_q.scalar() or 0)

        if hours and hours > 0:
            span_hours = float(hours)
        else:
            started = benchmark_started_at(db)
            span_hours = max(1.0, (now - started).total_seconds() / 3600.0) if started else 24.0

        posts_per_hour = round(post_count / span_hours, 1) if span_hours > 0 else 0.0

        minute_expr = func.strftime("%Y-%m-%d %H:%M", SystemMetric.created_at)
        minute_q = db.query(func.count(func.distinct(minute_expr))).filter(
            SystemMetric.metric_name.in_(("cpu_percent", "memory_rss_mb")))
        if cutoff is not None:
            minute_q = minute_q.filter(SystemMetric.created_at >= cutoff)
        distinct_mins = int(minute_q.scalar() or 0)
        expected_mins = max(1.0, span_hours * 60.0)
        uptime_pct = round(min(100.0, (distinct_mins / expected_mins) * 100.0), 1) if samples > 0 else 0.0

        return {
            # Flat keys (benchmark_report.py & legacy consumers)
            "cpu_current": live["cpu"],
            "cpu_avg": cpu_avg,
            "cpu_max": cpu_max,
            "ram_current_mb": live["ram_mb"],
            "ram_avg": ram_avg,
            "ram_avg_mb": ram_avg,
            "ram_max": ram_max,
            "ram_max_mb": ram_max,
            "threads": live["threads"],
            # Structured keys (benchmark.html)
            "samples": samples,
            "channels": tg_channels,
            "uptime_percent": uptime_pct,
            "cpu": {"avg": cpu_avg, "max": cpu_max, "current": live["cpu"]},
            "rss": {"avg": ram_avg, "max": ram_max, "current": live["ram_mb"]},
            "read_iops": {"avg": read_avg, "max": read_max},
            "write_iops": {"avg": write_avg, "max": write_max},
            "last": {"media_mb": last_media_mb, "db_size_mb": last_db_mb},
            "media_growth_mb_day": media_growth,
            "db_growth_mb_day": db_growth,
            "posts_per_hour": posts_per_hour,
        }
    finally:
        db.close()


def hourly_series(hours: int = 24) -> List[Dict[str, Any]]:
    db: Session = SessionLocal()
    try:
        now = _utcnow()
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else benchmark_started_at(db)

        metric_hour = func.strftime("%Y-%m-%d %H:00:00", SystemMetric.created_at)
        metric_minute = func.strftime("%Y-%m-%d %H:%M", SystemMetric.created_at)
        m_q = db.query(
            metric_hour.label("hour"), SystemMetric.metric_name,
            func.count(SystemMetric.metric_value).label("samples"),
            func.avg(SystemMetric.metric_value).label("average"),
            func.max(SystemMetric.metric_value).label("maximum"),
        ).filter(SystemMetric.metric_name.in_(("cpu_percent", "memory_rss_mb", "read_iops", "write_iops")))
        p_hour = func.strftime("%Y-%m-%d %H:00:00", RawPost.created_at)
        p_q = db.query(p_hour.label("hour"), func.count(RawPost.id).label("posts"))
        if cutoff is not None:
            m_q = m_q.filter(SystemMetric.created_at >= cutoff)
            p_q = p_q.filter(RawPost.created_at >= cutoff)
        m_rows = m_q.group_by(metric_hour, SystemMetric.metric_name).all()
        connection_q = db.query(
            metric_hour.label("hour"),
            func.count(func.distinct(metric_minute)).label("minutes"),
        ).group_by(metric_hour)
        if cutoff is not None:
            connection_q = connection_q.filter(SystemMetric.created_at >= cutoff)
        connection_rows = connection_q.all()
        post_rows = p_q.group_by(p_hour).all()

        buckets: Dict[datetime, Dict[str, Any]] = {}

        def _get_bucket(value) -> Dict[str, Any]:
            if not value:
                return {}
            hr = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            if hr not in buckets:
                buckets[hr] = {"cpu_sum": 0.0, "cpu_count": 0, "cpu_max": 0.0,
                               "rss_max": 0.0, "iops_sum": 0.0, "iops_count": 0,
                               "posts": 0, "minutes": 0}
            return buckets[hr]

        for m_hour, m_name, sample_count, average, maximum in m_rows:
            b = _get_bucket(m_hour)
            if not b:
                continue
            sample_count = int(sample_count or 0)
            if m_name == "cpu_percent":
                b["cpu_sum"] += float(average or 0.0) * sample_count
                b["cpu_count"] += sample_count
                b["cpu_max"] = max(b["cpu_max"], float(maximum or 0.0))
            elif m_name == "memory_rss_mb":
                b["rss_max"] = max(b["rss_max"], float(maximum or 0.0))
            elif m_name in ("read_iops", "write_iops"):
                b["iops_sum"] += float(average or 0.0) * sample_count
                b["iops_count"] += sample_count

        for hour, minutes in connection_rows:
            b = _get_bucket(hour)
            if b:
                b["minutes"] = int(minutes or 0)

        for hour, count in post_rows:
            b = _get_bucket(hour)
            if b:
                b["posts"] = int(count or 0)

        series = []
        for hr in sorted(buckets.keys()):
            b = buckets[hr]
            connected_pct = round(min(100.0, (b["minutes"] / 60.0) * 100.0), 1) if b["minutes"] else 0.0
            series.append({
                "hour": hr,
                "cpu": round(b["cpu_sum"] / b["cpu_count"], 1) if b["cpu_count"] else 0.0,
                "cpu_max": round(b["cpu_max"], 1),
                "rss": round(b["rss_max"], 1),
                "iops": round(b["iops_sum"] / b["iops_count"], 1) if b["iops_count"] else 0.0,
                "posts": b["posts"],
                "connected": int(round(connected_pct)),
            })
        return series
    finally:
        db.close()


def stored_message_ids(source_id: int) -> Set[int]:
    db: Session = SessionLocal()
    try:
        rows = db.query(RawPost.telegram_message_id).filter(
            RawPost.source_id == source_id,
            RawPost.telegram_message_id.isnot(None)
        ).all()
        return {r[0] for r in rows if r[0]}
    finally:
        db.close()


def prune_old_metrics(db: Optional[Session] = None, retention_days: int = METRICS_RETENTION_DAYS) -> int:
    cutoff = _utcnow() - timedelta(days=retention_days)
    owns_db = False
    active_db = db
    if active_db is None:
        active_db = SessionLocal()
        owns_db = True
    try:
        deleted = active_db.query(SystemMetric).filter(SystemMetric.created_at < cutoff).delete(synchronize_session=False)
        active_db.commit()
        if deleted > 0:
            logger.info(f"Pruned {deleted} old SystemMetric records (older than {retention_days} days).")
        return deleted
    except Exception as e:
        active_db.rollback()
        logger.warning(f"Failed to prune old system metrics: {e}")
        return 0
    finally:
        if owns_db:
            active_db.close()


def per_source_stats(hours: int = 24) -> List[Dict[str, Any]]:
    """Use stored Telegram timestamps and ingestion methods; unknown stays unknown."""
    with SessionLocal() as db:
        cutoff = _utcnow() - timedelta(hours=hours) if hours > 0 else benchmark_started_at(db)
        sources = db.query(SourceChannel).filter(
            SourceChannel.source_type == "telegram", SourceChannel.is_active.is_(True),
            SourceChannel.is_deleted.is_(False),
        ).order_by(SourceChannel.title.asc()).all()
        rows = []
        for source in sources:
            query = db.query(RawPost.created_at, RawPost.published_at_source, RawPost.ingest_method).filter(
                RawPost.source_id == source.id
            )
            if cutoff is not None:
                query = query.filter(RawPost.created_at >= cutoff)
            posts = query.all()
            lags = []
            for created, published, _ in posts:
                if created is not None and published is not None:
                    created = created.astimezone(timezone.utc).replace(tzinfo=None) if created.tzinfo else created
                    published = published.astimezone(timezone.utc).replace(tzinfo=None) if published.tzinfo else published
                    lag = (created - published).total_seconds()
                    if 0 <= lag <= 86400:
                        lags.append(lag)
            rows.append({
                "source": source, "total": len(posts),
                "live": sum(method == "live" for _, _, method in posts),
                "catchup": sum(method == "catchup" for _, _, method in posts),
                "unknown": sum(method not in ("live", "catchup") for _, _, method in posts),
                "p50": _percentile(sorted(lags), 50),
            })
        return rows


def completeness_check_running() -> bool:
    return _completeness_lock.locked()


def last_completeness_result() -> Optional[Dict[str, Any]]:
    with SessionLocal() as db:
        row = db.query(AppSetting).filter_by(key=COMPLETENESS_RESULT_KEY).first()
        try:
            result = json.loads(row.value) if row and row.value else None
            return result if isinstance(result, dict) else None
        except (TypeError, ValueError):
            return None


def _save_completeness_result(result: Dict[str, Any]) -> None:
    with SessionLocal() as db:
        row = db.query(AppSetting).filter_by(key=COMPLETENESS_RESULT_KEY).first()
        value = json.dumps(result, ensure_ascii=False)
        if row is None:
            db.add(AppSetting(key=COMPLETENESS_RESULT_KEY, value=value))
        else:
            row.value = value
        hist = db.query(AppSetting).filter_by(key=COMPLETENESS_HISTORY_KEY).first()
        try:
            history = json.loads(hist.value) if hist and hist.value else []
        except (TypeError, ValueError):
            history = []
        if not isinstance(history, list):
            history = []
        # A failed/unavailable comparison has no measured denominator or score.
        history.append(result)
        encoded = json.dumps(history[-100:], ensure_ascii=False)
        if hist is None:
            db.add(AppSetting(key=COMPLETENESS_HISTORY_KEY, value=encoded))
        else:
            hist.value = encoded
        db.commit()


async def run_completeness_check() -> Dict[str, Any]:
    """Compare real remote Telegram history to stored message IDs without sending messages."""
    if not _completeness_lock.acquire(blocking=False):
        return {"status": "running", "error": "Một lượt đối chiếu đang chạy."}
    now = datetime.now(timezone.utc)
    result = {
        "checked_at": now.isoformat(), "timestamp": now.isoformat(),
        "status": "unavailable", "expected": None, "missing": None,
        "unrecovered": None, "miss_percent": None, "channels": 0,
        "configured_channels": 0, "per_channel": [], "errors": [],
    }
    try:
        with SessionLocal() as db:
            sources = db.query(SourceChannel).filter(
                SourceChannel.source_type == "telegram", SourceChannel.is_active.is_(True),
                SourceChannel.is_deleted.is_(False),
            ).order_by(SourceChannel.id.asc()).all()
            from app.services.telegram_sources import telegram_source_identifier
            channels = [(source.id, source.title, telegram_source_identifier(source)) for source in sources]
        result["configured_channels"] = len(channels)
        if not channels:
            result["error"] = "Chưa có kênh Telegram đang theo dõi để đối chiếu."
        else:
            from app.services.telegram_ingestion import ingestion_service
            client = ingestion_service.client
            if client is None or not ingestion_service.is_connected():
                result["error"] = "Chưa đăng nhập tài khoản Telegram. Hãy kết nối tại Cài đặt Telegram để đối chiếu lịch sử 24 giờ."
            elif not await asyncio.wait_for(client.is_user_authorized(), timeout=15):
                result["error"] = "Phiên Telegram chưa được xác thực. Hãy đăng nhập lại tại Cài đặt Telegram."
            else:
                cutoff = now - timedelta(hours=24)
                for source_id, title, identifier in channels:
                    if not identifier:
                        result["errors"].append({"title": title, "error": "Kênh chưa có tên hoặc mã Telegram."})
                        continue
                    try:
                        async def inspect_channel():
                            expected_ids = set()
                            exhausted = True
                            count = 0
                            async for message in client.iter_messages(identifier, limit=5000):
                                count += 1
                                published = message.date
                                if published is None:
                                    continue
                                if published.tzinfo is None:
                                    published = published.replace(tzinfo=timezone.utc)
                                if published < cutoff:
                                    break
                                if published > now:
                                    continue
                                if message.message or message.media:
                                    expected_ids.add(message.id)
                            else:
                                exhausted = count < 5000
                            if not exhausted:
                                raise RuntimeError("Kênh vượt giới hạn 5.000 tin/lượt; chưa đối chiếu đủ 24 giờ.")
                            return expected_ids
                        expected_ids = await asyncio.wait_for(inspect_channel(), timeout=60)
                        present = stored_message_ids(source_id)
                        missing_ids = sorted(expected_ids - present)
                        result["per_channel"].append({
                            "source_id": source_id, "title": title, "expected": len(expected_ids),
                            "missing": len(missing_ids), "unrecovered": len(missing_ids), "missing_ids": missing_ids,
                        })
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        result["errors"].append({"title": title, "error": str(exc)[:300] or type(exc).__name__})
                measured = result["per_channel"]
                if measured:
                    result["channels"] = len(measured)
                    result["expected"] = sum(row["expected"] for row in measured)
                    result["missing"] = sum(row["missing"] for row in measured)
                    result["unrecovered"] = result["missing"]
                    result["miss_percent"] = round(result["missing"] / result["expected"] * 100, 2) if result["expected"] else None
                    result["status"] = "partial" if result["errors"] else "complete"
                if result["errors"]:
                    result["error"] = "Một số kênh chưa đối chiếu được; số liệu chỉ gồm các kênh kiểm tra thành công."
        _save_completeness_result(result)
        return result
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        result["error"] = str(exc)[:300] or type(exc).__name__
        _save_completeness_result(result)
        return result
    finally:
        _completeness_lock.release()


async def benchmark_worker_loop():
    logger.info("Benchmark sampling worker started.")
    tick = 0
    pending_check = None
    while True:
        try:
            sample = _sampler_instance.sample()
            media_mb = _measure_media_size_mb()
            db_mb = _measure_db_size_mb()
            db: Session = SessionLocal()
            try:
                now = _utcnow()
                db.add(SystemMetric(metric_name="cpu_percent", metric_value=float(sample.get("cpu", 0.0)), created_at=now))
                db.add(SystemMetric(metric_name="memory_rss_mb", metric_value=float(sample.get("ram_mb", 0.0)), created_at=now))
                db.add(SystemMetric(metric_name="threads_count", metric_value=float(sample.get("threads", 1)), created_at=now))
                db.add(SystemMetric(metric_name="read_iops", metric_value=float(sample.get("read_iops", 0.0)), created_at=now))
                db.add(SystemMetric(metric_name="write_iops", metric_value=float(sample.get("write_iops", 0.0)), created_at=now))
                db.add(SystemMetric(metric_name="media_mb", metric_value=float(media_mb), created_at=now))
                db.add(SystemMetric(metric_name="db_size_mb", metric_value=float(db_mb), created_at=now))
                db.commit()

                tick += 1
                if tick % 60 == 1:
                    prune_old_metrics(db)
            except Exception as e_db:
                db.rollback()
                logger.debug(f"Error persisting system metric sample: {e_db}")
            finally:
                db.close()
            if tick % (COMPLETENESS_INTERVAL_SECONDS // 60) == 1:
                from app.services.telegram_ingestion import ingestion_service
                if ingestion_service.is_connected() and (pending_check is None or pending_check.done()):
                    # Network history checks may take minutes; telemetry must keep sampling.
                    pending_check = asyncio.create_task(run_completeness_check())
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"Benchmark sampling tick skipped: {e}")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            break
    if pending_check is not None and not pending_check.done():
        pending_check.cancel()
        await asyncio.gather(pending_check, return_exceptions=True)
