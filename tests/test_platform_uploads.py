"""Real offline validation for publisher upload entry points; no network doubles."""
import asyncio
from pathlib import Path
import unittest
import tempfile
from concurrent.futures import ThreadPoolExecutor

from app.services.platform_uploads import parse_access_token, upload_video, get_upload_status

ROOT = Path(__file__).resolve().parents[1]


class CredentialParsingTests(unittest.TestCase):
    def test_plain_access_token_is_preserved(self):
        self.assertEqual(parse_access_token(" value "), ("value", {}))

    def test_oauth_json_extracts_token_without_losing_explicit_privacy(self):
        self.assertEqual(parse_access_token('{"access_token":"value","privacy_level":"SELF_ONLY","consent":true}'),
                         ("value", {"privacy_level": "SELF_ONLY", "consent": True}))

    def test_malformed_oauth_json_is_rejected_without_echoing_secret(self):
        for raw in ('{"access_token":"secret"', '["secret"]', '{"access_token":123}', '{}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as raised:
                parse_access_token(raw)
            self.assertNotIn("secret", str(raised.exception))

    def test_non_text_and_unsafe_header_credentials_fail_before_network(self):
        for raw in (123, {"access_token": "secret"}, "secret\nheader", "sëcret", '{"access_token":"secret\\rheader"}'):
            with self.subTest(value_type=type(raw).__name__):
                with self.assertRaises(ValueError) as raised:
                    parse_access_token(raw)
                self.assertNotIn("secret", str(raised.exception))

    def test_tiktok_chunk_boundaries_never_send_a_single_chunk_above_64mb(self):
        from app.services.platform_uploads import tiktok_upload_chunks
        for size in (1, 4 * 1024 * 1024, 64 * 1024 * 1024, 64 * 1024 * 1024 + 1,
                     128 * 1024 * 1024 - 1, 4 * 1024 * 1024 * 1024):
            with self.subTest(size=size):
                chunks = tiktok_upload_chunks(size)
                self.assertEqual(sum(count for _, count in chunks), size)
                self.assertEqual(chunks[0][0], 0)
                if size > 64 * 1024 * 1024:
                    self.assertGreater(len(chunks), 1)
                for index, (start, count) in enumerate(chunks):
                    if index:
                        self.assertEqual(start, chunks[index-1][0] + chunks[index-1][1])
                    if index != len(chunks)-1:
                        self.assertGreaterEqual(count, 5 * 1024 * 1024)
                        self.assertLessEqual(count, 64 * 1024 * 1024)
                    else:
                        self.assertLessEqual(count, 128 * 1024 * 1024)

    def test_tiktok_caption_does_not_exceed_utf16_limit_or_split_surrogate(self):
        from app.services.platform_uploads import _utf16_caption
        self.assertEqual(len(_utf16_caption("😀" * 2200).encode("utf-16-le")), 4400)
        self.assertEqual(_utf16_caption("a" * 2199 + "😀"), "a" * 2199)

    def test_tiktok_edited_caption_is_used_verbatim_without_appending_voiceover(self):
        from app.services.platform_uploads import _tiktok_caption
        self.assertEqual(_tiktok_caption("Original hook", "Original voiceover", {"title": "Edited caption #news"}), "Edited caption #news")

    def test_tiktok_edited_caption_rejects_blank_non_string_and_oversize_input(self):
        from app.services.platform_uploads import _tiktok_caption
        for value in ("", "  ", 123, "😀" * 1101):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ValueError):
                _tiktok_caption("Hook", "Voiceover", {"title": value})


class ProviderResultClassificationTests(unittest.TestCase):
    def test_status_lookup_failure_always_preserves_pending_publication_lock(self):
        from app.services.platform_uploads import _UploadFailure, _failure_result
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                result = _failure_result(_UploadFailure("Status lookup failed", indeterminate=uncertain), checking_status=True)
                self.assertEqual(result["status"], "processing")
                self.assertTrue(result["indeterminate"])
                self.assertFalse(result["ok"])

    def test_definitive_initial_upload_rejection_still_allows_safe_retry(self):
        from app.services.platform_uploads import _UploadFailure, _failure_result
        result = _failure_result(_UploadFailure("Provider rejected upload"), checking_status=False)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["indeterminate"])

    def test_youtube_accepted_resource_is_pending_until_processed(self):
        from app.services.platform_uploads import _youtube_upload_result
        for status in (None, "uploaded", "processing"):
            with self.subTest(status=status):
                resource = {"id": "video-resource-id", "status": {"uploadStatus": status}}
                result = _youtube_upload_result(resource)
                self.assertEqual(result["status"], "processing")
                self.assertFalse(result["ok"])
                self.assertTrue(result["indeterminate"])
                self.assertEqual(result["platform_post_id"], "video-resource-id")

    def test_youtube_only_explicit_processed_resource_reports_success(self):
        from app.services.platform_uploads import _youtube_upload_result
        result = _youtube_upload_result({"id": "video-resource-id", "status": {"uploadStatus": "processed"}})
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["ok"])

    def test_youtube_explicit_terminal_rejection_is_not_processing(self):
        from app.services.platform_uploads import _youtube_upload_result
        for status in ("rejected", "failed", "deleted"):
            with self.subTest(status=status):
                result = _youtube_upload_result({"id": "video-resource-id", "status": {"uploadStatus": status}})
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["indeterminate"])


class UploadPreflightTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.real_video = next((ROOT / "data" / "outputs").glob("*.mp4"), None)
        if cls.real_video is None:
            raise unittest.SkipTest("Requires an existing application-produced video, not a dummy file.")

    async def call_upload(self, platform, token="", target_id="account", **options):
        return await upload_video(platform, token, target_id, self.real_video, "Publication validation", "", options=options)

    async def test_missing_access_token_never_reports_published(self):
        for platform in ("youtube", "tiktok", "douyin", "zalo"):
            with self.subTest(platform=platform):
                result = await self.call_upload(platform)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "manual_ready")
                self.assertFalse(result.get("platform_post_id"))

    async def test_douyin_manual_destination_is_not_tiktok(self):
        result = await self.call_upload("douyin")
        self.assertIn("douyin.com", result["upload_url"])
        self.assertNotIn("tiktok", result["upload_url"])

    async def test_youtube_api_key_is_not_treated_as_upload_authorization(self):
        result = await self.call_upload("youtube", "AIza_not_an_oauth_token")
        self.assertEqual(result["status"], "manual_ready")
        self.assertFalse(result["ok"])

    async def test_tiktok_requires_explicit_privacy_selection(self):
        result = await self.call_upload("tiktok", "not-used", consent=True)
        self.assertEqual(result["status"], "manual_ready")
        self.assertIn("quyền riêng tư", result["message"])

    async def test_tiktok_requires_explicit_consent_before_network(self):
        result = await self.call_upload("tiktok", "not-used", privacy_level="SELF_ONLY")
        self.assertEqual(result["status"], "manual_ready")
        self.assertIn("đồng ý", result["message"])

    async def test_tiktok_rejects_unrecognized_privacy_without_network(self):
        result = await self.call_upload("tiktok", "not-used", consent=True, privacy_level="everybody")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["ok"])

    async def test_douyin_requires_account_and_explicit_consent(self):
        result = await self.call_upload("douyin", "not-used", target_id="", consent=True)
        self.assertEqual(result["status"], "failed")
        result = await self.call_upload("douyin", "not-used")
        self.assertEqual(result["status"], "manual_ready")

    async def test_douyin_token_cannot_override_selected_account(self):
        for open_id in ("different-account", 123, {}, " "):
            result = await self.call_upload("douyin", "not-used", target_id="selected-account", consent=True, open_id=open_id)
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result.get("indeterminate", False))

    async def test_youtube_unsafe_resumable_url_is_not_requested_or_exposed(self):
        from app.services.security_crypto import encrypt_secret
        state = encrypt_secret('{"platform":"youtube","stage":"upload_session","session_url":"https://127.0.0.1/private-must-not-leak","video_size":123}')
        result = await get_upload_status("youtube", "not-used", "", options={"resume_state": state})
        self.assertEqual(result["status"], "processing")
        self.assertTrue(result["indeterminate"])
        self.assertNotIn("private-must-not-leak", str(result))

    async def test_zalo_requires_thumbnail_before_upload(self):
        result = await self.call_upload("zalo", "not-used")
        self.assertEqual(result["status"], "manual_ready")
        self.assertIn("ảnh đại diện", result["message"])

    async def test_zalo_rejects_private_thumbnail_destination(self):
        result = await self.call_upload("zalo", "not-used", avatar_url="http://127.0.0.1/thumbnail.jpg")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["ok"])

    async def test_unknown_platform_and_missing_video_are_failures(self):
        result = await self.call_upload("unknown", "not-used")
        self.assertEqual(result["status"], "failed")
        result = await upload_video("youtube", "", "", ROOT / "__missing_video__.mp4", "Title", "")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["ok"])

    async def test_invalid_path_and_options_return_validation_failures(self):
        for video_path in (None, 123):
            result = await upload_video("youtube", "", "", video_path, "Title", "")
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result.get("indeterminate", False))
        for options in ([], "invalid", 123):
            result = await upload_video("youtube", "", "", self.real_video, "Title", "", options=options)
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result.get("indeterminate", False))

    async def test_persistent_oauth_consent_cannot_authorize_another_post(self):
        result = await self.call_upload("tiktok", '{"access_token":"not-used","privacy_level":"SELF_ONLY","consent":true}')
        self.assertEqual(result["status"], "manual_ready")
        self.assertFalse(result["ok"])

    async def test_non_string_privacy_is_rejected_without_network(self):
        for privacy in ([], {}, 123, True):
            with self.subTest(privacy=privacy):
                result = await self.call_upload("tiktok", "not-used", privacy_level=privacy, consent=True)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["ok"])

    async def test_pending_status_without_credentials_is_not_a_publication_success(self):
        for platform in ("youtube", "tiktok", "douyin", "zalo"):
            with self.subTest(platform=platform):
                result = await get_upload_status(platform, "", "")
                self.assertEqual(result["status"], "processing")
                self.assertFalse(result["ok"])

    async def test_pending_state_for_another_platform_does_not_reopen_upload_lock(self):
        from app.services.security_crypto import encrypt_secret
        state = encrypt_secret('{"platform":"zalo","stage":"article_processing","article_token":"must-not-leak"}')
        result = await get_upload_status("tiktok", "not-used", "", options={"resume_state": state})
        self.assertEqual(result["status"], "processing")
        self.assertTrue(result["indeterminate"])
        self.assertNotIn("must-not-leak", str(result))

    async def test_corrupted_pending_state_preserves_lock_without_echoing_it(self):
        result = await get_upload_status("tiktok", "not-used", "", options={"resume_state": "corrupt-must-not-leak"})
        self.assertEqual(result["status"], "processing")
        self.assertTrue(result["indeterminate"])
        self.assertNotIn("corrupt-must-not-leak", str(result))

    async def test_zalo_unknown_article_creation_never_reissues_create(self):
        import json
        import httpx
        from app.services.platform_uploads import _zalo_resume
        from app.services.security_crypto import decrypt_secret
        async with httpx.AsyncClient(trust_env=False) as client:
            result = await _zalo_resume(client, "", {"stage": "article_create_unknown"})
        self.assertEqual(result["status"], "processing")
        self.assertFalse(result["ok"])
        self.assertEqual(json.loads(decrypt_secret(result["resume_state"]))["stage"], "article_create_unknown")

    async def test_zalo_real_httpx_header_failure_retains_latest_article_stage(self):
        import json
        import httpx
        from app.services.platform_uploads import _zalo_resume
        from app.services.security_crypto import decrypt_secret
        # An invalid header exercises the real httpx request construction; no
        # network double or successful provider response is supplied.
        state = {"stage": "article_processing", "article_token": "must-not-leak"}
        async with httpx.AsyncClient(trust_env=False) as client:
            result = await _zalo_resume(client, "invalid-非ascii", state)
        self.assertEqual(result["status"], "processing")
        restored = json.loads(decrypt_secret(result["resume_state"]))
        self.assertEqual(restored["stage"], "article_processing")
        self.assertEqual(restored["article_token"], state["article_token"])
        self.assertNotIn(state["article_token"], str(result))


class UploadLockTests(unittest.TestCase):
    def test_success_committed_between_initial_check_and_claim_is_observed_after_claim(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from app.models import AppSetting, PublishLog
        from app.services.multi_platform_publisher import (
            _claim_upload_lock, _release_upload_lock, _previous_upload_result,
            _recheck_upload_after_claim,
        )
        with tempfile.TemporaryDirectory(prefix="publisher-race-", dir=ROOT / ".tmp_test") as directory:
            engine = create_engine("sqlite:///" + (Path(directory) / "race.db").as_posix(), connect_args={"timeout": 10})
            AppSetting.__table__.create(engine)
            PublishLog.__table__.create(engine)
            with Session(engine) as worker_a, Session(engine) as worker_b:
                self.assertIsNone(_previous_upload_result(worker_a, 123, 456))
                self.assertTrue(_claim_upload_lock(worker_b, 123, 456))
                worker_b.add(PublishLog(raw_post_id=123, publish_target_id=456, status="success", platform_post_id="confirmed-provider-resource"))
                worker_b.commit()
                _release_upload_lock(worker_b, 123, 456)
                self.assertTrue(_claim_upload_lock(worker_a, 123, 456))
                result = _recheck_upload_after_claim(worker_a, 123, 456)
                self.assertTrue(result["already_published"])
                self.assertEqual(result["platform_post_id"], "confirmed-provider-resource")
                self.assertFalse(worker_a.in_transaction())
            engine.dispose()

    def test_one_real_sqlite_claim_wins_and_release_allows_retry(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from app.models import AppSetting
        from app.services.multi_platform_publisher import _claim_upload_lock, _release_upload_lock
        with tempfile.TemporaryDirectory(prefix="publisher-lock-", dir=ROOT / ".tmp_test") as directory:
            engine = create_engine("sqlite:///" + (Path(directory) / "locks.db").as_posix(), connect_args={"timeout": 10})
            AppSetting.__table__.create(engine)
            def claim(_):
                with Session(engine) as db:
                    return _claim_upload_lock(db, 123, 456)
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(claim, range(12)))
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 11)
            with Session(engine) as db:
                self.assertEqual(db.query(AppSetting).count(), 1)
                _release_upload_lock(db, 123, 456)
                self.assertTrue(_claim_upload_lock(db, 123, 456))
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
