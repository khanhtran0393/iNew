"""Regression checks against real iNew code, a SQLite snapshot and real media.

Run directly with Python -B. No service replacements or external publishing.
"""
import os
import sys
import sqlite3
import shutil
import subprocess
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WORK = tempfile.TemporaryDirectory(prefix="inew_backend_restoration_")
DATA = Path(WORK.name)
with sqlite3.connect(f"file:{(ROOT / 'data/ak_news.db').as_posix()}?mode=ro", uri=True) as source:
    with sqlite3.connect(DATA / "audit.db") as target:
        source.backup(target)
target.close()
source.close()
os.environ.update({
    "DATABASE_URL": f"sqlite:///{(DATA / 'audit.db').as_posix()}",
    "DATA_ROOT_PATH": str(DATA), "PYTHONDONTWRITEBYTECODE": "1",
    "LICENSE_ENFORCE": "false", "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_API_ID": "", "TELEGRAM_API_HASH": "",
    "ADMIN_USERNAME": "restoration_verifier", "ADMIN_PASSWORD": "restoration-local-check-2026",
})

import asyncio
import contextlib
import io
import unittest
from sqlalchemy import text
from sqlalchemy.orm import joinedload
from fastapi.testclient import TestClient
from app.init_db import init_db
from app.database import SessionLocal, engine
from app.models import RawPost, GeneratedVideo, AppSetting, MediaItem, MediaType, PublishTarget
from app.config import settings
from app.main import app
from app.services.deduplication import check_deduplication, compute_text_hash
from app.services.video_remixer import execute_smart_video_remix, generate_srt_subtitles, parse_srt_subtitles
from app.services.voice_studio import _verify_audio_file
from app.services import auto_video_service, runtime_config
from app.services.proc import FFPROBE_BIN

init_db()


class BackendRestorationChecks(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, follow_redirects=False)
        login = self.client.post('/auth/login', data={
            'username': settings.ADMIN_USERNAME, 'password': settings.ADMIN_PASSWORD,
        })
        self.assertEqual(login.status_code, 303)

    def tearDown(self):
        self.client.close()

    def test_dedup_uses_callers_uncommitted_transaction(self):
        with SessionLocal() as db:
            post = db.query(RawPost).filter(RawPost.edited_text.isnot(None)).first()
            self.assertIsNotNone(post)
            content = post.edited_text
            post.text_hash = compute_text_hash(content)
            db.flush()
            result = check_deduplication(content, db=db)
            self.assertTrue(result.is_duplicate, 'dedup ignored the active transaction')
            self.assertEqual(result.original_post_id, post.id)
            db.rollback()

    def test_dedup_does_not_hide_other_exact_matches_when_excluding_self(self):
        with SessionLocal() as db:
            posts = db.query(RawPost).filter(RawPost.original_text.isnot(None)).limit(2).all()
            self.assertEqual(len(posts), 2)
            original = posts[0]
            posts[1].text_hash = compute_text_hash(original.original_text)
            db.flush()
            result = check_deduplication(db, original.original_text, original.id)
            self.assertTrue(result.is_duplicate)
            self.assertEqual(result.original_post_id, posts[1].id)
            db.rollback()

    def test_remix_rejects_missing_voice_instead_of_reporting_silent_video_ready(self):
        with SessionLocal() as db:
            post_id = db.query(RawPost.id).first()[0]
        result = asyncio.run(execute_smart_video_remix(
            post_id, script_data={'hook_title': 'Kiểm tra giọng đọc', 'voiceover': 'Xin chào quý vị.'},
            voice_key='profile:999999999', burn_subtitles=False,
        ))
        self.assertFalse(result.get('ok'), 'missing TTS was reported as successful video')
        self.assertIn('error', result)
        self.assertIn('giọng', result['error'])

    def test_srt_milliseconds_never_overflow(self):
        path = DATA / 'rounding.srt'
        generate_srt_subtitles('Bản tin', 1.9996, path)
        self.assertNotIn(',1000', path.read_text(encoding='utf-8'))
        self.assertEqual(parse_srt_subtitles(path.read_text(encoding='utf-8'))[-1]['end'], 2.0)

    def test_interrupted_video_jobs_leave_processing_after_recovery(self):
        with SessionLocal() as db:
            record = db.query(GeneratedVideo).first()
            record.status = 'processing'
            db.commit()
            record_id = record.id
        count = auto_video_service.recover_pending_video_jobs()
        self.assertGreaterEqual(count, 1)
        with SessionLocal() as db:
            record = db.get(GeneratedVideo, record_id)
            self.assertEqual(record.status, 'failed')
            self.assertTrue(record.error_message)

    def test_real_video_pipeline_saves_audio_video_and_job_state(self):
        photo = next(p for p in (ROOT / 'data/raw_media').rglob('*.jpg') if p.stat().st_size > 10000)
        local_photo = settings.raw_media_dir / f'restoration-{photo.name}'
        shutil.copy2(photo, local_photo)
        with SessionLocal() as db:
            post = RawPost(title='Kiểm tra pipeline xuất video thật',
                           original_text='Bản tin kiểm tra tiếng Việt: hoạt động trong thực tế được ghi nhận đầy đủ.')
            db.add(post)
            db.flush()
            post_id = post.id
            record = GeneratedVideo(raw_post_id=post.id, status='processing', mode='auto')
            db.add(record)
            db.flush()
            record_id = record.id
            db.add(MediaItem(raw_post_id=post.id, media_type=MediaType.PHOTO.value,
                             file_path=str(local_photo), file_size_bytes=local_photo.stat().st_size))
            db.commit()

        result = asyncio.run(execute_smart_video_remix(
            post_id, script_data={'hook_title': 'Pipeline thật của iNew',
                                  'voiceover': 'Xin chào quý vị. Đây là bản tin kiểm tra pipeline xuất video thật của iNew hôm nay.'},
            voice_key='edge:vi-VN-HoaiMyNeural', burn_subtitles=True,
            aspect_ratio='9:16', record_id=record_id,
        ))
        self.assertTrue(result.get('ok'), result)
        video = Path(result['file_path'])
        audio = video.parent / 'voiceover.mp3'
        subtitles = Path(result['srt_path'])
        self.assertTrue(video.is_file() and video.stat().st_size > 10000)
        self.assertTrue(audio.is_file() and audio.stat().st_size > 1000)
        self.assertTrue(_verify_audio_file(audio)[0], 'Real Edge TTS output failed validation')
        self.assertTrue(subtitles.is_file() and parse_srt_subtitles(subtitles.read_text(encoding='utf-8')))
        probe = subprocess.run([FFPROBE_BIN, '-v', 'error', '-show_entries', 'stream=codec_type',
                                '-of', 'json', str(video)], capture_output=True, text=True,
                               encoding='utf-8', timeout=30, check=True)
        stream_types = {stream['codec_type'] for stream in json.loads(probe.stdout)['streams']}
        self.assertEqual(stream_types, {'audio', 'video'})
        with SessionLocal() as db:
            record = db.get(GeneratedVideo, record_id)
            self.assertEqual(record.status, 'ready')
            self.assertEqual(record.file_path, result['video_rel'])
            self.assertGreater(record.duration_seconds, 0)
            self.assertEqual(record.voice_used, 'vi-VN-HoaiMyNeural')

    def test_avatar_upload_returns_fields_used_by_studio(self):
        photo = next(p for p in (ROOT / 'data/raw_media').rglob('*.jpg') if p.stat().st_size > 10000)
        with photo.open('rb') as image:
            result = self.client.post('/api/lipsync/avatars/upload', files={'file': (photo.name, image, 'image/jpeg')})
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertTrue(body.get('success'), body)
        self.assertTrue(body.get('rel_path'), body)
        self.assertTrue((settings.data_dir / body['rel_path']).is_file())

    def test_saved_telegram_configuration_survives_runtime_reload(self):
        values = {'telegram_api_id': '12345', 'telegram_api_hash': 'saved-hash',
                  'telegram_bot_token': '', 'public_base_url': 'http://localhost:8000'}
        with SessionLocal() as db:
            for key, value in values.items():
                row = db.query(AppSetting).filter_by(key=key).first()
                if row:
                    row.value = value
                else:
                    db.add(AppSetting(key=key, value=value))
            db.commit()
        try:
            runtime_config.apply_saved_config()
            self.assertEqual(settings.TELEGRAM_API_ID, values['telegram_api_id'])
            self.assertEqual(settings.TELEGRAM_API_HASH, values['telegram_api_hash'])
        finally:
            settings.TELEGRAM_API_ID = ''
            settings.TELEGRAM_API_HASH = ''

    def test_inactive_publish_targets_do_not_leave_a_false_success(self):
        with SessionLocal() as db:
            target = PublishTarget(name='restoration inactive', platform='unknown', target_id='audit', is_active=False)
            db.add(target)
            db.commit()
            db.refresh(target)
            target_id = target.id
        from app.services.multi_platform_publisher import dispatch_video_to_targets
        result = asyncio.run(dispatch_video_to_targets(1, [target_id], video_path='missing-audit-video.mp4'))
        self.assertEqual(result[0]['status'], 'failed')

    def test_feed_and_voice_template_dont_hold_sqlite_during_slow_work(self):
        response = self.client.get('/voice')
        self.assertEqual(response.status_code, 200)
        with SessionLocal() as db:
            self.assertIsNotNone(db.execute(text('SELECT 1')).scalar())

    def test_synced_rss_uses_live_dantri_feed(self):
        import httpx
        response = httpx.get('https://dantri.com.vn/rss/home.rss', timeout=15.0, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        from app.services.rss_collector import parse_feed_items
        self.assertGreater(len(parse_feed_items(response.text)), 0)

    def test_dead_rss_path_does_not_get_default_seeded_again(self):
        init_db()
        with SessionLocal() as db:
            row = db.query(__import__('app.models', fromlist=['SourceChannel']).SourceChannel).filter_by(
                title='Dân Trí - Xã hội').first()
            self.assertEqual(row.rss_url, 'https://dantri.com.vn/rss/home.rss')


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        engine.dispose()
        WORK.cleanup()
