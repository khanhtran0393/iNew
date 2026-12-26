"""Portable full backups with authenticated manifests and isolated restore.

The SQLite snapshot and configuration/key entries are AES-256-GCM encrypted.
Media is checksummed. A password-derived HMAC authenticates the whole manifest.
Archive creation never prunes full backups or modifies primary application data.
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote, parse_qs, urlparse

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings, PROJECT_ROOT
from app.services.data_integrity import (database_summary, database_references, data_roots,
    resolve_reference, strings_in, readonly_connection, quote_identifier)

FORMAT = "inew-full-backup-v1"
CHUNK = 1024 * 1024
ITERATIONS = 600000
CONFIG_FILES = ("flow_config.json", "flow_accounts.json", "desktop.json")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _derive(password, salt):
    if not isinstance(password, str) or len(password) < 12:
        raise ValueError("Mật khẩu khôi phục cần ít nhất 12 ký tự. Hãy lưu ở nơi riêng để mở gói trên máy khác.")
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS).derive(password.encode("utf-8"))


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def snapshot_sqlite(source, target):
    with readonly_connection(source) as src, closing(sqlite3.connect(target, timeout=60)) as dest:
        src.backup(dest)
    if database_summary(target)["integrity"] != ["ok"]:
        raise ValueError("SQLite snapshot không đạt kiểm tra toàn vẹn; chưa tạo bản sao lưu.")


def _safe_name(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name or "\x00" in name:
        raise ValueError("Đường dẫn trong gói khôi phục không hợp lệ.")
    path = PurePosixPath(name)
    if path.is_absolute() or any(p in {"", ".", ".."} for p in name.split("/")):
        raise ValueError("Gói chứa đường dẫn vượt thư mục khôi phục.")
    # Windows strips trailing dots/spaces and reserves device basenames.
    for part in path.parts:
        if part.rstrip(" .") != part or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part):
            raise ValueError("Tên tệp trong gói không an toàn trên Windows.")
    return name


def _inventory(db_path, roots, additional_databases=()):
    files, refs, omissions = {}, [], []

    def add(path, origin):
        path = path.resolve()
        root_index = next((i for i, root in enumerate(roots) if path.is_relative_to(root)), None)
        if root_index is None or not path.is_file() or path.is_symlink():
            omissions.append({"reference": str(path), "reason": "outside_data_roots_or_not_regular"})
            return None
        relative = path.relative_to(roots[root_index]).as_posix()
        if root_index == 0:
            destination = "data/" + relative
        else:
            parts = PurePosixPath(relative).parts
            if len(parts) == 1:
                destination = f"data/media/_recovered_root_{root_index}/{relative}"
            elif parts[:2] == ("studio", "assets"):
                destination = f"data/studio/assets/_recovered_root_{root_index}/" + "/".join(parts[2:])
            else:
                destination = f"data/{parts[0]}/_recovered_root_{root_index}/" + "/".join(parts[1:])
        _safe_name(destination)
        files[str(path)] = {"source": path, "destination": destination, "origin": origin}
        return destination

    for root in roots:
        for folder in (root / "studio", root / "outputs" / "one_click"):
            if folder.is_dir():
                for path in sorted(folder.rglob("*")):
                    if path.is_file():
                        add(path, "studio_or_run")
        for filename in CONFIG_FILES:
            path = root / filename
            if root == roots[0] and path.is_file():
                add(path, "configuration")
    refs.extend(database_references(db_path))
    for additional in additional_databases:
        refs.extend(database_references(additional))
    # Studio canvas/projects and job JSON can reference media absent from DB.
    for item in list(files.values()):
        if item["source"].suffix.lower() == ".json" and item["origin"] != "configuration":
            try:
                for value in strings_in(json.loads(item["source"].read_text(encoding="utf-8"))):
                    from app.services.data_integrity import local_reference
                    if local_reference(value):
                        refs.append({"document": str(item["source"]), "reference": value})
            except (OSError, ValueError):
                omissions.append({"reference": str(item["source"]), "reason": "invalid_json_preserved_as_file"})
    mapping = {}
    for ref in refs:
        found = resolve_reference(ref["reference"], roots)
        if found:
            destination = add(found, "referenced_media")
            if destination:
                mapping[ref["reference"]] = destination
        else:
            omissions.append({**ref, "reason": "missing_or_outside_data_roots"})
    for original, item in files.items():
        mapping[original] = item["destination"]
    omissions.extend([
        {"reference": "remote media URLs", "reason": "not_downloaded; network resources remain remote"},
        {"reference": "browser profiles, cookies, sessions, logs, caches, old backups, verification snapshots, model binaries, external fonts/tools", "reason": "excluded; reauthenticate Flow and reinstall runtime/models as needed; verification copies are not production work"},
        {"reference": "active jobs and external publishing", "reason": "snapshot is not a transaction across filesystem/provider; stop active jobs for a stable full backup; restored instance starts no jobs here"},
    ])
    return list(files.values()), mapping, omissions


def _write_entry(archive, source, destination, key=None):
    descriptor = {"path": _safe_name(destination), "member": _safe_name(destination + (".encrypted" if key else "")), "sha256": None, "size_bytes": 0}
    digest = hashlib.sha256()
    encryptor = None
    if key:
        nonce = os.urandom(12)
        encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        encryptor.authenticate_additional_data(destination.encode("utf-8"))
        descriptor["nonce"] = base64.b64encode(nonce).decode("ascii")
    with archive.open(descriptor["member"], "w", force_zip64=True) as out:
        for block in iter(lambda: source.read(CHUNK), b""):
            digest.update(block)
            descriptor["size_bytes"] += len(block)
            out.write(encryptor.update(block) if encryptor else block)
        if encryptor:
            out.write(encryptor.finalize())
            descriptor["tag"] = base64.b64encode(encryptor.tag).decode("ascii")
    descriptor["sha256"] = digest.hexdigest()
    return descriptor


def backup_full_now(password, *, database_path=None, backup_dir=None, roots=None):
    salt = os.urandom(16)
    key = _derive(password, salt)
    if database_path is None and not settings.DATABASE_URL.startswith("sqlite:///"):
        raise ValueError("Full backup hiện hỗ trợ SQLite.")
    database_path = Path(database_path) if database_path else Path(settings.DATABASE_URL.removeprefix("sqlite:///"))
    roots = [Path(p).resolve() for p in roots] if roots is not None else data_roots()
    backup_dir = Path(backup_dir) if backup_dir else settings.backup_dir
    backup_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    name = f"inew_full_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.inew.zip"
    destination = backup_dir / name
    part = backup_dir / (name + ".part")
    try:
        with tempfile.TemporaryDirectory(prefix="inew-backup-") as temp:
            snapshot = Path(temp) / "ak_news.db"
            snapshot_sqlite(database_path, snapshot)
            auxiliary = {}
            jobs = roots[0] / "jobs.sqlite3"
            if jobs.is_file():
                jobs_snapshot = Path(temp) / "jobs.sqlite3"
                snapshot_sqlite(jobs, jobs_snapshot)
                auxiliary["data/jobs.sqlite3"] = jobs_snapshot
            files, mapping, omissions = _inventory(snapshot, roots, auxiliary.values())
            manifest = {"format": FORMAT, "created_at": now.isoformat(), "kdf": "PBKDF2-HMAC-SHA256",
                        "iterations": ITERATIONS, "salt": base64.b64encode(salt).decode("ascii"),
                        "database": database_summary(snapshot), "files": [], "path_mapping": mapping,
                        "auxiliary_databases": {name: database_summary(path) for name, path in auxiliary.items()},
                        "omissions": omissions, "source_roots": [str(r) for r in roots],
                        "consistency": "SQLite online snapshot; filesystem files captured individually, not atomically with active jobs"}
            with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
                with snapshot.open("rb") as stream:
                    manifest["files"].append(_write_entry(archive, stream, "data/ak_news.db", key))
                for aux_name, path in auxiliary.items():
                    with path.open("rb") as stream:
                        manifest["files"].append(_write_entry(archive, stream, aux_name, key))
                for item in files:
                    with item["source"].open("rb") as stream:
                        encrypted = key if item["origin"] == "configuration" else None
                        manifest["files"].append(_write_entry(archive, stream, item["destination"], encrypted))
                runtime = settings.model_dump(mode="json", exclude={"DATABASE_URL", "DATA_ROOT_PATH"})
                manifest["files"].append(_write_entry(archive, io.BytesIO(_canonical(runtime)), "protected/runtime-settings.json", key))
                manifest["files"].append(_write_entry(archive, io.BytesIO(settings.SECRET_KEY.encode("utf-8")), "data/.secret_key", key))
                manifest["authentication"] = hmac.new(key, _canonical(manifest), hashlib.sha256).hexdigest()
                archive.writestr("manifest.json", _canonical(manifest))
            part.replace(destination)
        return {"status": "created_with_omissions" if omissions else "created", "kind": "full", "filename": name,
                "path": str(destination), "created_at": now.isoformat(), "size_bytes": destination.stat().st_size,
                "sha256": sha256_file(destination), "files": len(manifest["files"]), "omissions": omissions,
                "auxiliary_databases": manifest["auxiliary_databases"],
                "restore_verified": False, "note": "Gói đã tạo; chỉ xác nhận khôi phục sau khi kiểm vào thư mục riêng. Mật khẩu không được lưu."}
    finally:
        part.unlink(missing_ok=True)


def _read_manifest(archive, password):
    members = archive.infolist()
    if len(members) > 200000 or sum(m.file_size for m in members) > 1024 ** 4:
        raise ValueError("Gói vượt giới hạn khôi phục (200.000 tệp / 1 TB).")
    names = set()
    for member in members:
        _safe_name(member.filename)
        name = member.filename.casefold()
        if name in names or stat.S_ISLNK(member.external_attr >> 16) or member.is_dir():
            raise ValueError("Gói chứa tên trùng, liên kết hoặc thư mục không hợp lệ.")
        names.add(name)
    info = archive.getinfo("manifest.json")
    if info.file_size > 32 * 1024 * 1024:
        raise ValueError("Danh mục gói quá lớn.")
    manifest = json.loads(archive.read(info))
    if manifest.get("format") != FORMAT or manifest.get("iterations") != ITERATIONS or manifest.get("kdf") != "PBKDF2-HMAC-SHA256":
        raise ValueError("Định dạng gói sao lưu không được hỗ trợ.")
    key = _derive(password, base64.b64decode(manifest["salt"], validate=True))
    authentication = manifest.pop("authentication", "")
    expected = hmac.new(key, _canonical(manifest), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(authentication, expected):
        raise ValueError("Mật khẩu không đúng hoặc danh mục gói đã bị thay đổi.")
    manifest["authentication"] = authentication
    expected_names, destinations = {"manifest.json"}, set()
    for item in manifest["files"]:
        name, destination = _safe_name(item["member"]), _safe_name(item["path"])
        if destination.casefold() in destinations or name.casefold() in expected_names:
            raise ValueError("Gói chứa đích khôi phục trùng nhau.")
        if not destination.startswith(("data/", "protected/")):
            raise ValueError("Đích khôi phục ngoài vùng dữ liệu.")
        destinations.add(destination.casefold())
        expected_names.add(name.casefold())
        if archive.getinfo(name).file_size != item["size_bytes"] or item["size_bytes"] < 0:
            raise ValueError("Kích thước tệp không khớp danh mục.")
    if expected_names != names or "data/ak_news.db" not in destinations or "data/.secret_key" not in destinations:
        raise ValueError("Danh mục không khớp nội dung gói sao lưu.")
    return manifest, key


def _extract_checked(archive, item, folder, key):
    target = folder / item["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    decryptor = None
    if "nonce" in item:
        decryptor = Cipher(algorithms.AES(key), modes.GCM(base64.b64decode(item["nonce"]), base64.b64decode(item["tag"]))).decryptor()
        decryptor.authenticate_additional_data(item["path"].encode("utf-8"))
    digest, size = hashlib.sha256(), 0
    with archive.open(item["member"]) as stream, target.open("xb") as out:
        for block in iter(lambda: stream.read(CHUNK), b""):
            plain = decryptor.update(block) if decryptor else block
            size += len(plain)
            digest.update(plain)
            out.write(plain)
        if decryptor:
            tail = decryptor.finalize()
            out.write(tail)
            digest.update(tail)
            size += len(tail)
    if size != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
        raise ValueError(f"Tệp khôi phục không khớp SHA256: {item['path']}")
    if "nonce" in item:
        target.chmod(0o600)


def _validate_secrets(db_path, secret):
    fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest()))
    checked, plaintext = 0, 0
    with readonly_connection(db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, column in (("ai_api_keys", "api_key"), ("publish_targets", "access_token")):
            if table not in tables:
                continue
            for row in conn.execute(f"SELECT {quote_identifier(column)} FROM {quote_identifier(table)} WHERE {quote_identifier(column)} IS NOT NULL"):
                value = row[0] or ""
                if value.startswith("gAAAA"):
                    try:
                        fernet.decrypt(value.encode("utf-8"))
                    except InvalidToken as exc:
                        raise ValueError("Khóa khôi phục không giải mã được cấu hình trong database.") from exc
                    checked += 1
                elif value:
                    plaintext += 1
    return {"encrypted_values_verified": checked, "legacy_plaintext_values": plaintext}


def _remap_value(value, mapping, target):
    if isinstance(value, dict):
        return {k: _remap_value(v, mapping, target) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap_value(v, mapping, target) for v in value]
    if not isinstance(value, str):
        return value
    if value.startswith(("/api/media/download?", "/media/download?")):
        raw = parse_qs(urlparse(value).query).get("path", [""])[0]
        destination = mapping.get(value) or mapping.get(raw)
        if destination:
            relative = PurePosixPath(destination).relative_to("data").as_posix()
            return value.split("?", 1)[0] + "?path=" + quote(relative)
    if value in mapping:
        if value.startswith(("/outputs/", "/voices/", "/raw_media/", "/studio/", "/lipsync/", "/final_outputs/", "/avatars/", "/edited_media/")):
            return "/media/download?path=" + quote(PurePosixPath(mapping[value]).relative_to("data").as_posix())
        return str(target / mapping[value])
    return value


def _remap_database(database_path, mapping, target):
    with closing(sqlite3.connect(database_path)) as conn, conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({quote_identifier(table)})")
                       if any(kind in r[2].upper() for kind in ("TEXT", "CHAR"))
                       and (r[1].endswith(("_path", "_file", "_json")) or r[1] == "checkpoint" or (table == "app_settings" and r[1] == "value"))]
            for column in columns:
                for rowid, value in conn.execute(f"SELECT rowid,{quote_identifier(column)} FROM {quote_identifier(table)} WHERE {quote_identifier(column)} IS NOT NULL").fetchall():
                    if not isinstance(value, str):
                        continue
                    try:
                        structured = json.loads(value) if value.lstrip().startswith(("{", "[")) else None
                    except ValueError:
                        structured = None
                    new = _remap_value(structured if structured is not None else value, mapping, target)
                    if new != (structured if structured is not None else value):
                        conn.execute(f"UPDATE {quote_identifier(table)} SET {quote_identifier(column)}=? WHERE rowid=?", (json.dumps(new, ensure_ascii=False) if structured is not None else new, rowid))


def _remap_restored(folder, target, manifest):
    mapping = manifest["path_mapping"]
    # Keep exact snapshots beside usable copies for audit/recovery evidence.
    original = folder / "original"
    original.mkdir()
    databases = ["data/ak_news.db", *manifest.get("auxiliary_databases", {})]
    for name in databases:
        shutil.copy2(folder / name, original / Path(name).name)
        _remap_database(folder / name, mapping, target)
    for item in manifest["files"]:
        if item["path"].endswith(".json") and item["path"].startswith("data/"):
            path = folder / item["path"]
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                new = _remap_value(value, mapping, target)
                if new != value:
                    path.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
            except (ValueError, OSError):
                continue


def _detach_restored_job_owners(folder):
    """The restored copy cannot own workers still running in the source app."""
    path = folder / "data" / "jobs.sqlite3"
    if not path.is_file():
        return {"active_jobs_marked_interrupted": 0, "original_owners_detached": 0}
    with closing(sqlite3.connect(path)) as conn, conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        required = {"status", "owner_pid", "owner_birth", "lease_until", "cancel_requested", "error"}
        if not required.issubset(columns):
            raise ValueError("Cấu trúc lịch sử tác vụ chưa hỗ trợ khôi phục an toàn.")
        active = "'queued','pending','processing','running','rendering','cancel_requested'"
        active_count = conn.execute(f"SELECT count(*) FROM jobs WHERE status IN ({active})").fetchone()[0]
        owners = conn.execute("SELECT count(*) FROM jobs WHERE owner_pid IS NOT NULL").fetchone()[0]
        conn.execute(f"UPDATE jobs SET error=COALESCE(error || char(10),'') || 'Bản khôi phục riêng: tiến trình nguồn không thuộc bản sao này; kiểm tra đầu ra rồi chủ động tiếp tục.', status='interrupted' WHERE status IN ({active})")
        conn.execute("UPDATE jobs SET owner_pid=NULL,owner_birth=NULL,lease_until=NULL,cancel_requested=0 WHERE owner_pid IS NOT NULL OR owner_birth IS NOT NULL OR lease_until IS NOT NULL OR cancel_requested!=0")
    return {"active_jobs_marked_interrupted": active_count, "original_owners_detached": owners,
            "note": "Chỉ bản khôi phục được đánh dấu gián đoạn và tách quyền sở hữu; lịch sử gốc nằm trong original/jobs.sqlite3. Không tự chạy lại tác vụ."}


def restore_full_backup(archive_path, password, target_directory=None):
    target = Path(target_directory).resolve() if target_directory else (settings.data_dir.parent / "iNew-restores" / uuid.uuid4().hex).resolve()
    protected_roots = data_roots() + [(PROJECT_ROOT / "source" / "data").resolve()]
    if target.exists() or any(target.is_relative_to(r) or r.is_relative_to(target) for r in protected_roots):
        raise ValueError("Chọn thư mục mới, riêng biệt và nằm ngoài dữ liệu chính. Không ghi đè thư mục đã có.")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".inew-restore-", dir=target.parent))
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            manifest, key = _read_manifest(archive, password)
            required = sum(item["size_bytes"] for item in manifest["files"])
            if shutil.disk_usage(staging).free < required * 2 + 128 * CHUNK:
                raise ValueError("Không đủ dung lượng để khôi phục và giữ snapshot gốc.")
            for item in manifest["files"]:
                _extract_checked(archive, item, staging, key)
        snapshot = staging / "data" / "ak_news.db"
        before = database_summary(snapshot)
        if before != manifest["database"] or before["integrity"] != ["ok"]:
            raise ValueError("Database khôi phục không khớp integrity/số bản ghi/liên kết của snapshot.")
        auxiliary_before = {}
        for name, expected in manifest.get("auxiliary_databases", {}).items():
            if name != "data/jobs.sqlite3":
                raise ValueError("Database phụ trong gói chưa được hỗ trợ.")
            observed = database_summary(staging / name)
            if observed != expected or observed["integrity"] != ["ok"]:
                raise ValueError("Lịch sử tác vụ khôi phục không khớp integrity/số bản ghi của snapshot.")
            auxiliary_before[name] = observed
        secret = (staging / "data" / ".secret_key").read_text(encoding="utf-8")
        crypto = _validate_secrets(snapshot, secret)
        _remap_restored(staging, target, manifest)
        after = database_summary(snapshot)
        if after != before:
            raise ValueError("Đối chiếu database sau chuyển đường dẫn không khớp.")
        job_recovery = _detach_restored_job_owners(staging)
        auxiliary_after = {name: database_summary(staging / name) for name in auxiliary_before}
        if auxiliary_after != auxiliary_before:
            raise ValueError("Lịch sử tác vụ bị thay đổi cấu trúc/số bản ghi khi khôi phục.")
        runtime = json.loads((staging / "protected" / "runtime-settings.json").read_text(encoding="utf-8"))
        # Stored as JSON-quoted dotenv values; never export these in logs/API responses.
        runtime.update({"DATA_ROOT_PATH": str(target / "data"), "DATABASE_URL": "sqlite:///" + (target / "data" / "ak_news.db").as_posix(), "ALLOW_LAN": False})
        (staging / ".env").write_text("\n".join(f"{k}={json.dumps(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), ensure_ascii=False)}" for k, v in runtime.items() if v is not None) + "\n", encoding="utf-8")
        (staging / ".env").chmod(0o600)
        report = {"status": "restored_with_omissions" if manifest["omissions"] or before["foreign_key_violations"] else "restored",
                  "restored_at": datetime.now(timezone.utc).isoformat(), "directory": str(target),
                  "verified_files": len(manifest["files"]), "hashes_verified_before_path_remapping": True,
                  "original_database_sha256": sha256_file(staging / "original" / "ak_news.db"),
                  "database": after, "auxiliary_databases": auxiliary_after, "job_recovery": job_recovery,
                  "original_job_database_sha256": sha256_file(staging / "original" / "jobs.sqlite3") if auxiliary_after else None,
                  "decryptability": crypto, "omissions": manifest["omissions"],
                  "note": "Đã khôi phục riêng và kiểm tệp/hash/database/giải mã. Snapshot gốc giữ trong original; chỉ bản khôi phục được chuyển đường dẫn. Chưa chạy app, provider hay đăng bài. Dùng .env của thư mục này cho lần mở bản khôi phục; cần đăng nhập lại Flow."}
        (staging / "restore-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (staging / "backup-manifest.json").write_bytes(_canonical(manifest))
        # rename is atomic and refuses an existing directory on Windows.
        if target.exists():
            raise ValueError("Thư mục đích vừa được tạo bởi thao tác khác; dừng để không ghi đè.")
        staging.rename(target)
        return report
    finally:
        if staging.exists():
            shutil.rmtree(staging)
