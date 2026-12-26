"""Exercise concurrent original editor TTS requests using saved voice and real text."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import uuid


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    # Load the configured source location before selecting the disposable copy.
    from app.config import settings
    from sqlalchemy.engine import make_url
    original_data = settings.data_dir
    original_db = Path(make_url(settings.DATABASE_URL).database).resolve()
    output = root / 'output' / 'blocker-repair-20261208' / ('editor-voice-' + uuid.uuid4().hex[:8])
    data = output / 'data'
    data.mkdir(parents=True)
    with sqlite3.connect(original_db.as_uri() + '?mode=ro', uri=True) as source:
        with sqlite3.connect(data / 'ak_news.db') as target:
            source.backup(target)
    key = original_data / '.secret_key'
    if key.is_file():
        shutil.copy2(key, data / key.name)
    settings.DATA_ROOT_PATH = data
    settings.DATABASE_URL = 'sqlite:///' + (data / 'ak_news.db').as_posix()
    from app.database import SessionLocal
    from app.models import RawPost, User
    from app.services.runtime_config import apply_saved_config
    from app.services.voice_studio import get_default_video_voice
    from app.web.auth import create_session_token
    from app.services.proc import probe_media
    from app.main import app
    import httpx
    apply_saved_config()
    with SessionLocal() as db:
        user = next(u for u in db.query(User).filter_by(is_active=True).all() if u.role_slug == 'admin')
        voice = get_default_video_voice(db)
        post = next(p for p in db.query(RawPost).filter(RawPost.deleted_at.is_(None)).order_by(RawPost.id.desc()).all()
                    if len((p.resolved_text or '').strip()) >= 120)
        text = (post.resolved_text or '').strip()[:160]
        token = create_session_token(user.id, password_hash=user.password_hash)
        post_id = post.id

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                    cookies={'inew_session': token}, timeout=180) as client:
            started = time.perf_counter()
            responses = await asyncio.gather(*[
                client.post('/api/video-editor/voiceover', json={'voiceover_text': text, 'voice_key': voice, 'voice_speed': 1.0})
                for _ in range(2)
            ])
            records = []
            for response in responses:
                value = response.json()
                record = {'http': response.status_code}
                if response.status_code == 200:
                    path = Path(value['audio_path'])
                    info = probe_media(path)
                    record.update(path=str(path), bytes=path.stat().st_size,
                                  sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                  duration=float(info['format']['duration']),
                                  has_audio=any(stream.get('codec_type') == 'audio' for stream in info.get('streams', [])))
                else:
                    record['error'] = value.get('detail', 'request failed')
                records.append(record)
            passed = (all(r['http'] == 200 and r.get('has_audio') and r.get('duration', 0) > 0 for r in records)
                      and len({r.get('path') for r in records}) == 2)
            report = {'check': 'concurrent_editor_tts_unique_real_outputs', 'passed': passed,
                      'saved_voice': voice, 'real_post_id': post_id, 'text_chars': len(text),
                      'seconds': round(time.perf_counter() - started, 3), 'requests': records,
                      'isolated_data': str(data), 'publication_attempted': False}
            (output / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
            assert passed, 'Concurrent editor requests must retain two distinct valid audio outputs'
    asyncio.run(exercise())


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    main()
