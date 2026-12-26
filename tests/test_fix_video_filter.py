import asyncio
import unittest
from pathlib import Path

from tests.test_harness import IsolatedDatabaseHarness, create_test_client
from app.main import app as fastapi_app
from app.models import GeneratedVideo, MediaItem, RawPost


class TestSourceVideoStateFilter(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.data_root = Path(self.harness.data_root)
        self.client = create_test_client(self.harness, as_user_id=1)

        downloaded_file = self.data_root / "raw_media" / "5101" / "downloaded.jpg"
        downloaded_file.parent.mkdir(parents=True, exist_ok=True)
        downloaded_file.write_bytes(b"actual local media file")

        with self.harness.session_scope() as db:
            rows = [
                (5101, "DownloadedByStateRegression", str(downloaded_file)),
                (5102, "MissingLocalFileRegression", str(self.data_root / "raw_media" / "5102" / "missing.jpg")),
                (5103, "PendingSentinelRegression", "pending"),
                (5104, "RemoteUrlRegression", "https://example.invalid/photo.jpg"),
            ]
            for post_id, title, path in rows:
                post = RawPost(
                    id=post_id,
                    source_channel_id=1,
                    title=title,
                    original_text=title,
                    status="ready",
                    workflow_status="claimed",
                )
                db.add(post)
                db.add(MediaItem(raw_post_id=post_id, media_type="photo", file_path=path))

    def tearDown(self):
        fastapi_app.dependency_overrides.clear()
        self.harness.teardown()

    def test_downloaded_state_only_shows_existing_local_media(self):
        response = self.client.get("/videos?tab=source&state=downloaded")

        self.assertEqual(response.status_code, 200)
        self.assertIn("DownloadedByStateRegression", response.text)
        self.assertNotIn("MissingLocalFileRegression", response.text)
        self.assertNotIn("PendingSentinelRegression", response.text)
        self.assertNotIn("RemoteUrlRegression", response.text)
        self.assertIn("1 mục", response.text)

    def test_pending_state_shows_missing_sentinel_and_remote_media(self):
        response = self.client.get("/videos?tab=source&state=pending")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("DownloadedByStateRegression", response.text)
        self.assertIn("MissingLocalFileRegression", response.text)
        self.assertIn("PendingSentinelRegression", response.text)
        self.assertIn("RemoteUrlRegression", response.text)
        self.assertIn("3 mục", response.text)

    def test_all_state_keeps_downloaded_and_pending_media(self):
        response = self.client.get("/videos?tab=source&state=all")

        self.assertEqual(response.status_code, 200)
        for title in (
            "DownloadedByStateRegression",
            "MissingLocalFileRegression",
            "PendingSentinelRegression",
            "RemoteUrlRegression",
        ):
            self.assertIn(title, response.text)
        self.assertIn("4 mục", response.text)

    def test_all_state_does_not_offer_download_for_missing_local_file(self):
        response = self.client.get("/videos?tab=source&state=all")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertNotIn("missing.jpg", response.text)
        self.assertIn("Tải từ nguồn về server", response.text)

    def test_missing_generated_video_file_is_not_shown_as_ready_or_downloadable(self):
        with self.harness.session_scope() as db:
            post = RawPost(
                id=5105,
                source_channel_id=1,
                title="MissingGeneratedVideoParent",
                original_text="MissingGeneratedVideoParent",
            )
            db.add(post)
            db.add(GeneratedVideo(
                raw_post_id=post.id,
                title="MissingGeneratedVideoProbe",
                output_path="outputs/not_present_probe.mp4",
                status="ready",
            ))

        response = self.client.get("/videos?tab=generated")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("MissingGeneratedVideoProbe", response.text)
        self.assertIn("Tệp video đầu ra không còn tồn tại trên máy chủ", response.text)
        self.assertNotIn("/media/download?path=outputs%2Fnot_present_probe.mp4&amp;download=1", response.text)

    def test_generated_tab_ignores_source_media_state_filter(self):
        with self.harness.session_scope() as db:
            post = RawPost(
                id=5108,
                source_channel_id=1,
                title="GeneratedTabFilterParent",
                original_text="GeneratedTabFilterParent",
            )
            db.add(post)
            db.add(GeneratedVideo(
                raw_post_id=post.id,
                title="GeneratedTabFilterRegression",
                output_path="outputs/generated-filter-probe.mp4",
                status="ready",
            ))

        response = self.client.get("/videos?tab=generated&media=video&state=downloaded")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("GeneratedTabFilterRegression", response.text)
        self.assertIn("1 mục", response.text)

    def test_viewer_cannot_open_video_editor_or_see_edit_link(self):
        from app.models import Role, User

        with self.harness.session_scope() as db:
            post = RawPost(
                id=5109,
                source_channel_id=1,
                title="ViewerMustNotEditVideoRegression",
                original_text="ViewerMustNotEditVideoRegression",
            )
            db.add(post)
            db.add(GeneratedVideo(
                raw_post_id=post.id,
                title="Viewer edit permission probe",
                output_path="outputs/viewer-edit-probe.mp4",
                status="ready",
            ))
            role = db.query(Role).filter_by(slug="viewer").one()
            viewer = User(
                username="video-viewer-regression",
                password_hash="unused-in-test",
                full_name="Video Viewer Regression",
                role_id=role.id,
                is_active=True,
            )
            db.add(viewer)
            db.flush()
            viewer_id = viewer.id

        editor_page = create_test_client(self.harness, as_user_id=viewer_id).get("/editor/video", follow_redirects=False)
        self.assertEqual(editor_page.status_code, 303, editor_page.text[:500])

        video_list = create_test_client(self.harness, as_user_id=viewer_id).get("/videos?tab=generated")
        self.assertEqual(video_list.status_code, 200, video_list.text[:500])
        self.assertNotIn("/editor/video?post_id=5109", video_list.text)

    def test_failed_original_media_download_returns_failure(self):
        from unittest.mock import AsyncMock, patch

        response = None
        with patch("app.services.media_fetcher.download_media_for_post", new_callable=AsyncMock, return_value=False):
            response = self.client.post("/api/fetch-original-media", json={"post_id": 5101})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["ok"])
        self.assertFalse(response.json()["success"])

    def test_download_service_returns_false_when_every_remote_item_fails(self):
        from unittest.mock import AsyncMock, patch

        target = self.data_root / "raw_media" / "5106" / "failed.jpg"
        with self.harness.session_scope() as db:
            post = RawPost(
                id=5106,
                source_channel_id=1,
                title="FailedRemoteDownloadRegression",
                original_text="FailedRemoteDownloadRegression",
            )
            db.add(post)
            db.add(MediaItem(
                raw_post_id=post.id,
                media_type="photo",
                file_path="https://example.invalid/photo.jpg",
            ))

        async def fail_download(*_args, **_kwargs):
            return False

        from app.services.media_fetcher import download_media_for_post
        with patch("app.services.media_storage.prepare_media_target_path", return_value=target), \
                patch("app.services.media_fetcher.download_media_file", new_callable=AsyncMock, side_effect=fail_download):
            result = asyncio.run(download_media_for_post(5106))

        self.assertFalse(result)

    def test_download_service_restores_missing_local_media_from_retained_source_url(self):
        from unittest.mock import AsyncMock, patch

        missing_path = self.data_root / "raw_media" / "5107" / "missing-source.jpg"
        target = self.data_root / "raw_media" / "5107" / "restored.jpg"
        source_url = "https://example.invalid/retained-source.jpg"
        with self.harness.session_scope() as db:
            post = RawPost(
                id=5107,
                source_channel_id=1,
                title="RestoreMissingLocalMediaRegression",
                original_text="RestoreMissingLocalMediaRegression",
            )
            db.add(post)
            db.add(MediaItem(
                raw_post_id=post.id,
                media_type="photo",
                file_path=str(missing_path),
                remote_url=source_url,
            ))

        async def download_source(_url, target_path, media_type=None):
            target_path = Path(target_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(b"restored media payload")
            return True

        from app.services.media_fetcher import download_media_for_post
        with patch("app.services.media_storage.prepare_media_target_path", return_value=target), \
                patch("app.services.media_fetcher.download_media_file", new_callable=AsyncMock, side_effect=download_source) as download:
            result = asyncio.run(download_media_for_post(5107))

        self.assertTrue(result)
        download.assert_awaited_once_with(source_url, str(target), media_type="photo")
        self.assertTrue(target.is_file())
        with self.harness.session_scope() as db:
            item = db.query(MediaItem).filter_by(raw_post_id=5107).one()
            self.assertEqual(item.file_path, str(target))
            self.assertEqual(item.remote_url, source_url)
            self.assertEqual(item.file_size_bytes, len(b"restored media payload"))
            self.assertIsNotNone(item.file_sha256)


if __name__ == "__main__":
    unittest.main()
