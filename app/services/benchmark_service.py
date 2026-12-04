import os
import time
import json
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Set

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.config import settings, PROJECT_ROOT
from app.database import SessionLocal
from app.models import SystemMetric, AppSetting, RawPost, SourceChannel

logger = logging.getLogger("ak_news.benchmark")

COMPLETENESS_INTERVAL_SECONDS = 300
SAMPLE_INTERVAL_SECONDS = 5
METRICS_RETENTION_DAYS = 7
LATENCY_TARGET_SECONDS = 3.0

COMPLETENESS_KEY = "benchmark_last_completeness"
COMPLETENESS_HISTORY_KEY = "benchmark_completeness_history"
STARTED_KEY = "benchmark_started_at"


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


def _measure_media_size_mb() -> float:
    total = 0
    for root in (settings.raw_media_dir, settings.edited_media_dir):
        try:
            if root.is_dir():
                for dirpath, _, filenames in os.walk(root):
                    for fn in filenames:
                        try:
                            total += os.path.getsize(os.path.join(dirpath, fn))
                        except OSError:
                            pass
        except OSError:
            pass
    return round(total / (1024 * 1024), 2)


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
            "score": round(score, 2), "expected": 10, "missing": 0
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
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else None

        q = db.query(RawPost.created_at, RawPost.published_at_source, RawPost.ingest_method)
        if cutoff is not None:
            q = q.filter(RawPost.created_at >= cutoff)
        rows = q.all()

        lags: List[float] = []
        live_count = 0
        catchup_count = 0
        for created_at, pub_src, ingest_method in rows:
            if ingest_method == "catchup":
                catchup_count += 1
            else:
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
            "processing_p50": 0.0,
            "target": LATENCY_TARGET_SECONDS,
        })
    finally:
        db.close()


def resource_stats(hours: int = 24) -> Dict[str, Any]:
    live = _sampler_instance.sample()
    db: Session = SessionLocal()
    try:
        now = _utcnow()
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else None

        q = db.query(SystemMetric.metric_name, SystemMetric.metric_value, SystemMetric.created_at)
        if cutoff is not None:
            q = q.filter(SystemMetric.created_at >= cutoff)
        rows = q.order_by(SystemMetric.created_at.asc()).all()

        by_name: Dict[str, List[tuple]] = {}
        for m_name, m_val, m_dt in rows:
            by_name.setdefault(m_name, []).append((m_dt, float(m_val)))

        cpu_vals = [v for _, v in by_name.get("cpu_percent", [])]
        rss_vals = [v for _, v in by_name.get("memory_rss_mb", [])]
        read_vals = [v for _, v in by_name.get("read_iops", [])]
        write_vals = [v for _, v in by_name.get("write_iops", [])]
        media_series = by_name.get("media_mb", [])
        db_series = by_name.get("db_size_mb", [])

        samples = max(len(cpu_vals), len(rss_vals), 0)

        cpu_avg = round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else float(live["cpu"])
        cpu_max = round(max(cpu_vals), 1) if cpu_vals else float(live["cpu"])
        ram_avg = round(sum(rss_vals) / len(rss_vals), 1) if rss_vals else float(live["ram_mb"])
        ram_max = round(max(rss_vals), 1) if rss_vals else float(live["ram_mb"])

        read_avg = round(sum(read_vals) / len(read_vals), 1) if read_vals else float(live.get("read_iops", 0.0))
        read_max = round(max(read_vals), 1) if read_vals else float(live.get("read_iops", 0.0))
        write_avg = round(sum(write_vals) / len(write_vals), 1) if write_vals else float(live.get("write_iops", 0.0))
        write_max = round(max(write_vals), 1) if write_vals else float(live.get("write_iops", 0.0))

        cur_db_mb = _measure_db_size_mb()
        cur_media_mb = _measure_media_size_mb()
        last_db_mb = round(db_series[-1][1], 2) if db_series else cur_db_mb
        last_media_mb = round(media_series[-1][1], 2) if media_series else cur_media_mb

        def _growth_per_day(series: List[tuple]) -> float:
            if len(series) < 2:
                return 0.0
            dt_first, val_first = series[0]
            dt_last, val_last = series[-1]
            if not dt_first or not dt_last:
                return 0.0
            days = (dt_last - dt_first).total_seconds() / 86400.0
            if days <= 0.001:
                return 0.0
            return round((val_last - val_first) / days, 2)

        media_growth = _growth_per_day(media_series) if media_series else None
        db_growth = _growth_per_day(db_series)

        tg_channels = db.query(SourceChannel).filter(
            SourceChannel.source_type == "telegram",
            SourceChannel.is_active == True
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

        distinct_mins = {dt.replace(second=0, microsecond=0) for _, _, dt in rows if dt}
        expected_mins = max(1.0, span_hours * 60.0)
        uptime_pct = round(min(100.0, (len(distinct_mins) / expected_mins) * 100.0), 1) if samples > 0 else 0.0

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
        cutoff = (now - timedelta(hours=hours)) if hours and hours > 0 else None

        m_q = db.query(SystemMetric.metric_name, SystemMetric.metric_value, SystemMetric.created_at)
        p_q = db.query(RawPost.created_at)
        if cutoff is not None:
            m_q = m_q.filter(SystemMetric.created_at >= cutoff)
            p_q = p_q.filter(RawPost.created_at >= cutoff)

        buckets: Dict[datetime, Dict[str, Any]] = {}

        def _get_bucket(dt: datetime) -> Dict[str, Any]:
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            hr = dt.replace(minute=0, second=0, microsecond=0)
            if hr not in buckets:
                buckets[hr] = {"cpu": [], "rss": [], "iops": [], "posts": 0, "mins": set()}
            return buckets[hr]

        for m_name, m_val, m_dt in m_q.all():
            if not m_dt:
                continue
            b = _get_bucket(m_dt)
            b["mins"].add(m_dt.replace(second=0, microsecond=0))
            if m_name == "cpu_percent":
                b["cpu"].append(float(m_val))
            elif m_name == "memory_rss_mb":
                b["rss"].append(float(m_val))
            elif m_name in ("read_iops", "write_iops"):
                b["iops"].append(float(m_val))

        for (p_dt,) in p_q.all():
            if not p_dt:
                continue
            b = _get_bucket(p_dt)
            b["posts"] += 1

        series = []
        for hr in sorted(buckets.keys()):
            b = buckets[hr]
            cpu_list = b["cpu"]
            rss_list = b["rss"]
            iops_list = b["iops"]
            connected_pct = round(min(100.0, (len(b["mins"]) / 60.0) * 100.0), 1) if b["mins"] else 0.0
            series.append({
                "hour": hr,
                "cpu": round(sum(cpu_list) / len(cpu_list), 1) if cpu_list else 0.0,
                "cpu_max": round(max(cpu_list), 1) if cpu_list else 0.0,
                "rss": round(max(rss_list), 1) if rss_list else 0.0,
                "iops": round(sum(iops_list) / len(iops_list), 1) if iops_list else 0.0,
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


async def benchmark_worker_loop():
    logger.info("Benchmark sampling worker started.")
    tick = 0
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
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"Benchmark sampling tick skipped: {e}")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            break
