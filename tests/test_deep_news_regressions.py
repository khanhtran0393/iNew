import unittest

from tests.test_harness import IsolatedDatabaseHarness, create_test_client


class TestDeepNewsRegressions(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.db = self.harness.get_session()

    def tearDown(self):
        self.db.close()
        from app.main import app

        app.dependency_overrides.clear()
        self.harness.teardown()

    def _post(self, title, workflow_status, assigned_to=None):
        from app.models import RawPost

        post = RawPost(
            title=title,
            original_text=title,
            status="new",
            workflow_status=workflow_status,
            assigned_to=assigned_to,
        )
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        return post

    def test_assigned_editor_cannot_approve_without_lead_permission(self):
        from app.models import RawPost

        post = self._post("Editor approval must be protected", "editing", assigned_to=2)
        editor = create_test_client(self.harness, as_user_id=2)

        response = editor.post(
            f"/posts/{post.id}/status",
            data={"status": "approved"},
            headers={"accept": "application/json"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 403, f"editor received {response.status_code}")
        self.db.expire_all()
        stored = self.db.query(RawPost).filter_by(id=post.id).one()
        self.assertEqual(stored.workflow_status, "editing")

    def test_post_detail_shows_claim_and_skip_only_to_roles_allowed_to_use_them(self):
        from app.models import Role, User

        post = self._post("Workflow controls role probe", "new")
        viewer_role = self.db.query(Role).filter_by(slug="viewer").one()
        viewer = User(
            username="deep-news-viewer",
            password_hash="unused-in-test",
            full_name="Read Only Viewer",
            role_id=viewer_role.id,
            is_active=True,
        )
        self.db.add(viewer)
        monitor_role = self.db.query(Role).filter_by(slug="monitor").one()
        monitor = User(
            username="deep-news-monitor",
            password_hash="unused-in-test",
            full_name="Source Monitor",
            role_id=monitor_role.id,
            is_active=True,
        )
        self.db.add(monitor)
        self.db.commit()

        admin_response = create_test_client(self.harness, as_user_id=1).get(f"/posts/{post.id}")
        self.assertEqual(admin_response.status_code, 200, admin_response.text[:500])
        self.assertTrue(f'action="/posts/{post.id}/claim' in admin_response.text, "admin should be able to claim a new post")
        self.assertTrue('name="status" value="skipped"' in admin_response.text, "admin should see the skip action")

        editor_response = create_test_client(self.harness, as_user_id=2).get(f"/posts/{post.id}")
        self.assertEqual(editor_response.status_code, 200, editor_response.text[:500])
        self.assertTrue(f'action="/posts/{post.id}/claim' in editor_response.text, "editor should be able to claim a new post")
        self.assertFalse('name="status" value="skipped"' in editor_response.text, "editor should not skip an unassigned post")

        monitor_response = create_test_client(self.harness, as_user_id=monitor.id).get(f"/posts/{post.id}")
        self.assertEqual(monitor_response.status_code, 200, monitor_response.text[:500])
        self.assertFalse(f'action="/posts/{post.id}/claim' in monitor_response.text, "monitor should not claim a post")
        self.assertTrue('name="status" value="skipped"' in monitor_response.text, "monitor should be able to skip an unassigned post")

        viewer_response = create_test_client(self.harness, as_user_id=viewer.id).get(f"/posts/{post.id}")
        self.assertEqual(viewer_response.status_code, 200, viewer_response.text[:500])
        self.assertFalse(f'action="/posts/{post.id}/claim' in viewer_response.text, "viewer should not be able to claim a post")
        self.assertFalse('name="status" value="skipped"' in viewer_response.text, "viewer should not see the skip action")
        self.assertTrue("Tài khoản Người xem" in viewer_response.text, "viewer should see the read-only notice")

    def test_monitor_can_skip_new_post_through_status_action(self):
        from app.models import RawPost, Role, User

        post = self._post("Monitor can skip low-value story", "new")
        role = self.db.query(Role).filter_by(slug="monitor").one()
        monitor = User(
            username="monitor-skip-test",
            password_hash="unused-in-test",
            full_name="Monitor Skip Test",
            role_id=role.id,
            is_active=True,
        )
        self.db.add(monitor)
        self.db.commit()

        response = create_test_client(self.harness, as_user_id=monitor.id).post(
            f"/posts/{post.id}/status",
            data={"status": "skipped"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303, response.text[:500])
        self.db.expire_all()
        self.assertEqual(self.db.query(RawPost).filter_by(id=post.id).one().workflow_status, "skipped")

    def test_feed_translates_every_workflow_status_and_offers_each_filter(self):
        statuses_and_labels = {
            "verifying": "Đang Xác Minh",
            "reviewing": "Chờ Duyệt",
            "rejected": "Bác Bỏ",
            "skipped": "Bỏ Qua",
            "pending": "Chờ Xử Lý",
        }
        for status in statuses_and_labels:
            self._post(f"Localized {status} story", status)

        response = create_test_client(self.harness, as_user_id=1).get("/feed?status=all")

        self.assertEqual(response.status_code, 200, response.text[:500])
        for status, label in statuses_and_labels.items():
            with self.subTest(status=status):
                self.assertTrue(f'value="{status}"' in response.text, f"missing filter for {status}")
                self.assertTrue(label in response.text, f"missing Vietnamese label for {status}")
                self.assertFalse(f">{status}</span>" in response.text, f"raw workflow slug rendered for {status}")

    def test_completed_status_saves_the_published_url(self):
        from app.models import RawPost

        post = self._post("Completion URL must be saved", "approved", assigned_to=1)
        published_url = "https://news.example.com/published-story"
        response = create_test_client(self.harness, as_user_id=1).post(
            f"/posts/{post.id}/status",
            data={"status": "completed", "published_url": published_url},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303, response.text[:500])
        self.db.expire_all()
        stored = self.db.query(RawPost).filter_by(id=post.id).one()
        self.assertEqual(stored.workflow_status, "completed")
        self.assertEqual(stored.published_url, published_url, "completion action discarded the published link")

    def test_transition_notes_are_recorded_in_workflow_audit(self):
        from app.models import WorkflowAuditLog

        post = self._post("Review notes must be audited", "reviewing", assigned_to=2)
        notes = "Please revise the source attribution before approval."
        response = create_test_client(self.harness, as_user_id=3).post(
            f"/posts/{post.id}/status",
            data={"status": "editing", "notes": notes},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303, response.text[:500])
        self.db.expire_all()
        log = (
            self.db.query(WorkflowAuditLog)
            .filter_by(raw_post_id=post.id, action="update_status")
            .order_by(WorkflowAuditLog.id.desc())
            .first()
        )
        self.assertIsNotNone(log)
        self.assertEqual(log.note, notes, "status transition did not retain the reviewer note in the audit log")

    def test_returning_claimed_post_to_new_queue_clears_previous_assignee(self):
        from app.models import RawPost

        post = self._post("Returned story should be claimable", "claimed", assigned_to=2)
        response = create_test_client(self.harness, as_user_id=2).post(
            f"/posts/{post.id}/status",
            data={"status": "new"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303, response.text[:500])
        self.db.expire_all()
        stored = self.db.query(RawPost).filter_by(id=post.id).one()
        self.assertEqual(stored.workflow_status, "new")
        self.assertIsNone(stored.assigned_to, "a returned post must be available for another editor to claim")


if __name__ == "__main__":
    unittest.main()
