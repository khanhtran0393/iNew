import shutil
import unittest
import uuid
from pathlib import Path

from app.config import settings
from app.main import app
from app.models import GeneratedVideo, RawPost, User
from bs4 import BeautifulSoup
from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class VideoLibraryViewTests(unittest.TestCase):
    def setUp(self):
        self.old_root = settings.DATA_ROOT_PATH
        self.root = Path(__file__).resolve().parent.parent / '.tmp_test' / ('library_view_' + uuid.uuid4().hex)
        settings.DATA_ROOT_PATH = self.root
        self.root.mkdir(parents=True)
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)
        with self.harness.session_scope() as db:
            post = RawPost(id=6051, source_channel_id=1, original_text='Library pagination regression')
            db.add(post)
            db.add_all([GeneratedVideo(raw_post_id=post.id, title=f'Library item {i}', status='failed', error_message='Original synthesis failure') for i in range(61)])

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.harness.teardown()
        settings.DATA_ROOT_PATH = self.old_root
        shutil.rmtree(self.root)

    def test_page_after_last_is_clamped_to_existing_results(self):
        response = self.client.get('/videos?tab=generated&page=99')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Library item 0', response.text)
        self.assertEqual(response.context['page'], 2)

    def test_generated_failed_filter_only_contains_failed_items(self):
        with self.harness.session_scope() as db:
            db.add(GeneratedVideo(raw_post_id=6051, title='Processing unique item', status='processing'))
        response = self.client.get('/videos?tab=generated&state=failed')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total'], 61)
        self.assertNotIn('Processing unique item', response.text)

    def test_invalid_tab_uses_generated_tab_consistently(self):
        response = self.client.get('/videos?tab=invalid')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['tab'], 'generated')
        self.assertIn('Library item 60', response.text)

    def test_editor_has_selection_and_explicit_whole_library_delete(self):
        response = self.client.get('/videos?tab=generated')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Xóa toàn bộ video đã tạo', response.text)
        self.assertIn('Xóa mục đã chọn', response.text)
        self.assertIn('data-library-item', response.text)

    def test_processing_video_cannot_be_selected_or_deleted(self):
        with self.harness.session_scope() as db:
            video = GeneratedVideo(raw_post_id=6051, title='Active render', status='rendering')
            db.add(video)
            db.flush()
            video_id = video.id
        response = self.client.get('/videos?state=processing')
        self.assertEqual(response.status_code, 200)
        markup = BeautifulSoup(response.text, 'html.parser')
        self.assertTrue(markup.select_one(f'[data-library-item][value="{video_id}"]').has_attr('disabled'))
        self.assertTrue(markup.select_one(f'[data-delete-item="{video_id}"]').has_attr('disabled'))
        self.assertIn('Đang dựng...', response.text)

    def test_viewer_has_no_deletion_controls(self):
        with self.harness.session_scope() as db:
            viewer = User(username='library-viewer', full_name='Library viewer', password_hash='unused', role_id=5, is_active=True)
            db.add(viewer)
            db.flush()
            viewer_id = viewer.id
        client = create_test_client(self.harness, as_user_id=viewer_id)
        try:
            response = client.get('/videos')
        finally:
            client.close()
        self.assertEqual(response.status_code, 200)
        markup = BeautifulSoup(response.text, 'html.parser')
        self.assertFalse(markup.select('[data-delete-item], [data-library-item], #library-delete-all'))

