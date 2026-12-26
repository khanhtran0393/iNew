"""Channel edits against the real app, real login, and an isolated SQLite backup.

These checks never upload a video or treat a configuration value as a verified
external credential. They exercise actual route validation and persistence.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_user_deletion as deletion_fixture


class PublishChannelConfigSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = deletion_fixture.UserDeletionTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()
        cls.admin = cls.fixture.admin
        print("CHANNEL_EDIT_REAL_SERVER=" + cls.fixture.base_url, flush=True)
        print("CHANNEL_EDIT_ISOLATED_DATABASE=" + str(cls.fixture.database), flush=True)

    def rows(self, query, params=()):
        return self.fixture.rows(query, params)

    def create_target(self, platform="youtube", token="", name=None, channel_id="channel-config-id"):
        name = name or "Channel configuration validation " + uuid4().hex
        response = self.admin.post("/settings/publish-targets/create", data={
            "name": name, "platform": platform, "target_id": channel_id,
            "access_token": token, "publish_mode": "manual"})
        self.assert_notice(response, "publish_notice")
        return self.rows("SELECT id FROM publish_targets WHERE name=?", (name,))[0][0]

    def update(self, target_pk, **fields):
        payload = {"name": "Edited configuration " + uuid4().hex,
                   "platform": "youtube", "target_id": "channel-config-id",
                   "access_token": "", "publish_mode": "manual"}
        payload.update(fields)
        return self.admin.post(f"/settings/publish-targets/{target_pk}/update", data=payload)

    def snapshot(self, target_id):
        return self.rows("SELECT name,platform,target_id,access_token,extra_config,is_active "
                         "FROM publish_targets WHERE id=?", (target_id,))

    def assert_notice(self, response, kind):
        self.assertEqual(response.status_code, 303, response.text[:250])
        self.assertIn(kind, parse_qs(urlsplit(response.headers.get("location", "")).query))

    def add_local_history(self, target_id):
        output = self.fixture.run_python(
            "from app.database import SessionLocal; from app.models import RawPost,PublishLog; "
            "db=SessionLocal(); post=RawPost(title='Configuration history preservation',original_text='Retain local history'); "
            "db.add(post); db.flush(); "
            f"record=PublishLog(raw_post_id=post.id,publish_target_id={target_id},status='manual_ready'); "
            "db.add(record); db.commit(); print(record.id); db.close()")
        return int(output.splitlines()[-1])

    def reserve_first_upload(self, target_id):
        output = self.fixture.run_python(
            "from app.database import SessionLocal; from app.models import RawPost; "
            "from app.services.multi_platform_publisher import _claim_upload_lock; "
            "db=SessionLocal(); post=RawPost(title='Channel reservation validation',original_text='Local validation only'); "
            "db.add(post); db.commit(); "
            f"assert _claim_upload_lock(db,post.id,{target_id}); print(post.id); db.close()")
        return int(output.splitlines()[-1])

    def test_first_upload_reservation_blocks_platform_and_target_identifier_changes(self):
        for fields in ({"target_id": "different-channel"}, {"platform": "facebook", "clear_token": "true"}):
            with self.subTest(fields=fields):
                target_id = self.create_target()
                self.reserve_first_upload(target_id)
                self.assertEqual(self.rows("SELECT id FROM publish_logs WHERE publish_target_id=?", (target_id,)), [])
                before = self.snapshot(target_id)
                self.assert_notice(self.update(target_id, **fields), "publish_error")
                self.assertEqual(self.snapshot(target_id), before)

    def test_active_auto_dispatch_and_claim_markers_block_channel_identity_changes(self):
        for prefix in ("auto_publish_dispatch:", "auto_publish_claim:"):
            with self.subTest(prefix=prefix):
                target_id = self.create_target()
                self.fixture.run_python(
                    "import json; from datetime import datetime,timezone; "
                    "from app.database import SessionLocal; from app.models import AppSetting; db=SessionLocal(); "
                    f"db.add(AppSetting(key={prefix!r}+'1:'+str({target_id}), "
                    "value=json.dumps({'claimed_at':datetime.now(timezone.utc).isoformat(),'token':'configuration-reservation'}))); "
                    "db.commit(); db.close()")
                before = self.snapshot(target_id)
                self.assert_notice(self.update(target_id, target_id="different-channel"), "publish_error")
                self.assertEqual(self.snapshot(target_id), before)

    def test_platform_change_cannot_reuse_another_platforms_saved_credential(self):
        target_id = self.create_target(token="configuration-only-" + uuid4().hex)
        before = self.snapshot(target_id)
        response = self.update(target_id, platform="facebook")
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_platform_change_accepts_an_explicit_new_credential_or_clear(self):
        for clear in (False, True):
            with self.subTest(clear=clear):
                target_id = self.create_target(token="configuration-only-" + uuid4().hex)
                before = self.snapshot(target_id)[0][3]
                fields = {"platform": "facebook"}
                if clear:
                    fields["clear_token"] = "true"
                else:
                    fields["access_token"] = "replacement-configuration-only-" + uuid4().hex
                self.assert_notice(self.update(target_id, **fields), "publish_notice")
                platform, credential = self.rows("SELECT platform,access_token FROM publish_targets WHERE id=?", (target_id,))[0]
                self.assertEqual(platform, "facebook")
                if clear:
                    self.assertFalse(credential)
                else:
                    self.assertNotEqual(credential, before)

    def test_platform_change_cannot_relabel_publication_history(self):
        target_id = self.create_target()
        log_id = self.add_local_history(target_id)
        before = self.snapshot(target_id)
        response = self.update(target_id, platform="douyin")
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)
        self.assertEqual(self.rows("SELECT publish_target_id,status FROM publish_logs WHERE id=?", (log_id,)),
                         [(target_id, "manual_ready")])

    def test_target_identifier_change_cannot_reassign_existing_publication_history(self):
        target_id = self.create_target()
        self.add_local_history(target_id)
        before = self.snapshot(target_id)
        response = self.update(target_id, target_id="a-different-channel")
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_existing_history_still_allows_same_channel_credential_renewal(self):
        target_id = self.create_target(token="configuration-only-" + uuid4().hex)
        log_id = self.add_local_history(target_id)
        before = self.snapshot(target_id)[0][3]
        response = self.update(target_id, access_token="renewed-configuration-only-" + uuid4().hex)
        self.assert_notice(response, "publish_notice")
        self.assertNotEqual(self.snapshot(target_id)[0][3], before)
        self.assertEqual(self.rows("SELECT publish_target_id,status FROM publish_logs WHERE id=?", (log_id,)),
                         [(target_id, "manual_ready")])

    def test_douyin_json_identity_cannot_change_when_history_has_no_explicit_target_id(self):
        target_id = self.create_target(platform="douyin", channel_id="", token=json.dumps({
            "access_token": "configuration-only-" + uuid4().hex, "open_id": "original-open-id"}))
        self.add_local_history(target_id)
        before = self.snapshot(target_id)
        response = self.update(target_id, platform="douyin", target_id="", access_token=json.dumps({
            "access_token": "renewed-configuration-only-" + uuid4().hex, "open_id": "different-open-id"}))
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_douyin_json_identity_allows_same_account_renewal_and_explicit_clear(self):
        target_id = self.create_target(platform="douyin", channel_id="", token=json.dumps({
            "access_token": "configuration-only-" + uuid4().hex, "open_id": "original-open-id"}))
        self.add_local_history(target_id)
        self.assert_notice(self.update(target_id, platform="douyin", target_id="", access_token=json.dumps({
            "access_token": "renewed-configuration-only-" + uuid4().hex, "open_id": "original-open-id"})), "publish_notice")
        self.assert_notice(self.update(target_id, platform="douyin", target_id="", clear_token="true"), "publish_notice")
        self.assertEqual(self.rows("SELECT target_id,access_token FROM publish_targets WHERE id=?", (target_id,)), [("", None)])

    def test_douyin_clear_retains_identity_and_rejects_a_different_account_later(self):
        for reservation_only in (False, True):
            with self.subTest(reservation_only=reservation_only):
                target_id = self.create_target(platform="douyin", channel_id="", token=json.dumps({
                    "access_token": "configuration-only-" + uuid4().hex, "open_id": "original-open-id"}))
                if reservation_only:
                    self.reserve_first_upload(target_id)
                else:
                    self.add_local_history(target_id)
                self.assert_notice(self.update(target_id, platform="douyin", target_id="", clear_token="true"), "publish_notice")
                before = self.snapshot(target_id)
                response = self.update(target_id, platform="douyin", target_id="", access_token=json.dumps({
                    "access_token": "renewed-configuration-only-" + uuid4().hex, "open_id": "different-open-id"}))
                self.assert_notice(response, "publish_error")
                self.assertEqual(self.snapshot(target_id), before)

    def test_douyin_clear_allows_restoring_same_account_without_assigning_target_id(self):
        target_id = self.create_target(platform="douyin", channel_id="", token=json.dumps({
            "access_token": "configuration-only-" + uuid4().hex, "open_id": "original-open-id"}))
        self.add_local_history(target_id)
        self.assert_notice(self.update(target_id, platform="douyin", target_id="", clear_token="true"), "publish_notice")
        options = json.loads(self.snapshot(target_id)[0][4])
        self.assertEqual(options.get("identity_open_id"), "original-open-id")
        self.assert_notice(self.update(target_id, platform="douyin", target_id="", access_token=json.dumps({
            "access_token": "renewed-configuration-only-" + uuid4().hex, "open_id": "original-open-id"})), "publish_notice")
        self.assertEqual(self.rows("SELECT target_id FROM publish_targets WHERE id=?", (target_id,)), [("",)])

    def test_douyin_first_upload_reservation_blocks_explicit_open_id_change(self):
        target_id = self.create_target(platform="douyin", channel_id="", token=json.dumps({
            "access_token": "configuration-only-" + uuid4().hex, "open_id": "original-open-id"}))
        self.reserve_first_upload(target_id)
        before = self.snapshot(target_id)
        response = self.update(target_id, platform="douyin", target_id="", access_token=json.dumps({
            "access_token": "renewed-configuration-only-" + uuid4().hex, "open_id": "different-open-id"}))
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_archived_channel_cannot_be_changed_by_its_old_edit_url(self):
        target_id = self.create_target()
        self.add_local_history(target_id)
        self.assert_notice(self.admin.post(f"/settings/publish-targets/{target_id}/delete"), "publish_notice")
        before = self.snapshot(target_id)
        self.assertTrue(json.loads(before[0][4])["archived"])
        response = self.update(target_id, access_token="new-configuration-only-" + uuid4().hex)
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_explicit_clear_wins_over_a_filled_replacement_field(self):
        target_id = self.create_target(token="configuration-only-" + uuid4().hex)
        response = self.update(target_id, clear_token="true", access_token="filled-configuration-only-" + uuid4().hex)
        self.assert_notice(response, "publish_notice")
        self.assertEqual(self.rows("SELECT access_token FROM publish_targets WHERE id=?", (target_id,)), [(None,)])

    def test_json_array_is_rejected_instead_of_saved_as_a_bearer_token(self):
        target_id = self.create_target(token="configuration-only-" + uuid4().hex)
        before = self.snapshot(target_id)
        response = self.update(target_id, access_token='[{"access_token":"configuration-only"}]')
        self.assert_notice(response, "publish_error")
        self.assertEqual(self.snapshot(target_id), before)

    def test_edit_card_preserves_unsupported_legacy_platform_until_explicit_selection(self):
        target_id = self.create_target()
        with closing(sqlite3.connect(self.fixture.database)) as database, database:
            database.execute("UPDATE publish_targets SET platform='retired-platform' WHERE id=?", (target_id,))
        document = BeautifulSoup(self.admin.get("/settings/ai").text, "html.parser")
        form = document.find("form", action=f"/settings/publish-targets/{target_id}/update")
        select = form.find("select", {"name": "platform"})
        selected = select.find("option", selected=True)
        self.assertIsNotNone(selected, "Legacy platform silently falls back to the first supported service")
        self.assertEqual(selected.get("value"), "retired-platform")


if __name__ == "__main__":
    unittest.main(verbosity=2)
