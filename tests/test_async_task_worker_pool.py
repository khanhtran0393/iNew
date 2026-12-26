import asyncio
import inspect
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import tasks


class AsyncTaskWorkerPoolTests(unittest.TestCase):
    def setUp(self):
        tasks.close_sync_worker_loop(timeout=5)
        self.original_limit = tasks.SYNC_WORKER_LIMIT
        self.original_queue_limit = tasks.SYNC_WORKER_QUEUE_LIMIT
        tasks.SYNC_WORKER_LIMIT = 1
        tasks.SYNC_WORKER_QUEUE_LIMIT = 1
        with tasks._guard:
            self.assertEqual(tasks._admitted_tasks, 0)

    def tearDown(self):
        try:
            asyncio.run(tasks.shutdown_tasks(timeout=3))
            tasks.close_sync_worker_loop(timeout=5)
        finally:
            tasks.SYNC_WORKER_LIMIT = self.original_limit
            tasks.SYNC_WORKER_QUEUE_LIMIT = self.original_queue_limit

    def test_async_jobs_share_bounded_admission_and_truthful_queued_state(self):
        from app.services import job_registry

        started = threading.Event()
        release = threading.Event()
        later_started = threading.Event()

        async def occupying_job():
            started.set()
            await asyncio.to_thread(release.wait, 5)
            return "released"

        async def queued_job():
            later_started.set()
            return "started"

        async def exercise():
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "jobs.sqlite3"
                registry_path = str(path.resolve())
                with patch.object(job_registry, "_schema_path", return_value=path):
                    with job_registry._SCHEMA_LOCK:
                        job_registry._SCHEMA_READY.discard(registry_path)
                    first_key = job_registry.register("voice", "async-first", status="queued")
                    second_key = job_registry.register("voice", "async-second", status="queued")
                    rejected_key = job_registry.register("voice", "async-rejected", status="queued")

                    first = tasks.spawn(occupying_job(), job_key=first_key)
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    second = tasks.spawn(queued_job(), job_key=second_key)
                    await asyncio.sleep(0)
                    self.assertEqual(job_registry.get(first_key)["status"], "running")
                    self.assertEqual(job_registry.get(second_key)["status"], "queued")
                    self.assertFalse(later_started.is_set())

                    never_started_coro = queued_job()
                    with self.assertRaisesRegex(RuntimeError, "tác vụ nền đã đầy"):
                        tasks.spawn(never_started_coro, job_key=rejected_key)
                    self.assertEqual(inspect.getcoroutinestate(never_started_coro), inspect.CORO_CLOSED)
                    rejected = job_registry.get(rejected_key)
                    self.assertEqual(rejected["status"], "queued")
                    self.assertIsNone(rejected["owner_pid"], "rejected work must not claim registry ownership")

                    preclaimed_key = job_registry.register("one_click", "async-preclaimed", status="failed")
                    job_registry.claim(preclaimed_key, resume=True)
                    preclaimed_coro = queued_job()
                    with self.assertRaisesRegex(RuntimeError, "tác vụ nền đã đầy"):
                        tasks.spawn(preclaimed_coro, job_key=preclaimed_key, claimed=True)
                    self.assertEqual(inspect.getcoroutinestate(preclaimed_coro), inspect.CORO_CLOSED)
                    preclaimed = job_registry.get(preclaimed_key)
                    self.assertEqual(preclaimed["status"], "interrupted")
                    self.assertIsNone(preclaimed["owner_pid"], "rejected pre-claim must release its owner")

                    self.assertEqual(job_registry.request_cancel(second_key)["status"], "cancel_requested")
                    second.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await second
                    deadline = time.monotonic() + 2
                    while tasks._admitted_tasks != 1 and time.monotonic() < deadline:
                        await asyncio.sleep(.01)
                    self.assertEqual(job_registry.get(second_key)["status"], "cancelled")
                    self.assertEqual(tasks._admitted_tasks, 1)

                    third = tasks.spawn(queued_job())
                    release.set()
                    self.assertEqual(await first, "released")
                    self.assertEqual(await third, "started")
                    self.assertTrue(later_started.is_set())

        try:
            asyncio.run(exercise())
        finally:
            release.set()

    def test_async_and_sync_route_jobs_share_one_worker_slot(self):
        from app.services import job_registry

        first_started = asyncio.Event()
        sync_started = threading.Event()
        release = asyncio.Event()
        active = 0
        peak = 0
        guard = threading.Lock()

        async def enter():
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)

        async def leave():
            nonlocal active
            with guard:
                active -= 1

        async def asgi_job():
            await enter()
            first_started.set()
            try:
                await release.wait()
                return "asgi-finished"
            finally:
                await leave()

        async def sync_route_job(key):
            await enter()
            sync_started.set()
            try:
                await asyncio.sleep(.02)
                job_registry.observe(key, status="done")
                return "sync-finished"
            finally:
                await leave()

        async def exercise():
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "jobs.sqlite3"
                registry_path = str(path.resolve())
                with patch.object(job_registry, "_schema_path", return_value=path):
                    with job_registry._SCHEMA_LOCK:
                        job_registry._SCHEMA_READY.discard(registry_path)
                    sync_key = job_registry.register("voice", "mixed-sync", status="queued")
                    asgi_handle = tasks.spawn(asgi_job())
                    await first_started.wait()
                    sync_handle = await asyncio.to_thread(
                        tasks.spawn, sync_route_job(sync_key), job_key=sync_key
                    )
                    await asyncio.sleep(.05)
                    self.assertFalse(sync_started.is_set())
                    self.assertEqual(job_registry.get(sync_key)["status"], "queued")

                    release.set()
                    self.assertEqual(await asgi_handle, "asgi-finished")
                    self.assertEqual(await asyncio.to_thread(sync_handle.result, 3), "sync-finished")
                    self.assertEqual(peak, 1, "both event-loop lanes must share the one-worker cap")
                    self.assertEqual(job_registry.get(sync_key)["status"], "done")

        asyncio.run(exercise())

    def test_async_shutdown_cancels_waiting_jobs_and_releases_capacity(self):
        started = asyncio.Event()
        never_started = asyncio.Event()
        block = asyncio.Event()

        async def occupying_job():
            started.set()
            await block.wait()

        async def queued_job():
            never_started.set()

        async def exercise():
            first = tasks.spawn(occupying_job())
            await started.wait()
            second = tasks.spawn(queued_job())
            await asyncio.sleep(0)

            remaining = await tasks.shutdown_tasks(timeout=2)

            self.assertEqual(remaining, 0)
            self.assertFalse(never_started.is_set())
            with self.assertRaises(asyncio.CancelledError):
                await first
            with self.assertRaises(asyncio.CancelledError):
                await second
            self.assertEqual(tasks._admitted_tasks, 0)

            resumed = tasks.spawn(asyncio.sleep(0, result="capacity-released"))
            self.assertEqual(await resumed, "capacity-released")
            self.assertEqual(tasks._admitted_tasks, 0)

        asyncio.run(exercise())

    def test_cancel_before_wrapper_starts_closes_work_and_releases_claim(self):
        from app.services import job_registry

        async def work():
            raise AssertionError("cancelled work must never start")

        async def exercise():
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "jobs.sqlite3"
                registry_path = str(path.resolve())
                with patch.object(job_registry, "_schema_path", return_value=path):
                    with job_registry._SCHEMA_LOCK:
                        job_registry._SCHEMA_READY.discard(registry_path)
                    key = job_registry.register("voice", "cancel-before-start", status="queued")
                    coro = work()
                    task = tasks.spawn(coro, job_key=key)
                    self.assertEqual(job_registry.request_cancel(key)["status"], "cancel_requested")
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    deadline = time.monotonic() + 2
                    while tasks._admitted_tasks and time.monotonic() < deadline:
                        await asyncio.sleep(.01)
                    self.assertEqual(inspect.getcoroutinestate(coro), inspect.CORO_CLOSED)
                    self.assertEqual(job_registry.get(key)["status"], "cancelled")
                    self.assertEqual(tasks._admitted_tasks, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
