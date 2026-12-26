import uuid
import unittest
from pathlib import Path

from sqlalchemy import create_engine, text

import app.init_db as init_db_module
from app.database import SessionLocal
from app.models import AppSetting, Role, SourceChannel, User


class PartialSchemaInitializationTests(unittest.TestCase):
    def test_partial_database_upgrade_seeds_missing_baseline_idempotently(self):
        scratch = Path(__file__).resolve().parents[1] / ".tmp_test"
        scratch.mkdir(exist_ok=True)
        database_path = scratch / f"partial-schema-{uuid.uuid4().hex}.sqlite3"
        engine = create_engine(
            f"sqlite:///{database_path.as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        original_init_engine = init_db_module.engine
        original_bind = SessionLocal.kw.get("bind")
        backup_dir = database_path.parent / "schema106-backups"
        prior_backups = set(backup_dir.glob("before-upgrade-*.sqlite3")) if backup_dir.exists() else set()
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE interrupted_migration_marker (id INTEGER PRIMARY KEY)"))
            SessionLocal.configure(bind=engine)
            init_db_module.engine = engine

            init_db_module.init_db()
            init_db_module.init_db()

            db = SessionLocal()
            try:
                self.assertIsNotNone(db.query(Role).filter_by(slug="admin").first())
                self.assertIsNotNone(db.query(User).filter_by(username="admin").first())
                self.assertIsNotNone(db.query(AppSetting).filter_by(key="setup_completed").first())
                self.assertGreaterEqual(db.query(SourceChannel).filter_by(source_type="rss").count(), 5)
                self.assertEqual(db.query(Role).count(), 5)
                self.assertEqual(
                    db.query(SourceChannel).filter_by(rss_url="https://vnexpress.net/rss/thoi-su.rss").count(),
                    1,
                )
            finally:
                db.close()
        finally:
            SessionLocal.configure(bind=original_bind)
            init_db_module.engine = original_init_engine
            engine.dispose()
            for suffix in ("", "-wal", "-shm"):
                Path(str(database_path) + suffix).unlink(missing_ok=True)
            if backup_dir.exists():
                for backup in set(backup_dir.glob("before-upgrade-*.sqlite3")) - prior_backups:
                    backup.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
