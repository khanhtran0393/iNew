from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.services.benchmark_service as benchmark
from app.models import Base, SystemMetric


def test_media_size_measurement_uses_bounded_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(benchmark.settings, "DATA_ROOT_PATH", str(tmp_path))
    media = tmp_path / "raw_media"
    media.mkdir()
    (media / "clip.bin").write_bytes(b"x" * (1024 * 1024))

    now = {"value": 100.0}
    walks = {"count": 0}
    original_walk = benchmark.os.walk

    def counting_walk(root):
        walks["count"] += 1
        yield from original_walk(root)

    monkeypatch.setattr(benchmark.time, "monotonic", lambda: now["value"])
    monkeypatch.setattr(benchmark.os, "walk", counting_walk)
    benchmark.clear_media_size_cache()

    assert benchmark._measure_media_size_mb() == 1.0
    assert benchmark._measure_media_size_mb() == 1.0
    assert walks["count"] == 2

    (media / "new-clip.bin").write_bytes(b"y" * (1024 * 1024))
    assert benchmark._measure_media_size_mb() == 1.0
    assert walks["count"] == 2

    now["value"] += benchmark.MEDIA_SIZE_CACHE_TTL_SECONDS - 1
    benchmark._measure_media_size_mb()
    assert walks["count"] == 2

    now["value"] += 2
    assert benchmark._measure_media_size_mb() == 2.0
    assert walks["count"] == 4

    (media / "another-clip.bin").write_bytes(b"z" * (1024 * 1024))
    assert benchmark._measure_media_size_mb(force=True) == 3.0
    assert walks["count"] == 6


def test_resource_stats_aggregates_history_and_preserves_output(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    now = benchmark._utcnow()
    first = (now - timedelta(hours=1)).replace(minute=5, second=0, microsecond=0)
    last = first + timedelta(minutes=10)
    rows = []
    values = {
        "cpu_percent": (10, 20),
        "memory_rss_mb": (100, 200),
        "read_iops": (2, 4),
        "write_iops": (4, 8),
        "media_mb": (100, 200),
        "db_size_mb": (50, 150),
    }
    for name, pair in values.items():
        for created, value in zip((first, last), pair):
            rows.append(SystemMetric(metric_name=name, metric_value=value, created_at=created))
    with factory() as db:
        db.add_all(rows)
        db.commit()

    statements = []
    event.listen(engine, "before_cursor_execute",
                 lambda _conn, _cursor, statement, _params, _context, _executemany: statements.append(statement.upper()))
    monkeypatch.setattr(benchmark, "SessionLocal", factory)
    monkeypatch.setattr(benchmark, "_sampler_instance", SimpleNamespace(sample=lambda: {
        "cpu": 30, "ram_mb": 300, "threads": 2, "read_iops": 6, "write_iops": 10,
    }))
    monkeypatch.setattr(benchmark, "_measure_db_size_mb", lambda: 150)
    monkeypatch.setattr(benchmark.settings, "DATA_ROOT_PATH", str(tmp_path))
    benchmark.clear_media_size_cache()

    stats = benchmark.resource_stats(hours=24)
    assert stats["samples"] == 2
    assert stats["cpu"] == {"avg": 15.0, "max": 20.0, "current": 30}
    assert stats["rss"] == {"avg": 150.0, "max": 200.0, "current": 300}
    assert stats["read_iops"] == {"avg": 3.0, "max": 4.0}
    assert stats["write_iops"] == {"avg": 6.0, "max": 8.0}
    assert stats["last"] == {"media_mb": 200.0, "db_size_mb": 150.0}
    assert stats["media_growth_mb_day"] == 14400.0
    assert stats["db_growth_mb_day"] == 14400.0
    assert stats["channels"] == 0
    assert "cpu_avg" in stats and "ram_avg_mb" in stats and "uptime_percent" in stats
    metric_queries = [sql for sql in statements if "FROM SYSTEM_METRICS" in sql]
    assert any("AVG(" in sql and "MAX(" in sql for sql in metric_queries)
    assert all(any(token in sql for token in ("AVG(", "MAX(", "COUNT(", "LIMIT")) for sql in metric_queries)

    hourly = benchmark.hourly_series(hours=24)
    assert len(hourly) == 1
    assert hourly[0]["cpu"] == 15.0
    assert hourly[0]["cpu_max"] == 20.0
    assert hourly[0]["rss"] == 200.0
    assert hourly[0]["iops"] == 4.5
    assert hourly[0]["connected"] == 3
    assert hourly[0]["posts"] == 0
    assert any("GROUP BY" in sql and "STRFTIME" in sql for sql in statements if "FROM SYSTEM_METRICS" in sql)
    engine.dispose()
