"""Integration coverage for atomic automatic-publication claims and dispatch."""
import asyncio
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.config import settings
from app.database import SessionLocal
from app.models import AppSetting, GeneratedVideo, PublishLog, PublishTarget, RawPost
from app.services import auto_publish_service
from app.services.auto_publish_service import (
    _CLAIM_PREFIX,
    _DISPATCH_MARKER_PREFIX,
    _claim_candidate,
    _release_claim,
    _renew_claim,
    get_auto_publish_config,
    run_auto_publish_cycle,
    set_auto_publish_enabled,
)
from app.services.auto_video_service import (
    _claim_global_auto_video_render,
    _release_global_auto_video_render,
    _claim_auto_video_post,
    _release_auto_video_claim,
    pick_auto_video_candidates,
    run_auto_video_cycle,
    set_auto_video_enabled,
)
from app.services.multi_platform_publisher import publish_video_to_telegram
from tests.test_harness import IsolatedDatabaseHarness


def _find_existing_ready_video():
    roots = [Path(settings.data_dir), Path(__file__).resolve().parents[1] / "data"]
    database_paths = {root / "ak_news.db" for root in roots}
    configured_url = str(settings.DATABASE_URL or "")
    if configured_url.startswith("sqlite:///"):
        configured_path = Path(configured_url[len("sqlite:///"):])
        database_paths.add(configured_path if configured_path.is_absolute() else Path.cwd() / configured_path)

    for database_path in database_paths:
        if not database_path.is_file():
            continue
        try:
            with sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True) as connection:
                rows = connection.execute(
                    "SELECT file_path FROM generated_videos WHERE status = 'ready' ORDER BY id DESC"
                ).fetchall()
        except sqlite3.Error:
            continue
        for (stored_path,) in rows:
            value = str(stored_path or "").strip()
            if not value:
                continue
            path = Path(value)
            candidates = [path] if path.is_absolute() else [root / path for root in roots]
            for candidate in candidates:
                if candidate.is_file() and candidate.stat().st_size > 0 and candidate.suffix.lower() == ".mp4":
                    return candidate
    return None


class TestAutoPublishWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_video = _find_existing_ready_video()
        if source_video is None:
            raise unittest.SkipTest("Requires a real ready MP4 in the local iNew data set")
        cls.previous_data_root = settings.DATA_ROOT_PATH
        cls.harness = IsolatedDatabaseHarness(seed=False)
        cls.data_root = Path(tempfile.mkdtemp(prefix="auto_publish_media_", dir=Path(cls.harness.temp_dir).parent))
        (cls.data_root / "outputs").mkdir(parents=True)
        cls.video_file = cls.data_root / "outputs" / "existing-ready-video.mp4"
        shutil.copy2(source_video, cls.video_file)
        settings.DATA_ROOT_PATH = cls.data_root

    @classmethod
    def tearDownClass(cls):
        settings.DATA_ROOT_PATH = cls.previous_data_root
        cls.harness.teardown()
        shutil.rmtree(cls.data_root, ignore_errors=True)

    def setUp(self):
        self.db = self.harness.get_session()
        self.db.query(PublishLog).delete()
        self.db.query(GeneratedVideo).delete()
        self.db.query(PublishTarget).delete()
        self.db.query(RawPost).delete()
        self.db.query(AppSetting).delete()
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_atomic_claim_dispatches_approved_video_once_and_never_publishes_unapproved_post(self):
        approved = RawPost(
            title="Approved isolated worker check",
            original_text="Isolated integration test content.",
            status="ready",
            workflow_status="approved",
        )
        unapproved = RawPost(
            title="Unapproved isolated worker check",
            original_text="This item must stay in review.",
            status="ready",
            workflow_status="claimed",
        )
        target = PublishTarget(
            platform="youtube",
            name="Isolated manual package target",
            target_id="isolated-local-target",
            is_active=True,
        )
        self.db.add_all([approved, unapproved, target])
        self.db.flush()
        approved_video = GeneratedVideo(
            raw_post_id=approved.id,
            title="Approved test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
            script_json=json.dumps({"hook_title": "Approved isolated test"}),
        )
        unapproved_video = GeneratedVideo(
            raw_post_id=unapproved.id,
            title="Unapproved test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add_all([approved_video, unapproved_video])
        self.db.commit()
        ids = (approved.id, approved_video.id, target.id, unapproved.id)

        self.assertEqual(get_auto_publish_config(self.db), {"enabled": False})
        self.assertEqual(asyncio.run(run_auto_publish_cycle())["claimed"], 0)
        set_auto_publish_enabled(self.db, True)

        barrier = threading.Barrier(2)

        def try_claim():
            barrier.wait()
            return _claim_candidate(ids[0], ids[1], ids[2])

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: try_claim(), range(2)))
        self.assertEqual(sum(item is not None for item in claims), 1)
        winning_claim = next(item for item in claims if item is not None)
        _release_claim(ids[0], ids[2], winning_claim[2])

        summary = asyncio.run(run_auto_publish_cycle())
        self.assertEqual(summary["manual_ready"], 1)
        self.assertEqual(summary["published"], 0)
        self.assertEqual(summary["failed"], 0)
        self.db.expire_all()
        self.assertEqual(
            [row.status for row in self.db.query(PublishLog).filter_by(raw_post_id=ids[0]).all()],
            ["manual_ready"],
        )
        self.assertEqual(self.db.query(PublishLog).filter_by(raw_post_id=ids[3]).count(), 0)

        asyncio.run(run_auto_publish_cycle())
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishLog).filter_by(raw_post_id=ids[0]).count(), 1)
        self.assertIsNone(
            self.db.query(AppSetting).filter_by(
                key=f"{_DISPATCH_MARKER_PREFIX}{ids[0]}:{ids[2]}"
            ).first()
        )
        set_auto_publish_enabled(self.db, False)
        self.assertEqual(asyncio.run(run_auto_publish_cycle())["claimed"], 0)

    def test_expired_claim_cleanup_cannot_remove_a_new_workers_claim(self):
        post = RawPost(
            title="Claim ownership check",
            original_text="A real approved post for isolated claim testing.",
            status="ready",
            workflow_status="approved",
        )
        target = PublishTarget(
            platform="youtube",
            name="Isolated ownership target",
            target_id="isolated-claim-target",
            is_active=True,
        )
        self.db.add_all([post, target])
        self.db.flush()
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Ready claim test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add(video)
        self.db.commit()
        post_id, video_id, target_id = post.id, video.id, target.id
        set_auto_publish_enabled(self.db, True)

        first_clock = datetime.now(timezone.utc).replace(tzinfo=None)
        with patch("app.services.auto_publish_service._utcnow", return_value=first_clock):
            first_claim = _claim_candidate(post_id, video_id, target_id)
        self.assertIsNotNone(first_claim)
        first_owner = first_claim[2]

        with patch(
            "app.services.auto_publish_service._utcnow",
            return_value=first_clock + timedelta(hours=2, minutes=1),
        ):
            second_claim = _claim_candidate(post_id, video_id, target_id)
        self.assertIsNotNone(second_claim)
        second_owner = second_claim[2]
        self.assertNotEqual(first_owner, second_owner)

        _release_claim(post_id, target_id, first_owner)

        current = self.db.query(AppSetting).filter_by(key=f"{_CLAIM_PREFIX}{post_id}:{target_id}").first()
        self.assertIsNotNone(current)
        self.assertEqual(current.value, second_owner)
        _release_claim(post_id, target_id, second_owner)

    def test_active_dispatch_claim_is_renewed_before_it_can_be_reclaimed(self):
        post = RawPost(
            title="Renewed active claim",
            original_text="An active dispatch must retain its lease.",
            status="ready",
            workflow_status="approved",
        )
        target = PublishTarget(
            platform="youtube",
            name="Isolated renewal target",
            target_id="isolated-renewal-target",
            is_active=True,
        )
        self.db.add_all([post, target])
        self.db.flush()
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Ready renewal test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add(video)
        self.db.commit()
        post_id, video_id, target_id = post.id, video.id, target.id
        set_auto_publish_enabled(self.db, True)

        first_clock = datetime.now(timezone.utc).replace(tzinfo=None)
        with patch("app.services.auto_publish_service._utcnow", return_value=first_clock):
            active_claim = _claim_candidate(post_id, video_id, target_id)
        self.assertIsNotNone(active_claim)
        owner_value = active_claim[2]

        with patch(
            "app.services.auto_publish_service._utcnow",
            return_value=first_clock + timedelta(minutes=10),
        ):
            self.assertTrue(_renew_claim(post_id, target_id, owner_value))
        with patch(
            "app.services.auto_publish_service._utcnow",
            return_value=first_clock + timedelta(minutes=16),
        ):
            self.assertIsNone(_claim_candidate(post_id, video_id, target_id))
        with patch(
            "app.services.auto_publish_service._utcnow",
            return_value=first_clock + timedelta(minutes=26),
        ):
            replacement_claim = _claim_candidate(post_id, video_id, target_id)
        self.assertIsNotNone(replacement_claim)
        self.assertNotEqual(json.loads(owner_value)["token"], json.loads(replacement_claim[2])["token"])
        _release_claim(post_id, target_id, owner_value)
        current = self.db.query(AppSetting).filter_by(key=f"{_CLAIM_PREFIX}{post_id}:{target_id}").first()
        self.assertIsNotNone(current)
        self.assertEqual(current.value, replacement_claim[2])
        _release_claim(post_id, target_id, replacement_claim[2])

    def test_post_rejected_after_claim_is_not_dispatched(self):
        post = RawPost(
            title="Approval changed after claim",
            original_text="This post becomes ineligible before dispatch.",
            status="ready",
            workflow_status="approved",
        )
        target = PublishTarget(
            platform="youtube",
            name="Isolated revalidation target",
            target_id="isolated-revalidation-target",
            is_active=True,
        )
        self.db.add_all([post, target])
        self.db.flush()
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Ready revalidation video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add(video)
        self.db.commit()
        post_id, video_id, target_id = post.id, video.id, target.id
        set_auto_publish_enabled(self.db, True)

        def claim_then_reject(candidate_post_id, candidate_video_id, candidate_target_id):
            claim = _claim_candidate(candidate_post_id, candidate_video_id, candidate_target_id)
            with SessionLocal() as update_db:
                update_db.query(RawPost).filter_by(id=post_id).update(
                    {RawPost.workflow_status: "rejected"}
                )
                update_db.commit()
            return claim

        with patch.object(auto_publish_service, "_claim_candidate", side_effect=claim_then_reject):
            summary = asyncio.run(run_auto_publish_cycle())

        self.assertEqual(summary["claimed"], 0)
        self.assertEqual(summary["skipped"], 1)
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishLog).filter_by(raw_post_id=post_id).count(), 0)

    def test_dispatch_is_cancelled_if_claim_renewal_fails(self):
        post = RawPost(
            title="Claim ownership loss check",
            original_text="Dispatch must stop if its lease is lost.",
            status="ready",
            workflow_status="approved",
        )
        target = PublishTarget(
            platform="youtube",
            name="Isolated cancellation target",
            target_id="isolated-cancellation-target",
            is_active=True,
        )
        self.db.add_all([post, target])
        self.db.flush()
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Ready cancellation test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add(video)
        self.db.commit()
        set_auto_publish_enabled(self.db, True)
        dispatch_state = {"started": False, "cancelled": False, "calls": 0}

        async def stalled_dispatch(**_kwargs):
            dispatch_state["started"] = True
            dispatch_state["calls"] += 1
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                dispatch_state["cancelled"] = True
                raise

        with (
            patch.object(auto_publish_service, "_CLAIM_RENEW_INTERVAL_SECONDS", 0),
            patch.object(
                auto_publish_service,
                "_renew_claim",
                side_effect=RuntimeError("isolated renewal failure"),
            ),
            patch(
                "app.services.multi_platform_publisher.dispatch_video_to_targets",
                new=stalled_dispatch,
            ),
        ):
            summary = asyncio.run(run_auto_publish_cycle())

        self.assertTrue(dispatch_state["started"])
        self.assertTrue(dispatch_state["cancelled"])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["published"], 0)
        marker = self.db.query(AppSetting).filter_by(
            key=f"{_DISPATCH_MARKER_PREFIX}{post.id}:{target.id}"
        ).first()
        self.assertIsNotNone(marker)
        self.assertEqual(json.loads(marker.value)["state"], "indeterminate")

        retry_summary = asyncio.run(run_auto_publish_cycle())
        self.assertEqual(retry_summary["claimed"], 0)
        self.assertEqual(retry_summary["skipped"], 1)
        self.assertEqual(dispatch_state["calls"], 1)

    def test_definitive_missing_telegram_credentials_can_retry_after_configuration(self):
        post = RawPost(
            title="Definitive publisher configuration failure",
            original_text="Missing credentials must be safe to retry later.",
            status="ready",
            workflow_status="approved",
        )
        target = PublishTarget(
            platform="telegram",
            name="Isolated Telegram target without credentials",
            target_id="isolated-no-credentials-target",
            is_active=True,
        )
        self.db.add_all([post, target])
        self.db.flush()
        video = GeneratedVideo(
            raw_post_id=post.id,
            title="Ready retry test video",
            file_path="outputs/existing-ready-video.mp4",
            status="ready",
            mode="manual",
        )
        self.db.add(video)
        self.db.commit()
        post_id, target_id = post.id, target.id
        set_auto_publish_enabled(self.db, True)
        first_clock = datetime.now(timezone.utc).replace(tzinfo=None)

        with (
            patch("app.services.multi_platform_publisher.settings.TELEGRAM_BOT_TOKEN", ""),
            patch("app.services.auto_publish_service._utcnow", return_value=first_clock),
        ):
            first_result = asyncio.run(run_auto_publish_cycle())
        self.assertEqual(first_result["failed"], 1)
        self.assertIsNone(
            self.db.query(AppSetting).filter_by(
                key=f"{_DISPATCH_MARKER_PREFIX}{post_id}:{target_id}"
            ).first()
        )

        with (
            patch("app.services.multi_platform_publisher.settings.TELEGRAM_BOT_TOKEN", ""),
            patch(
                "app.services.auto_publish_service._utcnow",
                return_value=first_clock + timedelta(minutes=6),
            ),
        ):
            retry_result = asyncio.run(run_auto_publish_cycle())
        self.assertEqual(retry_result["claimed"], 1)
        self.assertEqual(retry_result["failed"], 1)
        self.assertEqual(
            self.db.query(PublishLog).filter_by(
                raw_post_id=post_id,
                publish_target_id=target_id,
                status="failed",
            ).count(),
            2,
        )

    def test_telegram_success_followed_by_log_failure_is_indeterminate(self):
        import aiogram

        post = RawPost(id=12001, title="Remote success before local log failure", original_text="Approved test content.")
        target = PublishTarget(
            id=12002,
            platform="telegram",
            name="Isolated Telegram destination",
            target_id="@isolated_test",
            access_token="encrypted-token",
            is_active=True,
        )
        fake_db = Mock()
        fake_db.commit.side_effect = [RuntimeError("isolated commit failure"), None]

        class AcceptedFakeBot:
            def __init__(self, token):
                self.token = token
                self.session = self

            async def send_video(self, **_kwargs):
                return SimpleNamespace(message_id=123)

            async def close(self):
                return None

        with (
            patch.object(aiogram, "Bot", AcceptedFakeBot),
            patch("app.services.multi_platform_publisher.decrypt_secret", return_value="test-token"),
        ):
            ok, message = asyncio.run(
                publish_video_to_telegram(
                    post,
                    target,
                    str(self.video_file),
                    script_data={"hook_title": "Isolated test"},
                    db=fake_db,
                )
            )

        self.assertFalse(ok)
        self.assertTrue(message.startswith("Lỗi kết nối Telegram:"), message)
        self.assertEqual(fake_db.commit.call_count, 2)


class TestAutoVideoClaims(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = IsolatedDatabaseHarness(seed=False)

    @classmethod
    def tearDownClass(cls):
        cls.harness.teardown()

    def setUp(self):
        from app.models import AppSetting
        self.db = self.harness.get_session()
        self.db.query(GeneratedVideo).delete()
        self.db.query(RawPost).delete()
        self.db.query(AppSetting).delete()
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_two_workers_claim_one_post_and_candidate_selection_skips_lease(self):
        older = RawPost(title="Claimed video candidate", original_text="News item", has_media=True, workflow_status="claimed", status="new")
        newer = RawPost(title="Next video candidate", original_text="Another news item", has_media=True, workflow_status="claimed", status="new")
        self.db.add_all([older, newer])
        self.db.commit()
        older_id, newer_id = older.id, newer.id
        set_auto_video_enabled(self.db, True)

        barrier = threading.Barrier(2)

        def try_claim():
            barrier.wait()
            return _claim_auto_video_post(older_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(pool.map(lambda _: try_claim(), range(2)))
        winners = [lease for lease in leases if lease is not None]
        self.assertEqual(len(winners), 1)

        self.db.expire_all()
        candidates = pick_auto_video_candidates(self.db, only_with_media=True, limit=10)
        self.assertIn(newer_id, candidates)
        self.assertNotIn(older_id, candidates)
        _release_auto_video_claim(older_id, winners[0])
        self.db.expire_all()
        self.assertIn(older_id, pick_auto_video_candidates(self.db, only_with_media=True, limit=10))

        set_auto_video_enabled(self.db, False)
        asyncio.run(run_auto_video_cycle())
        self.assertEqual(self.db.query(GeneratedVideo).count(), 0)

    def test_two_workers_share_one_global_render_slot(self):
        post = RawPost(
            title="Global render slot candidate",
            original_text="News item",
            has_media=True,
            workflow_status="claimed",
            status="new",
        )
        self.db.add(post)
        self.db.commit()
        set_auto_video_enabled(self.db, True)

        barrier = threading.Barrier(2)

        def try_claim():
            barrier.wait()
            return _claim_global_auto_video_render()

        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(pool.map(lambda _: try_claim(), range(2)))
        winners = [lease for lease in leases if lease is not None]
        self.assertEqual(len(winners), 1)

        _release_global_auto_video_render(winners[0])
        second_lease = _claim_global_auto_video_render()
        self.assertIsNotNone(second_lease)
        _release_global_auto_video_render(second_lease)


if __name__ == "__main__":
    unittest.main()
