"""Deletion against real iNew HTTP routes, authentication, SQLite and local files."""
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import time
import unittest
from uuid import uuid4

import httpx


ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


class VideoLibraryDeletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = ROOT / ".tmp_test" / ("video-library-delete-" + uuid4().hex)
        cls.work.mkdir(parents=True)
        cls.database = cls.work / "library.db"
        cls.media_root = cls.work / "data"
        cls.username = "video_delete_admin_" + uuid4().hex[:10]
        cls.password = uuid4().hex
        cls.env = os.environ.copy()
        cls.env.update({"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                        "DATABASE_URL": "sqlite:///" + cls.database.as_posix(),
                        "DATA_ROOT_PATH": str(cls.media_root), "APP_ENV": "test",
                        "SECRET_KEY": uuid4().hex + uuid4().hex, "COOKIE_SECURE": "false",
                        "ADMIN_USERNAME": cls.username, "ADMIN_PASSWORD": cls.password})
        cls.run_python("from app.init_db import init_db; init_db()")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base_url = f"http://127.0.0.1:{port}"
        cls.log = (cls.work / "server.log").open("w", encoding="utf-8")
        cls.process = subprocess.Popen(
            [str(PYTHON), "-B", "-c", "from sqlalchemy import event; from app.database import engine; "
             "event.listen(engine, 'connect', lambda conn, record: conn.execute('PRAGMA foreign_keys=ON').close()); "
             "from app.main import app; import uvicorn; "
             f"uvicorn.run(app, host='127.0.0.1', port={port}, lifespan='off')"],
            cwd=cls.work, env=cls.env, stdout=cls.log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        cls.addClassCleanup(cls.stop_server)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                # This test intentionally disables lifespan to keep all
                # background workers away from its disposable database.
                # Probe process liveness instead of readiness, which is
                # expected to stay false when lifespan startup is disabled.
                if httpx.get(cls.base_url + "/health/live", timeout=1, trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if cls.process.poll() is not None:
                raise AssertionError((cls.work / "server.log").read_text(encoding="utf-8"))
            time.sleep(.2)
        else:
            raise AssertionError("Real application did not become ready")
        cls.admin = cls.login(cls.username, cls.password)
        cls.addClassCleanup(cls.admin.close)
        print("REAL_VIDEO_LIBRARY_SERVER=" + cls.base_url, flush=True)

    @classmethod
    def stop_server(cls):
        cls.process.terminate()
        cls.process.wait(timeout=15)
        cls.log.close()

    @classmethod
    def run_python(cls, code):
        result = subprocess.run([str(PYTHON), "-B", "-c", code], cwd=cls.work, env=cls.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=45)
        if result.returncode:
            raise AssertionError((result.stdout + result.stderr).replace(cls.password, "[test password]"))
        return result.stdout.strip()

    @classmethod
    def rows(cls, query, params=()):
        with closing(sqlite3.connect(cls.database)) as db:
            return db.execute(query, params).fetchall()

    @classmethod
    def login(cls, username, password):
        client = httpx.Client(base_url=cls.base_url, trust_env=False, timeout=30)
        response = client.post("/auth/login", data={"username": username, "password": password})
        if response.status_code != 303 or "inew_session" not in client.cookies:
            client.close()
            raise AssertionError("Real authentication failed: " + response.text[:250])
        return client

    def setUp(self):
        self.run_python("from app.database import SessionLocal; from app.models import GeneratedVideo, MediaItem, "
                        "RawPost, PublishLog, VoiceJob, LipsyncJob, AppSetting; db=SessionLocal(); "
                        "[db.query(model).delete(synchronize_session=False) for model in "
                        "(GeneratedVideo, MediaItem, PublishLog, VoiceJob, LipsyncJob, RawPost)]; "
                        "db.query(AppSetting).filter(AppSetting.key.like('%claim:%') | AppSetting.key.like('publish_upload_lock:%')).delete(synchronize_session=False); "
                        "db.commit(); db.close()")
        for manifest in (self.media_root / "outputs" / "one_click").glob("*/manifest.json"):
            manifest.unlink()

    def seed(self, code):
        return self.run_python("import json; from pathlib import Path; from app.config import settings; "
                               "from datetime import datetime,timedelta,timezone; "
                               "from app.database import SessionLocal; from app.models import GeneratedVideo, MediaItem, "
                               "RawPost, PublishLog, PublishTarget, VoiceJob, LipsyncJob, AppSetting; db=SessionLocal(); " + code)

    def delete(self, tab="generated", ids=None, **extra):
        body = {"tab": tab, "confirm": True}
        body.update({"ids": ids} if ids is not None else {"delete_all": True})
        body.update(extra)
        return self.admin.post("/api/videos/delete", json=body)

    def test_selected_deletion_removes_owned_file_but_retains_post(self):
        self.seed("p=RawPost(id=9101,original_text='Preserve this news'); db.add(p); db.flush(); "
                  "f=settings.outputs_dir/'selected-delete.mp4'; f.write_bytes(b'owned deletion test file'); "
                  "db.add_all([GeneratedVideo(id=9101,raw_post_id=p.id,file_path=str(f)), "
                  "GeneratedVideo(id=9102,raw_post_id=p.id,file_path='outputs/missing.mp4')]); db.commit()")
        response = self.delete(ids=[9101])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 1)
        self.assertFalse((self.media_root / "outputs" / "selected-delete.mp4").exists())
        self.assertEqual(self.rows("SELECT id FROM generated_videos"), [(9102,)])
        self.assertEqual(self.rows("SELECT original_text FROM raw_posts WHERE id=9101"), [("Preserve this news",)])

    def test_delete_all_covers_every_page_and_only_selected_tab(self):
        self.seed("db.add(RawPost(id=9110,original_text='Keep news')); db.flush(); "
                  "db.add_all([GeneratedVideo(id=9110+i,raw_post_id=9110,file_path='') for i in range(72)]); "
                  "db.add_all([MediaItem(id=9110+i,raw_post_id=9110,file_path='pending',media_type='video') for i in range(67)]); db.commit()")
        response = self.delete()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 72)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM media_items"), [(67,)])
        response = self.delete(tab="source")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 67)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM raw_posts WHERE id=9110"), [(1,)])
        self.assertEqual(self.rows("SELECT has_media,media_count FROM raw_posts WHERE id=9110"), [(0, 0)])

    def test_confirmation_and_scope_validation_prevent_accidental_delete(self):
        self.seed("db.add(GeneratedVideo(id=9201,file_path='')); db.commit()")
        for body in ({"tab": "generated", "delete_all": True},
                     {"tab": "generated", "delete_all": True, "confirm": False},
                     {"tab": "generated", "ids": [], "confirm": True},
                     {"tab": "generated", "delete_all": True, "ids": [9201], "confirm": True},
                     {"tab": "generated", "ids": [-1], "confirm": True},
                     {"tab": "all", "delete_all": True, "confirm": True}):
            response = self.admin.post("/api/videos/delete", json=body)
            self.assertIn(response.status_code, (400, 422), response.text)
        self.assertEqual(self.rows("SELECT id FROM generated_videos"), [(9201,)])

    def test_anonymous_viewer_and_foreign_origin_are_denied(self):
        name = "video_delete_viewer_" + uuid4().hex[:8]
        self.seed("from app.models import User,Role; from app.init_db import hash_password; "
                  f"db.add(User(username={name!r},password_hash=hash_password({self.password!r}), "
                  "full_name='Video library viewer',role_id=db.query(Role).filter_by(slug='viewer').one().id)); db.commit()")
        with closing(self.login(name, self.password)) as viewer:
            response = viewer.post("/api/videos/delete", json={"tab": "generated", "delete_all": True, "confirm": True})
            self.assertEqual(response.status_code, 403, response.text)
        response = httpx.post(self.base_url + "/api/videos/delete", trust_env=False,
                              json={"tab": "generated", "delete_all": True, "confirm": True})
        self.assertEqual(response.status_code, 401, response.text)
        response = self.admin.post("/api/videos/delete", headers={"Origin": "https://unrelated.example"},
                                   json={"tab": "generated", "delete_all": True, "confirm": True})
        self.assertEqual(response.status_code, 403, response.text)

    def test_active_render_publication_and_one_click_jobs_are_skipped(self):
        self.seed("db.add_all([RawPost(id=9300+i) for i in range(6)]); db.flush(); "
                  "db.add_all([GeneratedVideo(id=9300+i,raw_post_id=9300+i,status='processing' if i==0 else 'ready') for i in range(6)]); "
                  "target=PublishTarget(platform='youtube',name='Deletion test',target_id='unused'); db.add(target); db.flush(); "
                  "db.add(PublishLog(raw_post_id=9301,publish_target_id=target.id,status='uploading')); "
                  "db.add(AppSetting(key='auto_publish_claim:9302:1',value=json.dumps({'claimed_at':datetime.now(timezone.utc).isoformat()}))); "
                  "db.add(LipsyncJob(raw_post_id=9303,source_media_path='pending',status='queued')); "
                  "db.add(AppSetting(key='publish_upload_lock:9304:1',value='active')); "
                  "db.commit(); f=settings.outputs_dir/'one_click'/'deletion-test'/'manifest.json'; f.parent.mkdir(parents=True,exist_ok=True); "
                  "f.write_text(json.dumps({'post_id':9305,'status':'rendering'}))")
        response = self.delete()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 0)
        self.assertEqual(response.json()["skipped"], 6)
        self.assertEqual(len(self.rows("SELECT id FROM generated_videos")), 6)

    def test_shared_media_file_is_retained_until_last_reference_is_deleted(self):
        self.seed("db.add(RawPost(id=9400)); db.flush(); f=settings.outputs_dir/'shared-delete.mp4'; f.write_bytes(b'shared real file'); "
                  "db.add_all([GeneratedVideo(id=9400,raw_post_id=9400,file_path=str(f)), "
                  "MediaItem(id=9400,raw_post_id=9400,media_type='video',file_path='outputs/shared-delete.mp4')]); db.commit()")
        response = self.delete(ids=[9400])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue((self.media_root / "outputs" / "shared-delete.mp4").exists())
        self.assertEqual(response.json()["files_retained"], 1)
        response = self.delete(tab="source", ids=[9400])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((self.media_root / "outputs" / "shared-delete.mp4").exists())

    def test_external_file_and_saved_editor_input_are_retained(self):
        external = self.work / "external-video.mp4"
        external.write_bytes(b'external file must not be removed')
        self.seed(f"f=settings.outputs_dir/'saved-editor-input.mp4'; f.write_bytes(b'saved editor media'); "
                  f"db.add_all([GeneratedVideo(id=9501,file_path={str(external)!r}),GeneratedVideo(id=9502,file_path=str(f))]); db.commit(); "
                  "project=settings.data_dir/'studio'/'projects'/'delete-test.json'; project.parent.mkdir(parents=True,exist_ok=True); "
                  "from urllib.parse import quote; "
                  "project.write_text(json.dumps({'objects':[{'type':'image','src':'/media/download?path='+quote(str(f),safe='')}]}))")
        response = self.delete()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 2)
        self.assertTrue(external.exists())
        self.assertTrue((self.media_root / "outputs" / "saved-editor-input.mp4").exists())

    def test_fresh_claims_protect_work_but_expired_or_malformed_claims_do_not_block_deletion(self):
        self.seed("db.add_all([RawPost(id=9700+i) for i in range(8)]); db.flush(); "
                  "db.add_all([GeneratedVideo(id=9700+i,raw_post_id=9700+i,status='ready') for i in range(8)]); "
                  "now=datetime.now(timezone.utc); "
                  "claims=[('auto_publish_claim:9700:1',json.dumps({'claimed_at':now.isoformat()})), "
                  "('auto_publish_claim:9701:1',json.dumps({'claimed_at':(now-timedelta(minutes=20)).isoformat()})), "
                  "('auto_publish_claim:9702:1','malformed'), "
                  "('auto_video_claim:9703',json.dumps({'claimed_at':(now-timedelta(hours=1)).isoformat()})), "
                  "('auto_video_claim:9704',json.dumps({'claimed_at':(now-timedelta(hours=7)).isoformat()})), "
                  "('video_library_render_claim:9705:token',json.dumps({'claimed_at':now.isoformat()})), "
                  "('video_library_render_claim:9706:token',json.dumps({'claimed_at':(now-timedelta(hours=7)).isoformat()})), "
                  "('auto_publish_claim:9707:1',now.replace(tzinfo=None).isoformat())]; "
                  "db.add_all([AppSetting(key=k,value=v) for k,v in claims]); db.commit()")
        response = self.delete()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 4, response.text)
        self.assertEqual(response.json()["skipped_ids"], [9700, 9703, 9705, 9707], response.text)

    def test_standalone_render_input_claim_preserves_borrowed_media(self):
        self.seed("from datetime import datetime, timezone; "
                  "p=RawPost(id=9801,original_text='Borrowed studio input'); db.add(p); db.flush(); "
                  "f=settings.outputs_dir/'standalone-render-input.mp4'; f.write_bytes(b'active renderer input'); "
                  "db.add(GeneratedVideo(id=9801,raw_post_id=p.id,file_path=str(f))); "
                  "db.add(AppSetting(key='video_library_render_claim:0:independent', "
                  "value=json.dumps({'claimed_at':datetime.now(timezone.utc).isoformat(),'paths':[str(f.resolve())]}))); db.commit()")
        response = self.delete(ids=[9801])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['deleted'], 0)
        self.assertEqual(response.json()['skipped_ids'], [9801])
        self.assertEqual((self.media_root / 'outputs' / 'standalone-render-input.mp4').read_bytes(), b'active renderer input')
        self.seed("db.query(AppSetting).filter(AppSetting.key=='video_library_render_claim:0:independent').delete(); db.commit()")
        response = self.delete(ids=[9801])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['deleted'], 1)
        self.assertFalse((self.media_root / 'outputs' / 'standalone-render-input.mp4').exists())

    def test_database_failure_preserves_records_and_staged_file(self):
        self.seed("f=settings.outputs_dir/'rollback-delete.mp4'; f.write_bytes(b'preserved on rollback'); "
                  "db.add(GeneratedVideo(id=9601,file_path=str(f))); db.commit()")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TRIGGER reject_video_delete BEFORE DELETE ON generated_videos WHEN OLD.id=9601 BEGIN SELECT RAISE(ABORT, 'real deletion constraint'); END")
        try:
            response = self.delete(ids=[9601])
            self.assertEqual(response.status_code, 500, response.text)
            self.assertFalse(response.json().get("success", False))
            self.assertEqual(self.rows("SELECT id FROM generated_videos WHERE id=9601"), [(9601,)])
            self.assertEqual((self.media_root / "outputs" / "rollback-delete.mp4").read_bytes(), b"preserved on rollback")
        finally:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DROP TRIGGER reject_video_delete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
