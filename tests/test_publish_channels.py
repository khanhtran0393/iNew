"""Publishing-channel regressions against real HTTP routes and a SQLite backup.

No API doubles, authentication overrides, external posts, or production writes
are used. These checks prove local configuration behavior, not remote uploads.
"""
from contextlib import closing, contextmanager
import hashlib
import html
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import zipfile

from bs4 import BeautifulSoup
import httpx


sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_user_deletion as deletion_fixture


PLATFORMS = ("telegram", "youtube", "facebook", "tiktok", "douyin", "zalo")


class PublishChannelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = deletion_fixture.UserDeletionTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()
        for name in ("database", "base_url", "admin", "username", "password", "admin_id", "work"):
            setattr(cls, name, getattr(cls.fixture, name))
        print("REAL_PUBLISH_CHANNEL_SERVER=" + cls.base_url, flush=True)
        print("PUBLISH_CHANNEL_SQLITE_BACKUP=" + str(cls.database), flush=True)
        candidates = cls.rows("SELECT file_path FROM generated_videos WHERE status='ready' ORDER BY id DESC")
        cls.source_video = None
        for (stored,) in candidates:
            candidate = Path(str(stored or ""))
            if not candidate.is_absolute():
                candidate = Path(__file__).resolve().parents[1] / "data" / candidate
            if candidate.is_file() and candidate.suffix.lower() == ".mp4" and candidate.stat().st_size > 1000:
                with candidate.open("rb") as stream:
                    if b"ftyp" in stream.read(64):
                        cls.source_video = candidate
                        break
        if cls.source_video:
            print("PUBLISH_REAL_EXISTING_MP4=" + str(cls.source_video), flush=True)

    @classmethod
    def rows(cls, query, params=()):
        return cls.fixture.rows(query, params)

    def create_target(self, platform, target_id="channel-configuration-check", access_token="", name=None,
                      client=None, publish_mode="manual", **kwargs):
        name = name if name is not None else "Publish QA " + uuid4().hex
        response = (client or self.admin).post("/settings/publish-targets/create", data={
            "name": name, "platform": platform, "target_id": target_id,
            "access_token": access_token, "publish_mode": publish_mode,
        }, **kwargs)
        return response, name

    def create_accepted(self, platform, **kwargs):
        response, name = self.create_target(platform, **kwargs)
        self.assertEqual(response.status_code, 303, response.text[:300])
        rows = self.rows("SELECT id FROM publish_targets WHERE name=?", (name.strip(),))
        self.assertEqual(len(rows), 1, "Accepted configuration did not save exactly one target")
        return rows[0][0], name

    def assert_rejected(self, response, name):
        self.assertIn(response.status_code, (400, 303), response.text[:300])
        self.assertEqual(self.rows("SELECT id FROM publish_targets WHERE name=?", (name.strip(),)), [],
                         "Invalid configuration was written to the real database")
        if response.status_code == 303:
            location = response.headers.get("location", "")
            query = parse_qs(urlsplit(location).query)
            message = query.get("publish_error", query.get("error", [""]))[0]
            self.assertTrue(message.strip(), "Rejected configuration has no visible error feedback")
            rendered = self.admin.get(location)
            self.assertEqual(rendered.status_code, 200)
            self.assertIn(message, html.unescape(rendered.text))
        else:
            self.assertTrue(response.text.strip())

    def api_target(self, target_id):
        response = self.admin.get("/api/publish-targets")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return next(t for t in response.json()["targets"] if t["id"] == target_id)

    def existing_video_for_post(self, workflow_status="approved", deleted=False):
        if self.source_video is None:
            self.skipTest("Requires a real ready MP4 from the existing local iNew database")
        relative = "outputs/publishing-check-" + uuid4().hex + ".mp4"
        copied = self.work / "data" / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.source_video, copied)
        result = self.fixture.run_python(
            "import json; from datetime import datetime,timezone; "
            "from app.database import SessionLocal; from app.models import RawPost,GeneratedVideo; "
            "db=SessionLocal(); "
            f"post=RawPost(title='Publishing verification', original_text='Content retained in downloadable publishing resources.', "
            f"status='ready', workflow_status={workflow_status!r}, "
            f"deleted_at={'datetime.now(timezone.utc)' if deleted else 'None'}); "
            "db.add(post); db.flush(); "
            f"video=GeneratedVideo(raw_post_id=post.id, output_path={relative!r}, title='Publishing verification video', status='ready'); "
            "db.add(video); db.commit(); print(json.dumps({'post_id':post.id,'video_id':video.id})); db.close()")
        ids = json.loads(result.splitlines()[-1])
        return ids["post_id"], ids["video_id"], relative, copied

    def reviewed_publication_payload(self, post_id, video_id, target_ids):
        """Use the same explicit review token required by the real publish UI."""
        post_response = self.admin.get(f"/api/posts/{post_id}")
        self.assertEqual(post_response.status_code, 200, post_response.text[:250])
        post = post_response.json()["post"]
        payload = {"post_id": post_id, "video_id": video_id, "target_ids": target_ids,
                   "editorial_revision": post["revision"]}
        review_response = self.admin.post("/api/publish-video/preflight", json=payload)
        self.assertEqual(review_response.status_code, 200, review_response.text[:300])
        payload["review_token"] = review_response.json()["review_token"]
        return payload

    @contextmanager
    def reject_database_write(self, operation, condition):
        # Exercise SQLite itself, rather than replacing the ORM or raising a
        # synthetic exception from application code.
        trigger = "reject_publish_target_" + uuid4().hex
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute(f"CREATE TRIGGER {trigger} BEFORE {operation} ON publish_targets "
                             f"WHEN {condition} BEGIN SELECT RAISE(ABORT, 'real publishing write constraint'); END")
        try:
            yield
        finally:
            with closing(sqlite3.connect(self.database)) as database, database:
                database.execute(f"DROP TRIGGER {trigger}")

    def pending_publication_record(self, post_id, target_id):
        # This is an explicit in-flight database state for access-control
        # verification. It is not evidence of an external upload or response.
        result = self.fixture.run_python(
            "import json; from app.database import SessionLocal; from app.models import PublishLog,AppSetting; "
            "db=SessionLocal(); "
            f"record=PublishLog(raw_post_id={post_id},publish_target_id={target_id},status='processing', "
            "error_message=json.dumps({'resume_state':{'stage':'pending_status_authorization_check'}})); "
            "db.add(record); "
            f"db.add(AppSetting(key='publish_upload_lock:{post_id}:{target_id}',value='retain-pending-state')); "
            f"db.add(AppSetting(key='auto_publish_dispatch:{post_id}:{target_id}',value='retain-pending-state')); "
            "db.commit(); print(record.id); db.close()")
        return int(result.splitlines()[-1])

    def assert_pending_status_rejected_without_changing_state(self, log_id, post_id, target_id):
        before = self.rows("SELECT status,platform_post_id,error_message FROM publish_logs WHERE id=?", (log_id,))
        keys = (f"publish_upload_lock:{post_id}:{target_id}", f"auto_publish_dispatch:{post_id}:{target_id}")
        locks = self.rows("SELECT key,value FROM app_settings WHERE key IN (?,?) ORDER BY key", keys)
        self.assertEqual(len(locks), 2)
        response = self.admin.post(f"/api/publish-logs/{log_id}/status", json={})
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertEqual(self.rows("SELECT status,platform_post_id,error_message FROM publish_logs WHERE id=?", (log_id,)), before,
                         "Rejected status continuation altered the pending publication")
        self.assertEqual(self.rows("SELECT key,value FROM app_settings WHERE key IN (?,?) ORDER BY key", keys), locks,
                         "Rejected status continuation removed duplicate-upload protection")

    def test_rendered_platform_selector_offers_all_six_supported_platforms(self):
        response = self.admin.get("/settings/ai")
        self.assertEqual(response.status_code, 200, response.text[:300])
        document = BeautifulSoup(response.text, "html.parser")
        select = document.find("select", {"name": "platform"})
        self.assertIsNotNone(select)
        values = [option.get("value") for option in select.find_all("option")]
        self.assertEqual(set(values), set(PLATFORMS))
        self.assertEqual(len(values), 6, "Duplicate platform choices confuse channel creation")

    def test_each_supported_channel_card_has_its_platform_name_instead_of_other(self):
        created = {p: self.create_accepted(p) for p in PLATFORMS}
        response = self.admin.get("/settings/ai")
        self.assertEqual(response.status_code, 200)
        document = BeautifulSoup(response.text, "html.parser")
        for platform, (target_id, name) in created.items():
            with self.subTest(platform=platform):
                heading = document.find("h4", string=lambda value: value and name in value)
                self.assertIsNotNone(heading, "Saved channel is absent from the rendered settings page")
                card = next(parent for parent in heading.parents if parent.find(
                    "form", action=f"/settings/publish-targets/{target_id}/delete"))
                text = card.get_text(" ", strip=True).casefold()
                self.assertNotIn("khác", text, "Known platform is incorrectly presented as unsupported/other")
                self.assertIn("facebook" if platform == "facebook" else platform, text)
                self.assertNotIn("đã kết nối thành công", text,
                                 "Saving a configuration must not claim a remote connection was verified")

    def test_unknown_platform_is_rejected_without_persisting_configuration(self):
        response, name = self.create_target("not-a-supported-platform")
        self.assert_rejected(response, name)

    def test_whitespace_only_channel_name_is_rejected_without_database_write(self):
        response, name = self.create_target("telegram", name="   ")
        self.assert_rejected(response, name)

    def test_telegram_and_facebook_require_their_remote_target_identifier(self):
        for platform in ("telegram", "facebook"):
            with self.subTest(platform=platform):
                response, name = self.create_target(platform, target_id="  ", publish_mode="automatic")
                self.assert_rejected(response, name)

    def test_manual_platforms_can_be_saved_without_an_unnecessary_remote_identifier(self):
        for platform in ("youtube", "tiktok", "douyin", "zalo"):
            with self.subTest(platform=platform):
                target_id, _ = self.create_accepted(platform, target_id="")
                self.assertEqual(self.rows("SELECT target_id FROM publish_targets WHERE id=?", (target_id,)), [("",)])

    def test_api_explains_each_platform_mode_without_claiming_an_untested_connection(self):
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                target_id, _ = self.create_accepted(platform)
                target = self.api_target(target_id)
                self.assertTrue(target.get("display_name"), "API omits the platform's human-readable name")
                self.assertEqual(target.get("publish_mode"), "manual")
                self.assertEqual(target.get("connection_status"), "ready_for_manual")
                self.assertEqual(urlsplit(target.get("upload_url", "")).scheme, "https")

    def test_douyin_manual_link_goes_to_douyin_instead_of_tiktok(self):
        target_id, _ = self.create_accepted("douyin")
        hostname = urlsplit(self.api_target(target_id).get("upload_url", "")).hostname or ""
        self.assertTrue(hostname == "douyin.com" or hostname.endswith(".douyin.com"), hostname)

    def test_saved_token_is_encrypted_and_absent_from_api_or_rendered_settings(self):
        credential = "configuration-check-" + uuid4().hex
        target_id, _ = self.create_accepted("facebook", access_token=credential)
        stored = self.rows("SELECT access_token FROM publish_targets WHERE id=?", (target_id,))[0][0]
        self.assertTrue(stored)
        self.assertNotEqual(stored, credential)
        self.assertNotIn(credential, self.admin.get("/settings/ai").text)
        payload = self.admin.get("/api/publish-targets").text
        self.assertNotIn(credential, payload)
        self.assertNotIn(stored, payload)
        target = self.api_target(target_id)
        self.assertNotIn("access_token", target)
        self.assertNotIn("extra_config", target)

    def test_toggle_removes_disabled_channel_from_publish_picker_and_retains_it_for_reenable(self):
        target_id, _ = self.create_accepted("youtube")
        path = f"/settings/publish-targets/{target_id}/toggle"
        self.assertEqual(self.admin.post(path).status_code, 303)
        active_ids = [t["id"] for t in self.admin.get("/api/publish-targets").json()["targets"]]
        self.assertNotIn(target_id, active_ids)
        self.assertEqual(self.rows("SELECT is_active FROM publish_targets WHERE id=?", (target_id,)), [(0,)])
        self.assertEqual(self.admin.post(path).status_code, 303)
        self.assertEqual(self.api_target(target_id)["id"], target_id)

    def test_anonymous_and_non_admin_users_cannot_create_publishing_channels(self):
        username = "publish_editor_" + uuid4().hex[:12]
        response = self.admin.post("/users/create", data={"username": username, "password": self.password,
            "full_name": "Publishing permission verification", "role_slug": "editor"})
        self.assertEqual(response.status_code, 303)
        with closing(self.fixture.login(username, self.password)) as editor:
            response, name = self.create_target("telegram", client=editor, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(self.rows("SELECT id FROM publish_targets WHERE name=?", (name,)), [])
        with httpx.Client(base_url=self.base_url, trust_env=False) as anonymous:
            response, name = self.create_target("telegram", client=anonymous, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(self.rows("SELECT id FROM publish_targets WHERE name=?", (name,)), [])

    def test_automatic_token_configuration_stays_unverified_until_remote_confirmation(self):
        target_id, _ = self.create_accepted("facebook", publish_mode="automatic",
                                           access_token="configuration-only-" + uuid4().hex)
        target = self.api_target(target_id)
        self.assertEqual(target.get("publish_mode"), "automatic")
        self.assertEqual(target.get("connection_status"), "unverified")

    def test_edit_blank_token_keeps_existing_encrypted_credential_and_explicit_clear_removes_it(self):
        target_id, _ = self.create_accepted("facebook", access_token="configuration-only-" + uuid4().hex)
        before = self.rows("SELECT access_token FROM publish_targets WHERE id=?", (target_id,))[0][0]
        path = f"/settings/publish-targets/{target_id}/update"
        name = "Edited publishing target " + uuid4().hex
        data = {"name": name, "platform": "facebook", "target_id": "updated-page-id",
                "access_token": "", "publish_mode": "manual"}
        response = self.admin.post(path, data=data)
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(self.rows("SELECT name,target_id,access_token FROM publish_targets WHERE id=?", (target_id,)),
                         [(name, "updated-page-id", before)])
        data["clear_token"] = "true"
        self.assertEqual(self.admin.post(path, data=data).status_code, 303)
        self.assertFalse(self.rows("SELECT access_token FROM publish_targets WHERE id=?", (target_id,))[0][0])

    def test_invalid_edit_cannot_replace_a_supported_platform_with_an_unknown_platform(self):
        target_id, name = self.create_accepted("youtube")
        before = self.rows("SELECT name,platform,target_id FROM publish_targets WHERE id=?", (target_id,))
        response = self.admin.post(f"/settings/publish-targets/{target_id}/update", data={
            "name": name, "platform": "unsupported-platform", "target_id": "changed", "publish_mode": "manual"})
        self.assertIn(response.status_code, (400, 303), response.text[:300])
        self.assertEqual(self.rows("SELECT name,platform,target_id FROM publish_targets WHERE id=?", (target_id,)), before)

    def test_foreign_origin_cannot_create_edit_toggle_or_delete_publishing_configuration(self):
        origin_headers = {"Origin": "https://unrelated.example", "Accept": "application/json"}
        response, name = self.create_target("youtube", headers=origin_headers)
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertEqual(self.rows("SELECT id FROM publish_targets WHERE name=?", (name,)), [])
        target_id, name = self.create_accepted("youtube")
        before = self.rows("SELECT name,platform,target_id,is_active FROM publish_targets WHERE id=?", (target_id,))
        for action in ("update", "toggle", "delete"):
            with self.subTest(action=action):
                response = self.admin.post(f"/settings/publish-targets/{target_id}/{action}", data={
                    "name": "Unauthorized update", "platform": "facebook", "target_id": "different",
                    "publish_mode": "manual"}, headers=origin_headers)
                self.assertEqual(response.status_code, 403, response.text[:300])
                self.assertEqual(self.rows("SELECT name,platform,target_id,is_active FROM publish_targets WHERE id=?", (target_id,)), before)

    def test_unapproved_or_deleted_post_cannot_be_published_through_direct_api(self):
        target_id, _ = self.create_accepted("youtube")
        for workflow_status, deleted in (("new", False), ("claimed", False), ("approved", True)):
            with self.subTest(workflow_status=workflow_status, deleted=deleted):
                post_id, video_id, relative, _ = self.existing_video_for_post(workflow_status, deleted)
                response = self.admin.post("/api/publish-video", json={
                    "post_id": post_id, "video_id": video_id, "video_rel_path": relative, "target_ids": [target_id]})
                self.assertEqual(response.status_code, 403, response.text[:300])
                self.assertEqual(self.rows("SELECT id FROM publish_logs WHERE raw_post_id=?", (post_id,)), [])

    def test_path_only_publish_cannot_use_another_posts_ready_video(self):
        target_id, _ = self.create_accepted("youtube")
        post_id, _, _, _ = self.existing_video_for_post()
        _, _, other_path, _ = self.existing_video_for_post()
        response = self.admin.post("/api/publish-video", json={
            "post_id": post_id, "video_rel_path": other_path, "target_ids": [target_id]})
        self.assertIn(response.status_code, (403, 404, 422), response.text[:300])
        self.assertEqual(self.rows("SELECT id FROM publish_logs WHERE raw_post_id=?", (post_id,)), [])

    def test_manual_publication_returns_a_downloadable_real_video_without_claiming_external_success(self):
        target_id, _ = self.create_accepted("youtube", target_id="")
        post_id, video_id, relative, copied = self.existing_video_for_post()
        payload = self.reviewed_publication_payload(post_id, video_id, [target_id])
        response = self.admin.post("/api/publish-video", json=payload)
        self.assertEqual(response.status_code, 200, response.text[:300])
        results = response.json().get("results", [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].get("status"), "manual_ready")
        self.assertNotEqual(results[0].get("status"), "success")
        self.assertFalse(results[0].get("published", False))
        logs = self.rows("SELECT status,platform_post_id FROM publish_logs WHERE raw_post_id=? AND publish_target_id=?", (post_id, target_id))
        self.assertTrue(logs)
        self.assertTrue(all(status == "manual_ready" for status, _ in logs))
        self.assertTrue(all(not external_id for _, external_id in logs),
                        "Manual preparation must not invent an external publication ID")
        package = self.admin.get(f"/api/posts/{post_id}/publish-package/{target_id}", params={"video_id": video_id})
        self.assertEqual(package.status_code, 200, package.text[:200] if len(package.content) < 1000 else "Package download failed")
        self.assertIn("zip", package.headers.get("content-type", ""))
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            videos = [name for name in archive.namelist() if name.casefold().endswith(".mp4")]
            self.assertEqual(len(videos), 1)
            self.assertEqual(hashlib.sha256(archive.read(videos[0])).digest(), hashlib.sha256(copied.read_bytes()).digest(),
                             "The downloaded package does not contain the selected real MP4")
            text_resources = [name for name in archive.namelist() if name.casefold().endswith((".json", ".txt", ".md"))]
            self.assertTrue(text_resources, "Manual publishing package omits all accompanying text/metadata")
            metadata = "\n".join(archive.read(name).decode("utf-8", errors="replace") for name in text_resources)
            self.assertIn("Publishing verification", metadata)
            self.assertNotIn("access_token", metadata)

    def test_manual_package_rejects_unapproved_post_and_video_from_another_post(self):
        target_id, _ = self.create_accepted("douyin", target_id="")
        post_id, video_id, _, _ = self.existing_video_for_post("new")
        response = self.admin.get(f"/api/posts/{post_id}/publish-package/{target_id}", params={"video_id": video_id})
        self.assertEqual(response.status_code, 403, response.text[:300])
        approved_post, _, _, _ = self.existing_video_for_post()
        response = self.admin.get(f"/api/posts/{approved_post}/publish-package/{target_id}", params={"video_id": video_id})
        self.assertIn(response.status_code, (403, 404, 422), response.text[:300])

    def test_tiktok_creator_information_requires_login_and_a_saved_token(self):
        target_id, _ = self.create_accepted("tiktok", target_id="")
        endpoint = f"/api/publish-targets/{target_id}/creator-info"
        with httpx.Client(base_url=self.base_url, trust_env=False) as anonymous:
            response = anonymous.get(endpoint, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 401, response.text[:300])
        response = self.admin.get(endpoint)
        self.assertEqual(response.status_code, 400, response.text[:300])
        self.assertNotEqual(response.status_code, 500)

    def test_manual_publication_status_never_changes_preparation_into_a_confirmed_external_post(self):
        target_id, _ = self.create_accepted("youtube", target_id="")
        post_id, video_id, _, _ = self.existing_video_for_post()
        payload = self.reviewed_publication_payload(post_id, video_id, [target_id])
        response = self.admin.post("/api/publish-video", json=payload)
        self.assertEqual(response.status_code, 200, response.text[:300])
        log_id = self.rows("SELECT id FROM publish_logs WHERE raw_post_id=? AND publish_target_id=? ORDER BY id DESC",
                           (post_id, target_id))[0][0]
        response = self.admin.post(f"/api/publish-logs/{log_id}/status", json={})
        self.assertEqual(response.status_code, 200, response.text[:300])
        result = response.json()["result"]
        self.assertEqual(result.get("status"), "manual_ready")
        self.assertFalse(result.get("success"))
        self.assertFalse(result.get("url"))

    def test_foreign_origin_cannot_publish_video_or_change_publication_status(self):
        target_id, _ = self.create_accepted("youtube", target_id="")
        post_id, video_id, _, _ = self.existing_video_for_post()
        data = self.reviewed_publication_payload(post_id, video_id, [target_id])
        headers = {"Origin": "https://unrelated.example", "Accept": "application/json"}
        response = self.admin.post("/api/publish-video", json=data, headers=headers)
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertEqual(self.rows("SELECT id FROM publish_logs WHERE raw_post_id=?", (post_id,)), [])
        self.assertEqual(self.admin.post("/api/publish-video", json=data).status_code, 200)
        log_id = self.rows("SELECT id FROM publish_logs WHERE raw_post_id=? AND publish_target_id=? ORDER BY id DESC",
                           (post_id, target_id))[0][0]
        response = self.admin.post(f"/api/publish-logs/{log_id}/status", json={}, headers=headers)
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertEqual(self.rows("SELECT status FROM publish_logs WHERE id=?", (log_id,)), [("manual_ready",)])

    def test_deleting_a_used_channel_retains_its_history_and_removes_it_from_every_channel_picker(self):
        target_id, name = self.create_accepted("youtube", target_id="")
        post_id, video_id, _, _ = self.existing_video_for_post()
        payload = self.reviewed_publication_payload(post_id, video_id, [target_id])
        response = self.admin.post("/api/publish-video", json=payload)
        self.assertEqual(response.status_code, 200, response.text[:300])
        history = self.rows("SELECT id,raw_post_id,publish_target_id,status,platform_post_id FROM publish_logs WHERE publish_target_id=?", (target_id,))
        self.assertTrue(history)
        response = self.admin.post(f"/settings/publish-targets/{target_id}/delete")
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(self.rows("SELECT id,raw_post_id,publish_target_id,status,platform_post_id FROM publish_logs WHERE publish_target_id=?", (target_id,)), history)
        self.assertEqual(self.rows("SELECT is_active FROM publish_targets WHERE id=?", (target_id,)), [(0,)])
        active_ids = [target["id"] for target in self.admin.get("/api/publish-targets").json()["targets"]]
        self.assertNotIn(target_id, active_ids)
        settings = self.admin.get("/settings/ai")
        self.assertEqual(settings.status_code, 200)
        document = BeautifulSoup(settings.text, "html.parser")
        self.assertIsNone(document.find("h4", string=lambda value: value and name in value))
        post_page = self.admin.get(f"/posts/{post_id}", params={"video_id": video_id})
        self.assertEqual(post_page.status_code, 200)
        document = BeautifulSoup(post_page.text, "html.parser")
        self.assertIsNone(document.find("input", {"name": "publish_target_cb", "value": str(target_id)}))
        self.admin.post(f"/settings/publish-targets/{target_id}/toggle")
        self.assertEqual(self.rows("SELECT is_active FROM publish_targets WHERE id=?", (target_id,)), [(0,)],
                         "A removed historical channel must not silently reactivate through its old URL")

    def test_database_failure_while_creating_a_channel_has_visible_feedback_and_no_partial_record(self):
        name = "Constraint publishing create " + uuid4().hex
        with self.reject_database_write("INSERT", "NEW.name='" + name + "'"):
            response, _ = self.create_target("youtube", name=name)
            self.assert_rejected(response, name)
        self.assertEqual(self.rows("SELECT id FROM publish_targets WHERE name=?", (name,)), [])

    def test_database_failure_while_editing_retains_every_original_field_and_credential(self):
        target_id, _ = self.create_accepted("facebook", access_token="configuration-only-" + uuid4().hex)
        before = self.rows("SELECT name,platform,target_id,access_token,extra_config,is_active FROM publish_targets WHERE id=?", (target_id,))
        name = "Constraint publishing edit " + uuid4().hex
        with self.reject_database_write("UPDATE", f"OLD.id={target_id}"):
            response = self.admin.post(f"/settings/publish-targets/{target_id}/update", data={
                "name": name, "platform": "youtube", "target_id": "changed-channel-id", "publish_mode": "manual",
                "access_token": "new-configuration-only-" + uuid4().hex})
            self.assert_rejected(response, name)
        self.assertEqual(self.rows("SELECT name,platform,target_id,access_token,extra_config,is_active FROM publish_targets WHERE id=?", (target_id,)), before,
                         "A failed database transaction partially changed the saved channel or its encrypted credential")

    def test_pending_zalo_status_cannot_continue_after_post_approval_is_revoked(self):
        target_id, _ = self.create_accepted("zalo", target_id="")
        post_id, _, _, _ = self.existing_video_for_post()
        log_id = self.pending_publication_record(post_id, target_id)
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("UPDATE raw_posts SET workflow_status='new' WHERE id=?", (post_id,))
        self.assert_pending_status_rejected_without_changing_state(log_id, post_id, target_id)

    def test_pending_zalo_status_cannot_continue_after_approved_post_is_soft_deleted(self):
        target_id, _ = self.create_accepted("zalo", target_id="")
        post_id, _, _, _ = self.existing_video_for_post()
        log_id = self.pending_publication_record(post_id, target_id)
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("UPDATE raw_posts SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (post_id,))
        self.assert_pending_status_rejected_without_changing_state(log_id, post_id, target_id)

    def test_pending_zalo_status_cannot_continue_after_its_channel_is_disabled(self):
        target_id, _ = self.create_accepted("zalo", target_id="")
        post_id, _, _, _ = self.existing_video_for_post()
        log_id = self.pending_publication_record(post_id, target_id)
        self.assertEqual(self.admin.post(f"/settings/publish-targets/{target_id}/toggle").status_code, 303)
        self.assertEqual(self.rows("SELECT is_active FROM publish_targets WHERE id=?", (target_id,)), [(0,)])
        self.assert_pending_status_rejected_without_changing_state(log_id, post_id, target_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
