"""Exercise real publication guards with isolated SQLite and existing media.

No network response is replaced or simulated. Calls stop at local eligibility,
manual preparation or database claim decisions; no external upload is attempted.
"""
import asyncio
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine

from app.config import settings
from app.database import Base, SessionLocal
from app.models import AppSetting, GeneratedVideo, PublishLog, PublishTarget, RawPost
from app.services import auto_publish_service as automatic
from app.services import multi_platform_publisher as dispatcher


def _existing_video():
    roots = [Path(settings.DATA_ROOT_PATH or settings.data_dir), Path(__file__).resolve().parents[1] / "data"]
    database_paths = {root / "ak_news.db" for root in roots}
    configured = str(settings.DATABASE_URL or "")
    if configured.startswith("sqlite:///"):
        database_paths.add(Path(configured[len("sqlite:///"):]))
    for database_path in database_paths:
        if not database_path.is_file():
            continue
        try:
            with closing(sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)) as connection:
                rows = connection.execute("SELECT file_path FROM generated_videos WHERE status='ready' ORDER BY id DESC").fetchall()
        except sqlite3.Error:
            continue
        for (stored,) in rows:
            path = Path(str(stored or ""))
            candidates = [path] if path.is_absolute() else [root / path for root in roots]
            for candidate in candidates:
                if candidate.is_file() and candidate.suffix.lower() == ".mp4" and candidate.stat().st_size > 1000:
                    with candidate.open("rb") as video:
                        if b"ftyp" in video.read(64):
                            return candidate.resolve()
    # This isolated dispatcher test needs real media, but the live database may
    # have no GeneratedVideo rows. Reuse an existing local output without
    # registering or changing it.
    for root in roots:
        for folder in ("lipsync", "outputs", "final_outputs"):
            media_dir = root / folder
            if not media_dir.is_dir():
                continue
            for candidate in sorted(media_dir.glob("*.mp4")):
                try:
                    if candidate.stat().st_size <= 1000:
                        continue
                    with candidate.open("rb") as video:
                        if b"ftyp" in video.read(64):
                            return candidate.resolve()
                except OSError:
                    continue
    return None


class PublishDispatchStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video_path = _existing_video()
        if cls.video_path is None:
            raise unittest.SkipTest("Requires an existing real ready MP4; no substitute media is generated")
        cls.directory = tempfile.TemporaryDirectory(prefix="inew_dispatch_state_")
        cls.engine = create_engine(f"sqlite:///{(Path(cls.directory.name) / 'dispatch.db').as_posix()}")
        Base.metadata.create_all(cls.engine)
        cls.previous_bind = SessionLocal.kw.get("bind")
        SessionLocal.configure(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        SessionLocal.configure(bind=cls.previous_bind)
        cls.engine.dispose()
        cls.directory.cleanup()

    def setUp(self):
        self.db = SessionLocal()
        for model in (PublishLog, GeneratedVideo, PublishTarget, RawPost, AppSetting):
            self.db.query(model).delete()
        self.db.commit()
        self.post = RawPost(title="Dispatch eligibility verification", original_text="Local eligibility verification", status="ready", workflow_status="approved")
        self.target = PublishTarget(name="Local manual preparation", platform="youtube", target_id="", is_active=True,
                                    extra_config=json.dumps({"publish_mode": "manual"}))
        self.db.add_all([self.post, self.target])
        self.db.flush()
        self.video = GeneratedVideo(raw_post_id=self.post.id, file_path=str(self.video_path), title="Existing ready media", status="ready")
        self.db.add(self.video)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def dispatch(self):
        return asyncio.run(dispatcher.dispatch_video_to_targets(self.post.id, [self.target.id], video_path=self.video_path))[0]

    def test_deleted_post_cannot_prepare_or_dispatch(self):
        self.post.deleted_at = datetime.now(timezone.utc)
        self.db.commit()
        self.assertEqual(self.dispatch()["status"], "failed")
        self.assertEqual(self.db.query(PublishLog).count(), 0)

    def test_unapproved_post_cannot_prepare_or_dispatch(self):
        for state in ("claimed", "ready", "reviewing", "rejected", "archived"):
            with self.subTest(state=state):
                self.post.workflow_status = state
                self.db.commit()
                self.assertEqual(self.dispatch()["status"], "failed")
        self.assertEqual(self.db.query(PublishLog).count(), 0)

    def test_rejected_or_duplicate_post_cannot_prepare_or_dispatch(self):
        for state in ("rejected", "duplicate"):
            with self.subTest(state=state):
                self.post.status = state
                self.db.commit()
                self.assertEqual(self.dispatch()["status"], "failed")
        self.assertEqual(self.db.query(PublishLog).count(), 0)

    def test_approved_post_prepares_real_media_without_claiming_publication(self):
        result = self.dispatch()
        self.assertEqual(result["status"], "manual_ready")
        self.assertFalse(result["ok"])
        self.assertEqual(result["published_url"], "")
        self.assertEqual(self.db.query(PublishLog).one().status, "manual_ready")

    def test_automatic_telegram_and_facebook_without_credentials_prepare_manual_package(self):
        self.target.extra_config = json.dumps({"publish_mode": "automatic"})
        self.target.access_token = None
        self.db.commit()

        cases = (
            ("telegram", "https://web.telegram.org/", "publish_video_to_telegram"),
            ("facebook", "https://business.facebook.com/", "publish_video_to_facebook"),
        )
        for platform, upload_url, helper_name in cases:
            with self.subTest(platform=platform):
                self.target.platform = platform
                self.db.query(PublishLog).delete()
                self.db.query(AppSetting).filter(AppSetting.key.like(f"{dispatcher.UPLOAD_LOCK_PREFIX}%")).delete(synchronize_session=False)
                self.db.commit()
                helper = patch.object(dispatcher, helper_name, side_effect=AssertionError("platform upload must not start"))
                telegram_token = patch.object(dispatcher.settings, "TELEGRAM_BOT_TOKEN", "", create=True)
                with helper as upload, telegram_token:
                    result = self.dispatch()
                upload.assert_not_called()
                self.assertEqual(result["status"], "manual_ready")
                self.assertFalse(result["ok"])
                self.assertEqual(result["published_url"], "")
                self.assertEqual(result["upload_url"], upload_url)
                self.assertEqual(result["package_url"], f"/api/posts/{self.post.id}/publish-package/{self.target.id}")
                logs = self.db.query(PublishLog).all()
                self.assertEqual(len(logs), 1)
                self.assertEqual(logs[0].status, "manual_ready")

    def test_uploading_log_prevents_another_upload(self):
        self.db.add(PublishLog(raw_post_id=self.post.id, publish_target_id=self.target.id, status="uploading"))
        self.db.commit()
        result = dispatcher._previous_upload_result(self.db, self.post.id, self.target.id)
        self.assertIsNotNone(result)
        self.assertTrue(result["already_processing"])

    def test_claim_with_malformed_retained_json_does_not_crash_cycle(self):
        automatic.set_auto_publish_enabled(self.db, True)
        key = f"{automatic._CLAIM_PREFIX}{self.post.id}:{self.target.id}"
        for value in ('{}', '[]', '{"claimed_at":null}', '{"claimed_at":{}}', 'invalid'):
            with self.subTest(value=value):
                self.db.query(AppSetting).filter_by(key=key).delete()
                self.db.add(AppSetting(key=key, value=value))
                self.db.commit()
                claimed = automatic._claim_candidate(self.post.id, self.video.id, self.target.id)
                self.assertIsNotNone(claimed)
                automatic._release_claim(self.post.id, self.target.id, claimed[2])

    def test_removed_video_invalidates_attempt_instead_of_crashing(self):
        automatic.set_auto_publish_enabled(self.db, True)
        video_id = self.video.id
        claim = automatic._claim_candidate(self.post.id, video_id, self.target.id)
        self.assertIsNotNone(claim)
        self.db.delete(self.video)
        self.db.commit()
        self.assertFalse(automatic._record_attempt(self.post.id, video_id, self.target.id, claim[2]))

    def test_stale_claim_does_not_override_unknown_external_dispatch_marker(self):
        automatic.set_auto_publish_enabled(self.db, True)
        stamp = datetime.now(timezone.utc) - timedelta(days=1)
        self.db.add_all([
            AppSetting(key=f"{automatic._CLAIM_PREFIX}{self.post.id}:{self.target.id}", value=json.dumps({"claimed_at": stamp.isoformat(), "token": "retained"})),
            AppSetting(key=f"{automatic._DISPATCH_MARKER_PREFIX}{self.post.id}:{self.target.id}", value=json.dumps({"state": "indeterminate", "token": "retained"})),
        ])
        self.db.commit()
        self.assertIsNone(automatic._claim_candidate(self.post.id, self.video.id, self.target.id))

    def test_caption_escapes_source_link_and_hashtags(self):
        self.post.original_url = 'https://example.org/news?a="b"&c=d'
        caption = dispatcher.build_telegram_caption(self.post, self.target, {"hashtags": '#news <broken> & update'})
        self.assertIn('href="https://example.org/news?a=&quot;b&quot;&amp;c=d"', caption)
        self.assertIn('#news &lt;broken&gt; &amp; update', caption)

    def test_automatic_script_cannot_supply_persisted_consent(self):
        self.video.script_json = json.dumps({"hook_title": "Preserved title", "platform_options": {str(self.target.id): {"consent": True, "privacy_level": "SELF_ONLY"}}})
        script = automatic._script_data(self.video)
        self.assertEqual(script["hook_title"], "Preserved title")
        self.assertNotIn("consent", script["platform_options"][str(self.target.id)])

    def test_two_database_connections_cannot_claim_the_same_upload(self):
        post_id, target_id = self.post.id, self.target.id
        def claim():
            with SessionLocal() as db:
                return dispatcher._claim_upload_lock(db, post_id, target_id)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: claim(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.db.query(AppSetting).filter_by(key=f"{dispatcher.UPLOAD_LOCK_PREFIX}{post_id}:{target_id}").count(), 1)

    def test_recheck_observes_approval_withdrawn_by_another_connection(self):
        post_id, target_id = self.post.id, self.target.id
        self.assertTrue(dispatcher._claim_upload_lock(self.db, post_id, target_id))
        with SessionLocal() as other:
            other.query(RawPost).filter_by(id=post_id).update({"workflow_status": "reviewing"})
            other.commit()
        result = dispatcher._recheck_dispatch_after_claim(self.db, post_id, target_id, "youtube")
        self.assertEqual(result["status"], "failed")

    def test_recheck_observes_channel_disabled_by_another_connection(self):
        post_id, target_id = self.post.id, self.target.id
        self.assertTrue(dispatcher._claim_upload_lock(self.db, post_id, target_id))
        with SessionLocal() as other:
            other.query(PublishTarget).filter_by(id=target_id).update({"is_active": False})
            other.commit()
        result = dispatcher._recheck_dispatch_after_claim(self.db, post_id, target_id, "youtube")
        self.assertEqual(result["status"], "failed")

    def test_real_automatic_cycle_prepares_once_without_claiming_remote_success(self):
        automatic.set_auto_publish_enabled(self.db, True)
        first = asyncio.run(automatic.run_auto_publish_cycle())
        self.assertEqual(first["manual_ready"], 1)
        self.assertEqual(first["published"], 0)
        second = asyncio.run(automatic.run_auto_publish_cycle())
        self.assertEqual(second["claimed"], 0)
        self.assertEqual(self.db.query(PublishLog).one().status, "manual_ready")
        self.assertEqual(self.db.query(AppSetting).filter(AppSetting.key.startswith(automatic._CLAIM_PREFIX)).count(), 0)
        self.assertEqual(self.db.query(AppSetting).filter(AppSetting.key.startswith(automatic._DISPATCH_MARKER_PREFIX)).count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
