import asyncio
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import tasks


class SyncTaskWorkerPoolTests(unittest.TestCase):
    def test_sync_route_tasks_share_a_bounded_worker_loop(self):
        worker_threads = set()
        active = 0
        peak = 0
        guard = threading.Lock()

        async def task_body():
            nonlocal active, peak
            with guard:
                worker_threads.add(threading.get_ident())
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.03)
            with guard:
                active -= 1
            return "done"

        try:
            handles = [tasks.spawn(task_body()) for _ in range(8)]
            self.assertEqual([handle.result(timeout=5) for handle in handles], ["done"] * 8)
            self.assertEqual(len(worker_threads), 1)
            self.assertLessEqual(peak, tasks.SYNC_WORKER_LIMIT)
        finally:
            asyncio.run(tasks.shutdown_tasks(timeout=5))
            tasks.close_sync_worker_loop(timeout=5)

    def test_cancelled_job_waiting_for_worker_slot_reaches_terminal_state(self):
        from app.services import job_registry

        started = threading.Event()
        release = threading.Event()
        queued_started = threading.Event()

        async def occupying_job():
            started.set()
            await asyncio.to_thread(release.wait, 5)
            return "released"

        async def queued_job():
            queued_started.set()
            return "should not run"

        tasks.close_sync_worker_loop(timeout=5)
        original_limit = tasks.SYNC_WORKER_LIMIT
        tasks.SYNC_WORKER_LIMIT = 1
        try:
            with tempfile.TemporaryDirectory() as folder:
                registry_path = Path(folder) / "jobs.sqlite3"
                registry_key = str(registry_path.resolve())
                with patch.object(job_registry, "_schema_path", return_value=registry_path):
                    with job_registry._SCHEMA_LOCK:
                        job_registry._SCHEMA_READY.discard(registry_key)
                    key = job_registry.register("voice", "queued-cancel", user_id=7, status="queued")
                    first = tasks.spawn(occupying_job())
                    self.assertTrue(started.wait(2), "first worker did not occupy the only slot")
                    second = tasks.spawn(queued_job(), job_key=key)
                    deadline = time.monotonic() + 2
                    while job_registry.get(key)["status"] != "queued" and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(job_registry.get(key)["status"], "queued")

                    state = job_registry.request_cancel(key)
                    self.assertEqual(state["status"], "cancel_requested")
                    self.assertTrue(tasks.cancel_local(key))
                    with self.assertRaises(asyncio.CancelledError):
                        second.result(timeout=2)

                    deadline = time.monotonic() + 2
                    while job_registry.get(key)["status"] != "cancelled" and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(job_registry.get(key)["status"], "cancelled")
                    self.assertFalse(queued_started.is_set(), "cancelled queued work must not begin")
                    release.set()
                    self.assertEqual(first.result(timeout=5), "released")
        finally:
            release.set()
            asyncio.run(tasks.shutdown_tasks(timeout=5))
            tasks.close_sync_worker_loop(timeout=5)
            tasks.SYNC_WORKER_LIMIT = original_limit


if __name__ == "__main__":
    unittest.main()
