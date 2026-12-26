"""Verify full recovery of an actual populated lifecycle registry snapshot."""
import argparse
import json
import secrets
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services.full_backup import backup_full_now, restore_full_backup, snapshot_sqlite, sha256_file
from app.services.data_integrity import data_roots, database_summary, readonly_connection


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, required=True)
    args = parser.parse_args()
    evidence = Path("output/productivity-repair/backup").resolve() / datetime.now(timezone.utc).strftime("jobs-backup-%Y%m%d-%H%M%S-%f")
    work = evidence / "input"
    work.mkdir(parents=True)
    original = args.registry.resolve()
    snapshot_sqlite(original, work / "jobs.sqlite3")
    roots = [work, original.parent, *data_roots()]
    primary = Path(settings.DATABASE_URL.removeprefix("sqlite:///"))
    snapshot_sqlite(primary, work / "ak_news.db")
    with readonly_connection(work / "jobs.sqlite3") as conn:
        jobs = [dict(row) for row in conn.execute("SELECT * FROM jobs ORDER BY key")]
    assert jobs, "Actual populated registry required; do not create dummy rows"
    password = secrets.token_urlsafe(32)
    archive = backup_full_now(password, database_path=work / "ak_news.db", backup_dir=evidence / "archives", roots=roots)
    with zipfile.ZipFile(archive["path"]) as package:
        manifest = json.loads(package.read("manifest.json"))
        entry = next(item for item in manifest["files"] if item["path"] == "data/jobs.sqlite3")
        assert "nonce" in entry and "tag" in entry
        assert entry["sha256"] == sha256_file(work / "jobs.sqlite3")
    result = restore_full_backup(archive["path"], password, evidence / "restored")
    target = Path(result["directory"])
    assert sha256_file(work / "jobs.sqlite3") == sha256_file(target / "original" / "jobs.sqlite3")
    assert result["auxiliary_databases"]["data/jobs.sqlite3"] == database_summary(work / "jobs.sqlite3")
    with readonly_connection(target / "data" / "jobs.sqlite3") as conn:
        restored = [dict(row) for row in conn.execute("SELECT * FROM jobs ORDER BY key")]
    assert len(restored) == len(jobs)
    for before, after in zip(jobs, restored):
        for column in set(before) - {"status", "error", "owner_pid", "owner_birth", "lease_until", "cancel_requested", "output_path", "checkpoint"}:
            assert before[column] == after[column], (before["key"], column)
        assert all(after[column] is None for column in ("owner_pid", "owner_birth", "lease_until"))
        if before["status"] in {"queued", "pending", "processing", "running", "rendering", "cancel_requested"}:
            assert after["status"] == "interrupted" and "Bản khôi phục riêng" in after["error"]
        else:
            assert before["status"] == after["status"] and before["error"] == after["error"]
    report = {"actual_registry": str(original), "snapshot_rows": len(jobs), "encrypted_registry_entry": True,
              "original_registry_snapshot_sha256": entry["sha256"], "archive": archive["path"],
              "restored": result, "history_keys_and_metadata_retained": True, "external_calls": False}
    (evidence / "verification-result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"PASS actual jobs registry: {len(jobs)} rows; online snapshot+encrypted archive; all hashes/counts/integrity; original snapshot retained; restored owners detached; historical IDs/content/status retained")
    print("Evidence:", evidence)


if __name__ == "__main__":
    main()
