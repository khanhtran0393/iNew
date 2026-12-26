from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings
from app.services import job_registry


class TestBackendReservationRecovery(unittest.TestCase):
    def test_stale_unknown_legacy_one_click_is_interrupted_conservatively(self):
        with tempfile.TemporaryDirectory(prefix="inew_legacy_recovery_") as tmp:
            root = Path(tmp)
            previous_root = settings.DATA_ROOT_PATH
            settings.DATA_ROOT_PATH = root
            try:
                from app.services.job_registry import LEGACY_UNKNOWN_ONE_CLICK_TTL_SECONDS
                stale = job_registry.register("one_click", "legacydeadbeeflegacydeadbeeflegacy", 1, 21,
                                               title="Legacy stale", status="running")
                fresh = job_registry.register("one_click", "legacyfreshbeeflegacyfreshbeef12", 1, 22,
                                               title="Legacy fresh", status="running")
                other = job_registry.register("voice", "legacyvoicedead", 1, 23,
                                               title="Legacy voice", status="running")
                cutoff = __import__('time').time() - LEGACY_UNKNOWN_ONE_CLICK_TTL_SECONDS - 1
                db = __import__('sqlite3').connect(root / "jobs.sqlite3")
                try:
                    db.execute("UPDATE jobs SET updated_at=?, output_path=NULL WHERE key=?", (cutoff, stale))
                    db.execute("UPDATE jobs SET updated_at=?, output_path=NULL WHERE key=?", (__import__('time').time(), fresh))
                    db.execute("UPDATE jobs SET updated_at=?, output_path=NULL WHERE key=?", (cutoff, other))
                    db.commit()
                finally:
                    db.close()
                recovered = job_registry.recover_dead_owners()
                self.assertEqual(recovered, 1)
                self.assertEqual(job_registry.get(stale)["status"], "interrupted")
                self.assertEqual(job_registry.get(fresh)["status"], "running")
                self.assertEqual(job_registry.get(other)["status"], "running")
            finally:
                settings.DATA_ROOT_PATH = previous_root

    def test_process_crash_during_one_click_reservation_is_recovered(self):
        with tempfile.TemporaryDirectory(prefix="inew_reservation_gate_") as tmp:
            data_root = Path(tmp)
            code = (
                "from pathlib import Path; "
                "from app.config import settings; "
                "settings.DATA_ROOT_PATH = Path(r'" + str(data_root).replace("\\", "\\\\") + "'); "
                "from app.services import job_registry; "
                "job_registry.reserve_one_click('deadbeefdeadbeefdeadbeefdeadbeef', 7, 11)"
            )
            child = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True)
            self.assertEqual(child.returncode, 0, child.stderr)

            previous_root = settings.DATA_ROOT_PATH
            settings.DATA_ROOT_PATH = data_root
            try:
                key = job_registry.job_key("one_click", "deadbeefdeadbeefdeadbeefdeadbeef")
                before = job_registry.get(key)
                self.assertIsNotNone(before)
                self.assertIn(before["status"], {"queued", "running"})
                recovered = job_registry.recover_dead_owners()
                self.assertEqual(recovered, 1)
                after = job_registry.get(key)
                self.assertEqual(after["status"], "interrupted")
                self.assertIsNone(after["reservation_pid"])
            finally:
                settings.DATA_ROOT_PATH = previous_root

    def test_second_manifest_save_os_failure_closes_unstarted_reservation(self):
        with tempfile.TemporaryDirectory(prefix="inew_reservation_startup_failure_") as tmp:
            previous_root = settings.DATA_ROOT_PATH
            settings.DATA_ROOT_PATH = Path(tmp) / "data"
            try:
                from app.services.one_click_video import RunStore
                from app.web.routes.one_click import start_preparation
                store = RunStore(Path(tmp) / "runs")
                run = store.create(13, 9, {})
                manifest = store.folder(run["id"]) / "manifest.json"
                original = manifest.read_bytes()
                unavailable = Path(tmp) / "unavailable"
                unavailable.write_text("This is a real file, not a writable directory.", encoding="utf-8")
                store.root = unavailable
                with self.assertRaises(OSError):
                    start_preparation(store, run)
                row = job_registry.get(job_registry.job_key("one_click", run["id"]))
                self.assertEqual(row["status"], "failed")
                self.assertIsNone(row["reservation_pid"])
                self.assertEqual(manifest.read_bytes(), original)
            finally:
                settings.DATA_ROOT_PATH = previous_root

    def test_spawn_claim_conflict_closes_unstarted_coroutine_and_reservation(self):
        with tempfile.TemporaryDirectory(prefix="inew_reservation_spawn_failure_") as tmp:
            previous_root = settings.DATA_ROOT_PATH
            settings.DATA_ROOT_PATH = Path(tmp) / "data"
            try:
                from app.services.one_click_video import RunStore
                from app.web.routes.one_click import start_preparation
                store = RunStore(Path(tmp) / "runs")
                run = store.create(14, 10, {})
                key = job_registry.job_key("one_click", run["id"])
                job_registry.claim(key)
                # Real duplicate ownership rejects spawn before the coroutine
                # can run; no provider/API function is substituted.
                with self.assertRaises(job_registry.JobConflict):
                    start_preparation(store, run)
                row = job_registry.get(key)
                self.assertEqual(row["status"], "failed")
                self.assertIsNone(row["reservation_pid"])
            finally:
                settings.DATA_ROOT_PATH = previous_root

    def test_claim_clears_reservation_metadata(self):
        with tempfile.TemporaryDirectory(prefix="inew_reservation_claim_") as tmp:
            root = Path(tmp)
            previous_root = settings.DATA_ROOT_PATH
            settings.DATA_ROOT_PATH = root
            try:
                ref = "feedfacefeedfacefeedfacefeedface"
                key = job_registry.reserve_one_click(ref, 8, 12)
                row = job_registry.get(key)
                self.assertIsNotNone(row["reservation_pid"])
                listed = job_registry.list_jobs(8, privileged=True)
                self.assertTrue(listed["jobs"])
                self.assertNotIn("reservation_pid", listed["jobs"][0])
                self.assertNotIn("reservation_birth", listed["jobs"][0])
                self.assertNotIn("reservation_until", listed["jobs"][0])
                job_registry.claim(key)
                row = job_registry.get(key)
                self.assertEqual(row["status"], "running")
                self.assertIsNone(row["reservation_pid"])
                self.assertIsNotNone(row["owner_pid"])
            finally:
                settings.DATA_ROOT_PATH = previous_root


if __name__ == "__main__":
    unittest.main(verbosity=2)
