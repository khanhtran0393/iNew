import unittest

from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class TestNewsWorkflowAndPaginationFixes(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.db = self.harness.get_session()
        self.client = create_test_client(self.harness, as_user_id=1)

    def tearDown(self):
        self.db.close()
        from app.main import app
        app.dependency_overrides.clear()
        self.harness.teardown()

    def _post(self, title, workflow_status, assigned_to=None, status="new"):
        from app.models import RawPost
        post = RawPost(
            title=title,
            original_text=title,
            status=status,
            workflow_status=workflow_status,
            assigned_to=assigned_to,
        )
        self.db.add(post)
        self.db.commit()
        return post

    def test_new_dashboard_and_feed_filter_use_workflow_and_keep_legacy_unassigned_items_claimable(self):
        legacy_new = self._post("Legacy unassigned incoming story", "claimed")
        workflow_new = self._post("Workflow new incoming story", "new")
        assigned_claimed = self._post("Assigned claimed story", "claimed", assigned_to=2)
        reviewing = self._post("Reviewing story", "reviewing")

        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200, dashboard.text[:500])
        new_card = dashboard.text.index("1. Mới Nhận")
        new_count_markup = dashboard.text[new_card:dashboard.text.index("</a>", new_card)]
        self.assertRegex(new_count_markup, r">2</div>")

        feed = self.client.get("/feed?status=new")
        self.assertEqual(feed.status_code, 200, feed.text[:500])
        self.assertIn("Legacy unassigned incoming story", feed.text)
        self.assertIn("Workflow new incoming story", feed.text)
        self.assertNotIn("Assigned claimed story", feed.text)
        self.assertNotIn("Reviewing story", feed.text)
        self.assertEqual(feed.text.count("Tin Mới"), 3)  # Status filter option plus two post badges.
        self.assertIn(f'/posts/{legacy_new.id}/claim', feed.text)
        self.assertIn(f'/posts/{workflow_new.id}/claim', feed.text)

    def test_claimed_feed_excludes_legacy_unassigned_posts_displayed_as_new(self):
        legacy_new = self._post("Legacy unassigned claimed-status story", "claimed")
        assigned_claimed = self._post("Actually assigned claimed story", "claimed", assigned_to=2)
        claimed_non_new = self._post("Unassigned non-new claimed story", "claimed", status="processed")

        response = self.client.get("/feed?status=claimed")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertNotIn("Legacy unassigned claimed-status story", response.text)
        self.assertIn("Actually assigned claimed story", response.text)
        self.assertIn("Unassigned non-new claimed story", response.text)

    def test_feed_pagination_has_next_and_previous_link_has_one_query_separator(self):
        for i in range(27):
            self._post(f"Pagination fixture story {i:02d}", "new")

        first_page = self.client.get("/feed")
        self.assertEqual(first_page.status_code, 200, first_page.text[:500])
        self.assertRegex(first_page.text, r'href="/feed\?page=2"[\s\S]*?>Trang sau')

        second_page = self.client.get("/feed?page=2")
        self.assertEqual(second_page.status_code, 200, second_page.text[:500])
        self.assertRegex(second_page.text, r'href="/feed\?page=1"[\s\S]*?>‹ Trang trước')
        self.assertNotRegex(second_page.text, r'href="/feed\?\?')

    def test_new_raw_post_defaults_to_new_workflow_status(self):
        from app.models import RawPost
        post = RawPost(title="Default workflow status incoming story", original_text="text")
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        self.assertEqual(post.workflow_status, "new")

    def test_duplicate_ingestion_status_is_not_mislabeled_as_new_workflow(self):
        from app.models import RawPost, RawPostStatus
        post = RawPost(
            title="Duplicate ingestion story",
            original_text="Duplicate content",
            status=RawPostStatus.DUPLICATE.value,
            workflow_status="new",
        )

        self.assertEqual(post.workflow_display_status, "duplicate")

    def test_feed_search_includes_translation_and_source_link(self):
        from app.models import RawPost
        self._post("Edited content search fixture", "new")
        edited_post = self.db.query(RawPost).filter_by(title="Edited content search fixture").one()
        edited_post.edited_text = "TRANSLATION_SEARCH_SENTINEL"
        edited_post.ai_translation = "AI_TRANSLATION_SEARCH_SENTINEL"
        edited_post.source_url = "https://example.test/articles/LINK_SEARCH_SENTINEL"
        self.db.commit()

        for term in ("TRANSLATION_SEARCH_SENTINEL", "AI_TRANSLATION_SEARCH_SENTINEL", "LINK_SEARCH_SENTINEL"):
            with self.subTest(term=term):
                response = self.client.get("/feed", params={"status": "all", "q": term})
                self.assertEqual(response.status_code, 200, response.text[:500])
                self.assertIn("Edited content search fixture", response.text)

    def test_active_filter_excludes_duplicate_ingestion_records(self):
        from app.models import RawPost, RawPostStatus
        duplicate = RawPost(
            title="Duplicate should be kept out of active",
            original_text="Duplicate story body",
            status=RawPostStatus.DUPLICATE.value,
            workflow_status="new",
        )
        active = RawPost(
            title="Regular new story remains active",
            original_text="Regular story body",
            status="new",
            workflow_status="new",
        )
        self.db.add_all([duplicate, active])
        self.db.commit()

        active_feed = self.client.get("/feed?status=active")
        self.assertEqual(active_feed.status_code, 200, active_feed.text[:500])
        self.assertIn("Regular story body", active_feed.text)
        self.assertNotIn("Duplicate story body", active_feed.text)

        duplicate_feed = self.client.get("/feed?status=duplicate")
        self.assertEqual(duplicate_feed.status_code, 200, duplicate_feed.text[:500])
        self.assertIn("Duplicate story body", duplicate_feed.text)

    def test_viewer_cannot_claim_a_post_even_with_a_direct_request(self):
        from app.models import RawPost, Role, User

        viewer_role = self.db.query(Role).filter_by(slug="viewer").one()
        viewer = User(
            id=4,
            username="viewer-test",
            password_hash="unused-in-test",
            full_name="Test Viewer",
            role_id=viewer_role.id,
            is_active=True,
        )
        post = RawPost(
            title="Viewer must not claim this post",
            original_text="Incoming story",
            status="new",
            workflow_status="new",
        )
        self.db.add_all([viewer, post])
        self.db.commit()

        viewer_client = create_test_client(self.harness, as_user_id=viewer.id)
        response = viewer_client.post(f"/posts/{post.id}/claim", follow_redirects=False)

        self.assertEqual(response.status_code, 303, response.text[:500])
        location = response.headers.get("location", "")
        self.assertTrue(location.startswith("/feed?err="), location)
        denied_page = viewer_client.get(location)
        self.assertIn("không có quyền nhận xử lý", denied_page.text.lower())
        self.db.expire_all()
        stored_post = self.db.query(RawPost).filter_by(id=post.id).one()
        self.assertIsNone(stored_post.assigned_to)
        self.assertEqual(stored_post.workflow_status, "new")

    def test_viewer_cannot_assign_or_edit_a_post_with_direct_requests(self):
        from app.models import RawPost, Role, User

        viewer_role = self.db.query(Role).filter_by(slug="viewer").one()
        viewer = User(
            id=4,
            username="viewer-edit-test",
            password_hash="unused-in-test",
            full_name="Test Viewer",
            role_id=viewer_role.id,
            is_active=True,
        )
        post = self._post("Protected editorial story", "new")
        self.db.add(viewer)
        self.db.commit()
        viewer_client = create_test_client(self.harness, as_user_id=viewer.id)
        json_headers = {"accept": "application/json"}

        assign = viewer_client.post(
            f"/posts/{post.id}/assign",
            data={"assignee_id": viewer.id, "notes": "unauthorized"},
            headers=json_headers,
            follow_redirects=False,
        )
        edit = viewer_client.post(
            f"/posts/{post.id}/edit",
            data={"edited_text": "UNAUTHORIZED_EDIT_SENTINEL"},
            headers=json_headers,
            follow_redirects=False,
        )

        self.assertEqual(assign.status_code, 403, assign.text[:500])
        self.assertEqual(edit.status_code, 403, edit.text[:500])
        self.db.expire_all()
        stored_post = self.db.query(RawPost).filter_by(id=post.id).one()
        self.assertIsNone(stored_post.assigned_to)
        self.assertIsNone(stored_post.edited_text)
        self.assertEqual(stored_post.workflow_status, "new")

    def test_soft_deleted_posts_are_hidden_from_feed_and_dashboard(self):
        from datetime import datetime, timezone
        from app.models import RawPost

        visible = self._post("Visible live story", "new")
        deleted = self._post("Soft-deleted story sentinel", "new")
        deleted.deleted_at = datetime.now(timezone.utc)
        self.db.commit()

        feed = self.client.get("/feed?status=all")
        dashboard = self.client.get("/dashboard")

        self.assertEqual(feed.status_code, 200, feed.text[:500])
        self.assertEqual(dashboard.status_code, 200, dashboard.text[:500])
        self.assertIn("Visible live story", feed.text)
        self.assertNotIn("Soft-deleted story sentinel", feed.text)
        self.assertIn("Visible live story", dashboard.text)
        self.assertNotIn("Soft-deleted story sentinel", dashboard.text)
        self.assertEqual(self.db.query(RawPost).filter_by(id=deleted.id).count(), 1)

    def test_post_detail_does_not_render_broken_media_links_for_missing_source_files(self):
        from pathlib import Path
        from urllib.parse import quote_plus
        from app.models import MediaItem

        post = self._post("Post with missing source media", "new")
        missing_path = Path(".tmp_test") / "missing-source-detail.jpg"
        self.db.add(MediaItem(
            raw_post_id=post.id,
            media_type="photo",
            file_path=str(missing_path),
            remote_url=None,
        ))
        self.db.commit()

        response = self.client.get(f"/posts/{post.id}")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertNotIn(f"/media/download?path={quote_plus(str(missing_path))}", response.text)
        self.assertIn("Tệp chưa có trên server", response.text)

    def test_post_detail_hides_download_for_ready_video_without_a_local_file(self):
        from app.models import GeneratedVideo

        post = self._post("Post with missing generated video", "approved")
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Missing generated detail video",
            output_path="outputs/missing-post-detail.mp4",
            status="ready",
        )
        self.db.add(video)
        self.db.commit()

        response = self.client.get(f"/posts/{post.id}")

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertNotIn("/media/download?path=outputs%2Fmissing-post-detail.mp4&amp;download=1", response.text)
        self.assertIn("Tệp video đầu ra không còn tồn tại trên máy chủ", response.text)


if __name__ == "__main__":
    unittest.main()
