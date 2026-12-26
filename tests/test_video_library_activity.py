"""Manual render claims use the real application routes and isolated SQLite."""
import asyncio
import json
import shutil
import threading
import unittest
from pathlib import Path
from uuid import uuid4

from sqlalchemy import event

from app.config import settings
from app.main import app
from app.models import AppSetting, GeneratedVideo, RawPost
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class ManualVideoActivityTests(unittest.TestCase):
    def setUp(self):
        self.original_root = settings.DATA_ROOT_PATH
        self.root = Path(__file__).resolve().parents[1] / '.tmp_test' / ('manual-video-activity-' + uuid4().hex)
        self.root.mkdir(parents=True)
        settings.DATA_ROOT_PATH = self.root
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)
        self.claim_inserts = []

        def record_claim(_conn, _cursor, statement, parameters, _context, _many):
            if statement.lstrip().upper().startswith('INSERT') and 'video_library_render_claim:' in str(parameters):
                self.claim_inserts.append(parameters)
        self.record_claim = record_claim
        event.listen(self.harness.engine, 'before_cursor_execute', record_claim)

    def tearDown(self):
        event.remove(self.harness.engine, 'before_cursor_execute', self.record_claim)
        self.client.close()
        app.dependency_overrides.clear()
        self.harness.teardown()
        settings.DATA_ROOT_PATH = self.original_root
        shutil.rmtree(self.root)

    def claims(self):
        with self.harness.session_scope() as db:
            return [(row.key, row.value) for row in db.query(AppSetting).filter(AppSetting.key.like('video_library_render_claim:%')).all()]

    def test_manual_remix_registers_and_releases_claim_on_real_missing_post_failure(self):
        response = self.client.post('/api/remix-video', json={'post_id': 987654321})
        self.assertEqual(response.status_code, 200, response.text[:300])
        self.assertFalse(response.json()['success'])
        self.assertEqual(len(self.claim_inserts), 1, 'Manual remix must reserve its post before starting work')
        self.assertEqual(self.claims(), [])

    def test_manual_studio_registers_and_releases_claim_on_real_validation_error(self):
        response = self.client.post('/api/video-editor/render', json={'post_id': 987654322})
        self.assertEqual(response.status_code, 400, response.text[:300])
        self.assertEqual(len(self.claim_inserts), 1, 'Studio render must reserve its post before starting work')
        self.assertEqual(self.claims(), [])

    def test_nested_manual_renders_keep_files_until_the_last_render_finishes(self):
        from app.services.video_library import delete_library_entries
        from app.services.video_library_activity import manual_video_activity

        media = settings.outputs_dir / 'manual-render-in-use.mp4'
        media.write_bytes(b'owned media protected during actual database deletion')
        with self.harness.session_scope() as db:
            db.add(RawPost(id=987650, original_text='Manual render activity protection'))
            db.flush()
            db.add(GeneratedVideo(id=987650, raw_post_id=987650, file_path=str(media), status='ready'))

        def delete():
            with self.harness.session_scope() as db:
                return delete_library_entries(db, tab='generated', ids=[987650], delete_all=False, actor_id=1)

        with manual_video_activity(987650):
            with manual_video_activity(987650):
                claims = self.claims()
                self.assertEqual(len(claims), 2)
                self.assertNotEqual(json.loads(claims[0][1])['token'], json.loads(claims[1][1])['token'])
                result = delete()
                self.assertEqual(result['deleted'], 0)
                self.assertEqual(result['skipped'], 1)
                self.assertTrue(media.exists())
            self.assertEqual(len(self.claims()), 1)
            self.assertEqual(delete()['skipped'], 1)
        self.assertEqual(self.claims(), [])
        self.assertEqual(delete()['deleted'], 1)
        self.assertFalse(media.exists())

    def test_async_cancellation_releases_only_its_manual_render_claim(self):
        from app.services.video_library_activity import guard_manual_video_render
        from app.web.routes.api_routes import VideoRequest

        async def exercise_cancellation():
            started = asyncio.Event()
            finish = asyncio.Event()

            @guard_manual_video_render
            async def blocked_render(req):
                started.set()
                await finish.wait()

            task = asyncio.create_task(blocked_render(VideoRequest(post_id=987651)))
            await started.wait()
            self.assertEqual(len(self.claims()), 1)
            task.cancel()
            try:
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertEqual(len(self.claims()), 1)
            finally:
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
            self.assertEqual(self.claims(), [])

        asyncio.run(exercise_cancellation())

    def test_cancelled_threaded_render_keeps_inputs_reserved_until_worker_returns(self):
        from app.services.video_library_activity import guard_manual_video_render
        from app.web.routes.api_routes import CustomVideoRenderRequest

        started = threading.Event()
        finish = threading.Event()
        worker_returned = threading.Event()
        media = settings.raw_media_dir / 'cancelled-thread-input.png'
        media.write_bytes(b'input protected while a real worker thread is running')

        def render_worker():
            started.set()
            try:
                if not finish.wait(timeout=5):
                    raise TimeoutError('The test must release its actual render worker')
                return media.read_bytes()
            finally:
                worker_returned.set()

        async def exercise_thread():
            @guard_manual_video_render
            async def threaded_render(req):
                return await asyncio.to_thread(render_worker)

            task = asyncio.create_task(threaded_render(CustomVideoRenderRequest(image_paths=[str(media)])))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(worker_returned.is_set())
                claims = self.claims()
                self.assertEqual(len(claims), 1)
                self.assertEqual(json.loads(claims[0][1])['paths'], [str(media.resolve())])
            finally:
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
            self.assertTrue(worker_returned.is_set())
            self.assertEqual(self.claims(), [])

        asyncio.run(exercise_thread())

    def test_real_studio_ffmpeg_render_saves_video_and_releases_activity(self):
        from PIL import Image
        from app.services.video_remixer import get_media_duration_seconds

        image = settings.raw_media_dir / 'manual-activity-input.png'
        Image.new('RGB', (160, 90), (28, 75, 125)).save(image)
        with self.harness.session_scope() as db:
            db.add(RawPost(id=987652, original_text='Actual Studio render with activity reservation'))
        response = self.client.post('/api/video-editor/render', json={
            'post_id': 987652,
            'image_paths': [str(image)],
            'aspect_ratio': '1:1',
            'end_time': 0.5,
            'require_library_save': True,
        })
        self.assertEqual(response.status_code, 200, response.text[:600])
        result = response.json()
        self.assertTrue(result['success'], response.text[:600])
        self.assertTrue(Path(result['file_path']).is_file())
        self.assertGreater(get_media_duration_seconds(result['file_path']), 0)
        with self.harness.session_scope() as db:
            row = db.get(GeneratedVideo, result['video_id'])
            self.assertIsNotNone(row)
            self.assertEqual(row.status, 'ready')
        self.assertEqual(len(self.claim_inserts), 1)
        self.assertEqual(self.claims(), [])

    def test_standalone_render_claim_records_borrowed_input_paths_without_a_post(self):
        from app.services.video_library_activity import guard_manual_video_render
        from app.web.routes.api_routes import CustomVideoRenderRequest

        first = settings.raw_media_dir / 'borrowed-image.png'
        second = settings.outputs_dir / 'borrowed-audio.mp3'
        first.write_bytes(b'input path fixture, not a rendered output')
        second.write_bytes(b'input path fixture, not synthesized audio')
        with self.harness.session_scope() as db:
            from app.models import MediaItem
            db.add(RawPost(id=987653, original_text='Another post owns these inputs'))
            db.flush()
            db.add(MediaItem(raw_post_id=987653, media_type='photo', file_path=str(first)))

        async def inspect_reserved_inputs():
            @guard_manual_video_render
            async def inspect_activity(req):
                claims = self.claims()
                self.assertEqual(len(claims), 1, 'Standalone Studio must also reserve its input files')
                key, value = claims[0]
                self.assertTrue(key.startswith('video_library_render_claim:0:'))
                body = json.loads(value)
                self.assertEqual(body['paths'], sorted([str(first.resolve()), str(second.resolve())]))
                return 'reserved'

            result = await inspect_activity(CustomVideoRenderRequest(
                image_paths=[str(first), 'raw_media/borrowed-image.png'],
                voiceover_audio=str(second),
                timeline_images=[{'path': str(first), 'start': 0, 'end': 1}],
                headline_text=str(self.root / 'do-not-scan-headline.mp4'),
            ))
            self.assertEqual(result, 'reserved')
            self.assertEqual(self.claims(), [])

        asyncio.run(inspect_reserved_inputs())

