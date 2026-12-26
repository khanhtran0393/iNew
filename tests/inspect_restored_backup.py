"""Read restored work through the original app's DB, Studio and media APIs."""
import json
import sys
import os
from pathlib import Path

from app.config import Settings, settings, resolve_media_path


def main():
    folder = Path(sys.argv[1]).resolve()
    recovered = Settings(_env_file=folder / ".env")
    assert Path(recovered.DATABASE_URL.removeprefix("sqlite:///")).resolve() == folder / "data" / "ak_news.db"
    assert recovered.data_dir == folder / "data"
    assert recovered.SECRET_KEY == (recovered.data_dir / ".secret_key").read_text(encoding="utf-8")
    # This inspection runs in a separate process, never alters parent settings.
    for name in type(settings).model_fields:
        setattr(settings, name, getattr(recovered, name))
    from app.services import studio_store
    from app.services.data_integrity import database_references, resolve_reference, data_roots, readonly_connection
    from app.services.security_crypto import decrypt_secret
    from cryptography.fernet import Fernet
    from app.services.security_crypto import _get_fernet_key
    projects, templates = 0, 0
    for path in (settings.data_dir / "studio" / "projects").glob("*.json"):
        if path.stem.isdigit():
            assert studio_store.load_project(int(path.stem)) == json.loads(path.read_text(encoding="utf-8"))
            projects += 1
    for path in (settings.data_dir / "studio" / "templates").glob("*.json"):
        assert studio_store.get_template(path.stem) == json.loads(path.read_text(encoding="utf-8"))
        templates += 1
    media = 0
    for item in database_references(folder / "data" / "ak_news.db"):
        resolved = resolve_reference(item["reference"], [settings.data_dir.resolve()])
        if resolved and resolved.suffix.lower() not in {".json", ".txt", ".md"}:
            public = resolve_media_path(item["reference"], allow_legacy_root=False)
            assert public and public.is_relative_to(settings.data_dir.resolve()), item
            media += 1
    crypto = 0
    with readonly_connection(folder / "data" / "ak_news.db") as conn:
        for row in conn.execute("SELECT api_key FROM ai_api_keys"):
            if row[0] and row[0].startswith("gAAAA"):
                assert decrypt_secret(row[0]) == Fernet(_get_fernet_key()).decrypt(row[0].encode()).decode()
                crypto += 1
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.database import SessionLocal
    from app.models import User, Role
    from app.web.auth import create_session_token
    from app.web.routes import system_routes, settings_routes
    inspection_app = FastAPI()
    inspection_app.include_router(system_routes.router)
    inspection_app.include_router(settings_routes.router)
    with SessionLocal() as db:
        admin = db.query(User).join(Role).filter(Role.slug == "admin", User.is_active.is_(True)).first()
        assert admin
        token = create_session_token(admin.id, password_hash=admin.password_hash)
    with TestClient(inspection_app) as client:
        anonymous = client.get("/system/backups", follow_redirects=False)
        assert anonymous.status_code in {302, 303, 401, 403}, anonymous.status_code
        client.cookies.set("inew_session", token)
        status = client.get("/system/backups")
        assert status.status_code == 200, status.text
        integrity = client.get("/system/integrity?audio=true")
        assert integrity.status_code == 200 and integrity.json()["read_only"], integrity.text
        page = client.get("/settings/system")
        assert page.status_code == 200 and 'id="sao-luu"' in page.text and 'backupRestoreUpload' in page.text, page.text[:300]
        denied = client.post("/system/backups/create", json={"kind": "database_only"}, headers={"Origin": "https://other.example"})
        assert denied.status_code == 403, denied.text
        if len(sys.argv) > 2:
            archive_path = Path(sys.argv[2])
            password = os.environ.pop("INEW_RECOVERY_TEST_PASSWORD")
            listed_archive = settings.backup_dir / archive_path.name
            import shutil
            shutil.copy2(archive_path, listed_archive)
            checked = client.post("/system/backups/restore", json={"filename": listed_archive.name, "password": password})
            assert checked.status_code == 200 and checked.json()["report"]["hashes_verified_before_path_remapping"], checked.text
            with archive_path.open("rb") as uploaded:
                checked_upload = client.post("/system/backups/restore-upload", files={"archive": (archive_path.name, uploaded, "application/zip")}, data={"password": password})
            assert checked_upload.status_code == 200 and checked_upload.json()["report"]["hashes_verified_before_path_remapping"], checked_upload.text
            created = client.post("/system/backups/create", json={"kind": "database_only"})
            assert created.status_code == 200 and created.json()["result"]["kind"] == "database_only", created.text
            downloaded = client.get("/system/backups/download/" + listed_archive.name)
            assert downloaded.status_code == 200 and len(downloaded.content) == archive_path.stat().st_size
            assert not list(settings.backup_dir.glob("incoming_*.part"))
            print("PASS original authenticated HTTP: DB backup, archive download, saved-package restore and multipart upload restore; temporary upload cleaned")
    print(json.dumps({"restored_env_loads": True, "original_studio_projects_read": projects,
                      "original_studio_templates_read": templates, "original_media_api_resolves": media,
                      "original_decrypt_secret_verified": crypto, "original_settings_http": page.status_code,
                      "original_backup_status_http": status.status_code, "original_integrity_http": integrity.status_code,
                      "anonymous_denied": True, "cross_origin_write_denied": True, "providers_called": False}))


if __name__ == "__main__":
    main()
