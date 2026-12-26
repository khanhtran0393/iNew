"""Actual snapshot/media backup and isolated recovery verification; no providers.

Run: python -m tests.verify_backup_recovery --output output/productivity-repair/backup
All writes stay in the requested evidence directory; primary DB/assets are read.
"""
import argparse
import gzip
import json
import shutil
import sqlite3
import zipfile
import copy
import subprocess
import sys
import os
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services.backup_service import backup_sqlite_now
from app.services.full_backup import backup_full_now, restore_full_backup, snapshot_sqlite, sha256_file
from app.services.data_integrity import database_summary, build_integrity_report, data_roots, readonly_connection


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    evidence = Path(args.output).resolve() / datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S-%f")
    evidence.mkdir(parents=True, exist_ok=False)
    source = Path(settings.DATABASE_URL.removeprefix("sqlite:///")).resolve()
    snapshot = evidence / "source-snapshot.db"
    snapshot_sqlite(source, snapshot)
    print(f"Snapshot captured from original SQLite: {snapshot}", flush=True)
    gzip_info = backup_sqlite_now(database_path=snapshot, backup_dir=evidence / "archives")
    restored_gzip = evidence / "database-only.db"
    with gzip.open(gzip_info["latest_backup_path"], "rb") as stream, restored_gzip.open("wb") as out:
        shutil.copyfileobj(stream, out)
    assert sha256_file(snapshot) == sha256_file(restored_gzip)
    assert database_summary(snapshot) == database_summary(restored_gzip)
    print("PASS original backup_sqlite_now -> gzip -> DB bytes/counts/integrity/FK match", flush=True)

    # Ephemeral recovery password is deliberately never printed or persisted.
    import secrets
    password = secrets.token_urlsafe(32)
    original_report = build_integrity_report(snapshot, inspect_audio=True)
    (evidence / "integrity-before.json").write_text(json.dumps(original_report, indent=2, ensure_ascii=False), encoding="utf-8")
    full = backup_full_now(password, database_path=snapshot, backup_dir=evidence / "archives", roots=data_roots())
    print(f"Created actual full archive: {full['filename']} ({full['size_bytes']} bytes, {full['files']} entries)", flush=True)
    target = evidence / "restored"
    restored = restore_full_backup(full["path"], password, target)
    assert restored["database"] == database_summary(snapshot)
    assert restored["hashes_verified_before_path_remapping"]
    assert restored["decryptability"]["encrypted_values_verified"] > 0
    assert sha256_file(target / "original" / "ak_news.db") == sha256_file(snapshot)
    restored_report = build_integrity_report(target / "data" / "ak_news.db", root=target / "data", inspect_audio=True)
    (evidence / "integrity-restored.json").write_text(json.dumps(restored_report, indent=2, ensure_ascii=False), encoding="utf-8")
    # Remapping must preserve the historical problems, not invent clean data.
    assert restored_report["foreign_key_violations"] == original_report["foreign_key_violations"]
    assert len(restored_report["missing_references"]) == len(original_report["missing_references"]), (len(restored_report["missing_references"]), len(original_report["missing_references"]))
    assert [(a["voice_job_id"], a["status"]) for a in restored_report["audio"]] == [(a["voice_job_id"], a["status"]) for a in original_report["audio"]]
    print(f"PASS isolated full restore: {restored['verified_files']} entry hashes, counts/integrity/FK, {restored['decryptability']['encrypted_values_verified']} encrypted credentials decrypt", flush=True)
    print(f"Historical observations retained: FK={len(original_report['foreign_key_violations'])}, missing references={len(original_report['missing_references'])}, unavailable completed runs={sum(x['current_status']=='output_unavailable' for x in original_report['one_click_history'])}, audio needing review={sum(x['status']=='needs_audio_review' for x in original_report['audio'])}", flush=True)
    child_environment = os.environ.copy()
    child_environment["INEW_RECOVERY_TEST_PASSWORD"] = password
    inspection = subprocess.run([sys.executable, "-m", "tests.inspect_restored_backup", str(target), full["path"]], capture_output=True, text=True, encoding="utf-8", env=child_environment)
    (evidence / "restored-app-inspection.log").write_text(inspection.stdout + inspection.stderr, encoding="utf-8")
    assert inspection.returncode == 0, inspection.stdout + inspection.stderr
    print("PASS original app opens restored work: " + inspection.stdout.strip(), flush=True)

    rejected = []
    def rejects(name, archive, pwd, dest):
        try:
            restore_full_backup(archive, pwd, dest)
        except Exception as exc:
            if not dest.exists():
                rejected.append(name)
                print(f"PASS rejected {name}: {type(exc).__name__}", flush=True)
                return
            raise AssertionError(f"Failure leaked destination: {dest}") from exc
        raise AssertionError(f"Unsafe restore accepted: {name}")
    rejects("wrong-password", full["path"], secrets.token_urlsafe(32), evidence / "bad-password")
    try:
        restore_full_backup(full["path"], password, target)
    except ValueError:
        rejected.append("existing-target")
        print("PASS rejected existing-target without overwrite", flush=True)
    else:
        raise AssertionError("Existing destination accepted")
    try:
        restore_full_backup(full["path"], password, settings.data_dir / "unsafe-test-target")
    except ValueError:
        rejected.append("primary-tree")
        print("PASS rejected primary-tree target", flush=True)
    else:
        raise AssertionError("Primary tree destination accepted")
    with zipfile.ZipFile(full["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        media_member = next(item["member"] for item in manifest["files"] if "nonce" not in item and item["size_bytes"] > 0)
        # Corrupt actual payload bytes and add a traversal name containing real
        # archived bytes. These are negative tests, never simulated successes.
        for label in ("corrupted-media", "path-traversal"):
            altered = evidence / f"{label}.inew.zip"
            with zipfile.ZipFile(altered, "w", zipfile.ZIP_DEFLATED) as out:
                for item in archive.infolist():
                    payload = archive.read(item.filename)
                    if label == "corrupted-media" and item.filename == media_member:
                        payload = bytes([payload[0] ^ 1]) + payload[1:]
                    out.writestr(copy.copy(item), payload)
                if label == "path-traversal":
                    out.writestr("../escaped-file", archive.read(media_member))
            rejects(label, altered, password, evidence / ("bad-" + label))
    (evidence / "verification-result.json").write_text(json.dumps({"source_database": str(source), "snapshot_sha256": sha256_file(snapshot),
        "gzip": gzip_info, "full": full, "restore": restored, "negative_checks_rejected": rejected,
        "network_calls": False, "workers_started": False, "primary_data_modified": False}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Evidence: {evidence}", flush=True)


if __name__ == "__main__":
    main()
