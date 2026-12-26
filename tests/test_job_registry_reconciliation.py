import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


class TestJobRegistryReconciliation(unittest.TestCase):
    def test_rollback_of_preclaimed_retry_restores_resume_budget(self):
        from app.services import job_registry

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "jobs.sqlite3"
            registry_path = str(path.resolve())
            with patch.object(job_registry, "_schema_path", return_value=path):
                with job_registry._SCHEMA_LOCK:
                    job_registry._SCHEMA_READY.discard(registry_path)
                key = job_registry.register("one_click", "retry-budget", status="failed")
                before_claim = job_registry.get(key)
                job_registry.claim(key, resume=True)
                self.assertEqual(job_registry.get(key)["resume_count"], 1)

                self.assertTrue(job_registry.rollback_claim(key, before_claim))
                restored = job_registry.get(key)

        self.assertEqual(restored["status"], "failed")
        self.assertEqual(restored["resume_count"], 0)
        self.assertIsNone(restored["owner_pid"])

    def test_reconcile_once_runs_recovery_and_history_off_request_path(self):
        from app.services import tasks

        calls = []

        async def fake_to_thread(function, *args, **kwargs):
            calls.append((getattr(function, "__name__", "closure"), args))
            return function(*args, **kwargs)

        with patch.object(tasks.asyncio, "to_thread", new=fake_to_thread), \
             patch("app.services.job_registry.recover_dead_owners") as recover_dead, \
             patch("app.services.job_registry.recover_source_states") as recover_source, \
             patch("app.services.job_registry.history_sync_due", return_value=False):
            asyncio.run(tasks.reconcile_job_registry_once())

        recover_dead.assert_called_once_with()
        recover_source.assert_called_once_with()
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
