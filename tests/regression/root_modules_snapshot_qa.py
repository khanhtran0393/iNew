"""Independent real-data checks of media, dashboard and local readiness."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sqlite3
import statistics
import sys
import time


def main():
    root = Path(__file__).resolve().parents[2]
    out = root / 'output/productivity-repair/root-independent-review'
    data = out / ('modules-' + time.strftime('%Y%m%d-%H%M%S'))
    data.mkdir(parents=True)
    with sqlite3.connect('file:' + (root / '.task-backups/productivity-repair-20261207/before-data.db').as_posix() + '?mode=ro', uri=True) as src:
        with sqlite3.connect(data / 'ak_news.db') as dst: src.backup(dst)
    for name in ('.secret_key', '.install_id', 'license.json', 'license_state.json'):
        original = root / 'data' / name
        if original.is_file(): shutil.copy2(original, data / name)
    os.environ.update(DATA_ROOT_PATH=str(data), DATABASE_URL='sqlite:///' + (data / 'ak_news.db').as_posix())
    sys.path.insert(0, str(root))
    from app.database import SessionLocal
    from app.models import User, MediaItem, RawPost, SourceChannel
    from app.config import resolve_media_path
    from app.web.auth import create_session_token
    from app.main import app
    from fastapi.testclient import TestClient
    from app.services.media_catalog import MediaAvailability, refresh_availability
    from app.services import proc, readiness
    checks = []
    def emit(name, passed, **detail):
        value = {'check': name, 'passed': bool(passed), **detail}; checks.append(value)
        print(json.dumps(value, ensure_ascii=False), flush=True)
        (out / 'modules-qa.json').write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding='utf-8')
        assert passed, name
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    with SessionLocal() as db:
        user = db.get(User, 1)
        client.cookies.set('inew_session', create_session_token(user.id, password_hash=user.password_hash))
        refresh_availability(db)
        expected = sum(resolve_media_path(m.file_path, media_only=True) is not None for m in db.query(MediaItem).all())
    samples = []
    for _ in range(5):
        started = time.perf_counter(); response = client.get('/videos?tab=source&state=downloaded'); samples.append(round((time.perf_counter()-started)*1000, 2))
        assert response.status_code == 200
    emit('downloaded_filter_exact_real_count_and_latency', response.context['total'] == expected and statistics.median(samples) < 1000,
         expected=expected, actual=response.context['total'], samples_ms=samples, median_ms=statistics.median(samples))
    response = client.get('/dashboard')
    with SessionLocal() as db:
        expected_total = db.query(RawPost).filter(RawPost.deleted_at.is_(None)).count()
        expected_sources = db.query(SourceChannel).filter_by(is_active=True).count()
    emit('dashboard_aggregates_match_database', response.status_code == 200 and response.context['stats']['total_posts'] == expected_total
         and response.context['stats']['active_sources'] == expected_sources, expected_posts=expected_total)
    with SessionLocal() as db:
        media, source = next((m, resolve_media_path(m.file_path, media_only=True)) for m in db.query(MediaItem).all() if resolve_media_path(m.file_path, media_only=True))
        actual = data / 'raw_media' / source.name; actual.parent.mkdir(); shutil.copy2(source, actual)
        media.file_path = str(actual); media_id = media.id; db.commit(); refresh_availability(db)
        assert db.get(MediaAvailability, media_id).available
    assert actual.resolve().is_relative_to(data.resolve()); actual.unlink()
    time.sleep(5.2)
    with SessionLocal() as db:
        refresh_availability(db); available = db.get(MediaAvailability, media_id).available
    emit('externally_removed_actual_copy_reconciles', available is False)
    original_video = Path(os.environ['TEMP']) / 'inew-audit-20261207/workflow-qa/data/outputs/custom_video_e48c1d67bbee40ec9e1b15e6e3782cc7.mp4'
    async def contention():
        command = [proc.FFMPEG_BIN, '-v', 'error', '-re', '-i', str(original_video), '-t', '3', '-f', 'null', '-']
        jobs = [asyncio.create_task(proc.run_process_async(command, timeout=15)) for _ in range(2)]
        await asyncio.sleep(.3); readiness._tools.clear(); started=time.perf_counter()
        ready=await asyncio.to_thread(readiness._tool_ready, proc.FFMPEG_BIN); elapsed=time.perf_counter()-started
        completed=await asyncio.gather(*jobs)
        emit('readiness_does_not_queue_behind_real_renders', ready and elapsed < 1 and all(r[0]==0 for r in completed), seconds=round(elapsed,3), render_exitcodes=[r[0] for r in completed])
    asyncio.run(contention())
    result = readiness.build_readiness('one_click')
    emit('readiness_external_checks_are_truthfully_not_run', any(c['key']=='external_services' and c['status']=='not_run' for c in result['checks']))
    client.close()


if __name__ == '__main__': main()
