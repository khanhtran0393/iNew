import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models import OutboxNotification
from app.services import outbox_dispatcher
from tests.test_harness import IsolatedDatabaseHarness


class OutboxClaimingTests(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        outbox_dispatcher._RETRY_SCHEDULE.clear()

    def tearDown(self):
        outbox_dispatcher._RETRY_SCHEDULE.clear()
        self.harness.teardown()

    def add_notification(self):
        with self.harness.session_scope() as db:
            row = OutboxNotification(
                target_chat_id=123456789,
                text="one test notification",
                status="pending",
                retry_count=0,
                created_at=datetime.now(timezone.utc),
            )
            db.add(row)
            db.flush()
            return row.id

    def test_concurrent_dispatchers_claim_and_send_a_notification_once(self):
        self.add_notification()
        calls = []

        async def slow_send(**kwargs):
            calls.append(kwargs)
            await asyncio.sleep(0.05)
            return True

        async def dispatch_both():
            return await asyncio.gather(
                outbox_dispatcher.dispatch_pending_outbox(),
                outbox_dispatcher.dispatch_pending_outbox(),
            )

        with patch("app.services.outbox_dispatcher.send_telegram_message", side_effect=slow_send):
            sent_counts = asyncio.run(dispatch_both())

        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(sent_counts), 1)

    def test_retry_backoff_survives_a_dispatcher_restart(self):
        notification_id = self.add_notification()
        calls = []

        async def fail_send(**kwargs):
            calls.append(kwargs)
            return False

        async def dispatch_twice_with_lost_process_cache():
            first = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            outbox_dispatcher._RETRY_SCHEDULE.clear()
            second = await outbox_dispatcher.dispatch_pending_outbox(check_backoff=True)
            return first, second

        with patch("app.services.outbox_dispatcher.send_telegram_message", side_effect=fail_send):
            sent_counts = asyncio.run(dispatch_twice_with_lost_process_cache())

        self.assertEqual(sent_counts, (0, 0))
        self.assertEqual(len(calls), 1)
        with self.harness.session_scope() as db:
            row = db.get(OutboxNotification, notification_id)
            self.assertEqual(row.status, "failed")
            self.assertEqual(row.retry_count, 1)
            self.assertGreater(
                row.next_attempt_at,
                datetime.now(timezone.utc).replace(tzinfo=None),
            )

    def test_expired_send_lease_recovers_after_worker_exit(self):
        current = datetime.now(timezone.utc).replace(tzinfo=None)
        with self.harness.session_scope() as db:
            expired = OutboxNotification(
                target_chat_id=123456789,
                text="recover expired lease",
                status="sending",
                retry_count=0,
                claimed_at=current - timedelta(seconds=outbox_dispatcher.CLAIM_TIMEOUT_SECONDS + 1),
                created_at=current,
            )
            active = OutboxNotification(
                target_chat_id=123456789,
                text="keep active lease",
                status="sending",
                retry_count=0,
                claimed_at=current,
                created_at=current,
            )
            db.add_all([expired, active])
            db.flush()
            active_id = active.id

        calls = []

        async def capture_send(**kwargs):
            calls.append(kwargs)
            return True

        with patch("app.services.outbox_dispatcher.send_telegram_message", side_effect=capture_send):
            sent = asyncio.run(outbox_dispatcher.dispatch_pending_outbox(check_backoff=True))

        self.assertEqual(sent, 1)
        self.assertEqual(len(calls), 1)
        with self.harness.session_scope() as db:
            self.assertEqual(db.get(OutboxNotification, active_id).status, "sending")

    def test_repeated_worker_crashes_consume_retry_budget(self):
        notification_id = self.add_notification()
        calls = []

        async def worker_crash(**kwargs):
            calls.append(kwargs)
            raise asyncio.CancelledError()

        with patch("app.services.outbox_dispatcher.send_telegram_message", side_effect=worker_crash):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(outbox_dispatcher.dispatch_pending_outbox(max_retries=1))

            with self.harness.session_scope() as db:
                row = db.get(OutboxNotification, notification_id)
                row.claimed_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                    seconds=outbox_dispatcher.CLAIM_TIMEOUT_SECONDS + 1
                )

            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(outbox_dispatcher.dispatch_pending_outbox(max_retries=1))

            with self.harness.session_scope() as db:
                row = db.get(OutboxNotification, notification_id)
                self.assertEqual(row.retry_count, 1)
                self.assertEqual(row.status, "sending")
                row.claimed_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                    seconds=outbox_dispatcher.CLAIM_TIMEOUT_SECONDS + 1
                )

            self.assertEqual(
                asyncio.run(outbox_dispatcher.dispatch_pending_outbox(max_retries=1)),
                0,
            )

        self.assertEqual(len(calls), 2)
        with self.harness.session_scope() as db:
            row = db.get(OutboxNotification, notification_id)
            self.assertEqual(row.status, "failed")
            self.assertEqual(row.retry_count, 1)
            self.assertIsNone(row.claimed_at)


if __name__ == "__main__":
    unittest.main()
