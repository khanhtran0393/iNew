#!/usr/bin/env python3
"""
Tier 2 E2E Tests: Boundary, Corner & Negative Rejection Cases (Features F1-F10).

Opaque-box, zero-mocking boundary verification across all 10 features.
Every test runs against isolated temp directories/DBs and ephemeral TCP ports (!= 8000).
"""
import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import ast
import concurrent.futures
import socket
import tempfile
import unittest
from pathlib import Path

import httpx

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent

for _p in (str(E2E_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from e2e_harness import (  # noqa: E402
    IsolatedServer,
    copy_sample_photos,
    find_forbidden_pyc,
    find_free_port,
    run_isolated_json,
    scan_cleanroom_symmetry,
)

RETIRED_DEFAULT_SECRET_KEY = "ak-news-super-secret-key-change-in-production-2026"


def _seed_post_in_db(
    db_path: Path,
    title: str,
    original_text: str,
    status: str = "new",
    workflow_status: str = "claimed",
) -> int:
    """Insert a RawPost into an isolated SQLite DB via ORM and return its id."""
    with tempfile.TemporaryDirectory(prefix="inew_t2_seed_") as td:
        res = run_isolated_json(
            snippet=(
                "import json\n"
                "from app.database import SessionLocal\n"
                "from app.models import RawPost\n"
                "db = SessionLocal()\n"
                "try:\n"
                f"    p = RawPost(title={title!r}, original_text={original_text!r}, "
                f"status={status!r}, workflow_status={workflow_status!r})\n"
                "    db.add(p)\n"
                "    db.commit()\n"
                "    db.refresh(p)\n"
                "    print(json.dumps({'id': p.id}))\n"
                "finally:\n"
                "    db.close()\n"
            ),
            temp_dir=Path(td),
            extra_env={"DATABASE_URL": f"sqlite:///{db_path.as_posix()}"},
        )
        return int(res["id"])


class TestF1CleanRoomHygieneBoundaries(unittest.TestCase):
    """F1: Clean-Room Symmetry & Hygiene Boundaries (6 tests)."""

    def test_f1_01_symmetry_checker_production_clean(self):
        report = scan_cleanroom_symmetry(REPO_ROOT / "app", REPO_ROOT / "source" / "app")
        self.assertGreaterEqual(report["total_checked"], 100)
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["extra"], [])
        self.assertEqual(report["mismatched"], [])

    def test_f1_02_symmetry_checker_detects_missing_extra_mismatch_in_temp(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_sym_") as td:
            root = Path(td)
            src = root / "app"
            mir = root / "source_app"
            src.mkdir()
            mir.mkdir()

            (src / "only_in_src.py").write_text("x = 1\n", encoding="utf-8")
            (mir / "only_in_mir.py").write_text("y = 2\n", encoding="utf-8")
            (src / "diverged.py").write_text("val = 'a'\n", encoding="utf-8")
            (mir / "diverged.py").write_text("val = 'b'\n", encoding="utf-8")
            (src / "identical.py").write_text("ok = True\n", encoding="utf-8")
            (mir / "identical.py").write_text("ok = True\n", encoding="utf-8")

            report = scan_cleanroom_symmetry(src, mir)
            self.assertEqual(report["missing"], ["only_in_src.py"])
            self.assertEqual(report["extra"], ["only_in_mir.py"])
            self.assertEqual(report["mismatched"], ["diverged.py"])
            self.assertEqual(report["total_checked"], 3)

    def test_f1_03_symmetry_checker_ignores_pycache_and_pyc(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_symcache_") as td:
            root = Path(td)
            src = root / "app"
            mir = root / "source_app"
            (src / "__pycache__").mkdir(parents=True)
            mir.mkdir(parents=True)

            (src / "mod.py").write_text("a = 1\n", encoding="utf-8")
            (mir / "mod.py").write_text("a = 1\n", encoding="utf-8")
            (src / "__pycache__" / "mod.cpython-313.pyc").write_text("stale", encoding="utf-8")
            (src / "loose.pyc").write_text("stale", encoding="utf-8")

            report = scan_cleanroom_symmetry(src, mir)
            self.assertEqual(report["missing"], [])
            self.assertEqual(report["extra"], [])
            self.assertEqual(report["mismatched"], [])
            self.assertEqual(report["total_checked"], 1)

    def test_f1_04_find_forbidden_pyc_detects_non_excluded_and_ignores_excluded(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_pyc_") as td:
            root = Path(td)
            (root / "app" / "sub").mkdir(parents=True)
            (root / ".venv" / "lib").mkdir(parents=True)
            (root / "_disasm").mkdir(parents=True)
            (root / "dist").mkdir(parents=True)
            (root / "vendor_pkg" / "__pycache__").mkdir(parents=True)
            (root / "__pycache__").mkdir()

            bad_pyc = root / "app" / "sub" / "bad.pyc"
            bad_pyc.write_text("pyc-placeholder", encoding="utf-8")
            root_pyc = root / "__pycache__" / "entry.cpython-313.pyc"
            root_pyc.write_text("pyc-placeholder", encoding="utf-8")
            (root / ".venv" / "lib" / "ignored1.pyc").write_text("ok", encoding="utf-8")
            (root / "_disasm" / "ignored2.pyc").write_text("ok", encoding="utf-8")
            (root / "dist" / "ignored3.pyc").write_text("ok", encoding="utf-8")
            (root / "vendor_pkg" / "__pycache__" / "ignored4.pyc").write_text("ok", encoding="utf-8")

            found = find_forbidden_pyc(root)
            self.assertEqual(found, sorted([bad_pyc.resolve(), root_pyc.resolve()]))

    def test_f1_05_router_mounting_does_not_swallow_errors(self):
        main_src = (REPO_ROOT / "app" / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(main_src, filename="app/main.py")

        try_nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.Try)
            and any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "_include_routes"
                for call in ast.walk(node)
            )
        ]
        self.assertTrue(
            try_nodes,
            "app/main.py must mount routers via _include_routes() with explicit error handling",
        )
        for handler in try_nodes[0].handlers:
            has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(handler))
            self.assertTrue(
                has_raise,
                "_include_routes() exception handler must re-raise rather than silently swallowing errors",
            )

        with tempfile.TemporaryDirectory(prefix="inew_t2_routes_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.main import app\n"
                    "schema = app.openapi()\n"
                    "print(json.dumps({'route_count': len(app.routes), 'openapi_paths': len(schema.get('paths', {}))}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertGreaterEqual(res["route_count"], 25)
            self.assertGreaterEqual(res["openapi_paths"], 60)

    def test_f1_06_outputs_dir_no_zero_byte_media_and_no_retired_secret_key(self):
        outputs_dir = REPO_ROOT / "data" / "outputs"
        zero_byte_media: list[str] = []
        if outputs_dir.is_dir():
            for p in outputs_dir.rglob("*"):
                if p.is_file() and p.suffix.lower() in (".mp4", ".mp3", ".png") and p.stat().st_size == 0:
                    zero_byte_media.append(str(p))
        self.assertEqual(zero_byte_media, [], f"Zero-byte media files found: {zero_byte_media[:10]}")

        env_file = REPO_ROOT / ".env"
        if env_file.is_file():
            env_text = env_file.read_text(encoding="utf-8", errors="replace")
            for line in env_text.splitlines():
                if line.strip().startswith("SECRET_KEY="):
                    self.assertNotIn(RETIRED_DEFAULT_SECRET_KEY, line)

        with tempfile.TemporaryDirectory(prefix="inew_t2_sec_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.config import settings\n"
                    "print(json.dumps({'sk': settings.SECRET_KEY, 'dsk': settings.DEFAULT_SECRET_KEY}))\n"
                ),
                temp_dir=Path(td),
                extra_env={"SECRET_KEY": None},
            )
            self.assertNotEqual(res["sk"], RETIRED_DEFAULT_SECRET_KEY)
            self.assertNotEqual(res["sk"], res["dsk"])
            self.assertGreaterEqual(len(res["sk"]), 32)


class TestF2ConfigAndMediaDownloadBoundaries(unittest.TestCase):
    """F2: Config, Data Root & /media/download Boundaries (6 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f2_01_media_download_rejects_unix_path_traversal(self):
        for endpoint in ("/media/download", "/api/media/download"):
            for payload in ("../../.env", "../../../.env", "%2e%2e/%2e%2e/.env"):
                resp = self.http.get(endpoint, params={"path": payload})
                self.assertIn(resp.status_code, (400, 403, 404), f"{endpoint}?path={payload} returned {resp.status_code}")
                self.assertNotEqual(resp.status_code, 200)
                self.assertNotIn("SECRET_KEY=", resp.text)

    def test_f2_02_media_download_rejects_windows_backslash_traversal(self):
        for endpoint in ("/media/download", "/api/media/download"):
            for payload in (r"..\.env", r"..\..\.env", r"outputs\..\..\.env"):
                resp = self.http.get(endpoint, params={"path": payload})
                self.assertIn(resp.status_code, (400, 403, 404), f"{endpoint}?path={payload} returned {resp.status_code}")
                self.assertNotEqual(resp.status_code, 200)
                self.assertNotIn("SECRET_KEY=", resp.text)

    def test_f2_03_media_download_nonexistent_file_returns_404(self):
        resp = self.http.get("/media/download", params={"path": "nonexistent_dir/missing_file.mp4"})
        self.assertEqual(resp.status_code, 404)

    def test_f2_04_media_download_empty_or_missing_path_rejected(self):
        resp_empty = self.http.get("/media/download", params={"path": ""})
        self.assertIn(resp_empty.status_code, (400, 403, 404, 422))

        resp_missing = self.http.get("/media/download")
        self.assertIn(resp_missing.status_code, (400, 403, 404, 422))

    def test_f2_05_source_quota_allows_boundary(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_quota_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.init_db import init_db\n"
                    "from app.database import SessionLocal\n"
                    "from app.models import SourceChannel\n"
                    "from app.services.media_storage import source_quota_allows\n"
                    "init_db()\n"
                    "db = SessionLocal()\n"
                    "try:\n"
                    "    ch = SourceChannel(title='Quota Test', source_type='rss', url='https://example.com/rss', quota_mb=10, used_mb=9.0)\n"
                    "    db.add(ch)\n"
                    "    db.commit()\n"
                    "    db.refresh(ch)\n"
                    "    allow_within = source_quota_allows(db, ch.id, incoming_bytes=512 * 1024)\n"
                    "    allow_exceed = source_quota_allows(db, ch.id, incoming_bytes=2 * 1024 * 1024)\n"
                    "    print(json.dumps({'allow_within': allow_within, 'allow_exceed': allow_exceed}))\n"
                    "finally:\n"
                    "    db.close()\n"
                ),
                temp_dir=Path(td),
            )
            self.assertTrue(res["allow_within"])
            self.assertFalse(res["allow_exceed"])

    def test_f2_06_is_local_media_path_rejects_remote_and_traversal(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_localp_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.config import settings\n"
                    "from app.services.media_storage import is_local_media_path\n"
                    "valid = str(settings.raw_media_dir / '1' / 'sample.jpg')\n"
                    "trav = str(settings.raw_media_dir / '..' / '..' / '.env')\n"
                    "print(json.dumps({\n"
                    "    'http': is_local_media_path('https://example.com/photo.jpg'),\n"
                    "    'empty': is_local_media_path(''),\n"
                    "    'trav': is_local_media_path(trav),\n"
                    "    'valid': is_local_media_path(valid),\n"
                    "}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertFalse(res["http"])
            self.assertFalse(res["empty"])
            self.assertFalse(res["trav"])
            self.assertTrue(res["valid"])


class TestF3WebAuthRbacBoundaries(unittest.TestCase):
    """F3: Web Routes, Auth & RBAC Boundaries (6 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.admin_http = cls.server.login_admin()

        # Mark setup completed via real endpoint
        cls.admin_http.post("/setup/finish")

        # Create a real viewer user via admin endpoint
        cls.viewer_user = "t2_viewer_user"
        cls.viewer_pass = "ViewerPass123!"
        resp_create = cls.admin_http.post(
            "/users/create",
            data={
                "username": cls.viewer_user,
                "password": cls.viewer_pass,
                "full_name": "Tier2 Viewer",
                "role_slug": "viewer",
            },
        )
        if resp_create.status_code not in (200, 302, 303):
            raise AssertionError(f"Failed to create viewer user: {resp_create.status_code}")

        cls.viewer_http = cls.server.login_admin(username=cls.viewer_user, password=cls.viewer_pass)
        cls.sample_post_id = _seed_post_in_db(
            cls.server.db_path,
            title="Tier 2 RBAC Post",
            original_text="Nội dung bài viết kiểm thử phân quyền Tier 2.",
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.viewer_http.close()
        finally:
            try:
                cls.admin_http.close()
            finally:
                cls.server.stop()

    def test_f3_01_unauthenticated_api_401_json_and_dashboard_303_redirect(self):
        with self.server.client(follow_redirects=False) as anon:
            api_resp = anon.post(
                "/api/voice/jobs",
                json={"text": "Tin tức kiểm thử phân quyền.", "voice_key": "edge:vi-VN-HoaiMyNeural"},
            )
            self.assertEqual(api_resp.status_code, 401)
            payload = api_resp.json()
            self.assertFalse(payload.get("ok"))

            api_job_resp = anon.get("/api/voice/jobs/1")
            self.assertEqual(api_job_resp.status_code, 401)
            self.assertFalse(api_job_resp.json().get("ok"))

            dash_resp = anon.get("/dashboard")
            self.assertEqual(dash_resp.status_code, 303)
            self.assertIn("/auth/login", dash_resp.headers.get("location", ""))

    def test_f3_02_login_wrong_password_and_empty_username_rejected(self):
        with self.server.client(follow_redirects=False) as client:
            bad_pw = client.post("/auth/login", data={"username": "admin", "password": "wrong_password_999"})
            self.assertNotIn("inew_session", client.cookies)
            self.assertNotIn("inew_session", bad_pw.cookies)
            self.assertNotEqual(bad_pw.status_code, 303)

            empty_user = client.post("/auth/login", data={"username": "", "password": ""})
            self.assertNotIn("inew_session", client.cookies)
            self.assertNotIn("inew_session", empty_user.cookies)
            self.assertNotEqual(empty_user.status_code, 303)

    def test_f3_03_nonexistent_post_and_fetch_article_return_404(self):
        r_page = self.admin_http.get("/posts/99999999", headers={"Accept": "application/json"})
        self.assertEqual(r_page.status_code, 404)

        r_fetch = self.admin_http.post("/api/posts/99999999/fetch-article")
        self.assertEqual(r_fetch.status_code, 404)

    def test_f3_04_post_status_invalid_status_rejected(self):
        resp = self.admin_http.post(
            f"/posts/{self.sample_post_id}/status",
            data={"status": "nonexistent_invalid_workflow_status"},
            headers={"Accept": "application/json"},
        )
        self.assertIn(resp.status_code, (400, 422))

    def test_f3_05_post_status_viewer_role_rejected(self):
        resp = self.viewer_http.post(
            f"/posts/{self.sample_post_id}/status",
            data={"status": "editing"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_f3_06_setup_admin_after_completed_and_non_admin_routes_403(self):
        with self.server.client(follow_redirects=False) as anon:
            r_setup = anon.post(
                "/setup/admin",
                data={
                    "full_name": "Rogue Admin",
                    "username": "rogue_admin",
                    "password": "Password123!",
                    "password2": "Password123!",
                },
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r_setup.status_code, 403)
            self.assertIn("Setup already completed", r_setup.text)

        r_diag = self.viewer_http.get("/support/diagnostics.zip", headers={"Accept": "application/json"})
        self.assertEqual(r_diag.status_code, 403)

        r_user_create = self.viewer_http.post(
            "/users/create",
            data={"username": "u_unauth", "password": "Password123!", "role_slug": "editor"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_user_create.status_code, 403)


class TestF4IngestionMediaDedupBoundaries(unittest.TestCase):
    """F4: Ingestion, Media Fetcher & Deduplication Boundaries (5 tests)."""

    def test_f4_01_is_public_http_url_blocks_ssrf_targets(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_ssrf_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.services.media_fetcher import is_public_http_url\n"
                    "targets = [\n"
                    "    'http://127.0.0.1:8000/',\n"
                    "    'http://169.254.169.254/latest/meta-data/',\n"
                    "    'http://localhost/',\n"
                    "    'http://[::1]:8000/',\n"
                    "    'http://10.0.0.1/secret',\n"
                    "    'file:///etc/passwd',\n"
                    "    'ftp://example.com/image.jpg',\n"
                    "    '',\n"
                    "]\n"
                    "results = {u: is_public_http_url(u) for u in targets}\n"
                    "valid = is_public_http_url('https://vnexpress.net/rss/thoi-su.rss')\n"
                    "print(json.dumps({'blocked': results, 'valid': valid}))\n"
                ),
                temp_dir=Path(td),
            )
            for u, allowed in res["blocked"].items():
                self.assertFalse(allowed, f"SSRF URL should be blocked: {u!r}")
            self.assertTrue(res["valid"])

    def test_f4_02_verify_image_integrity_rejects_html_and_plain_text(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_imgint_") as td:
            root = Path(td)
            html_jpg = root / "error_page.jpg"
            txt_jpg = root / "plain_text.jpg"
            html_jpg.write_text("<!DOCTYPE html><html><body>404 Not Found</body></html>", encoding="utf-8")
            txt_jpg.write_text("plain text payload that is not a JPEG image", encoding="utf-8")
            real_photo = copy_sample_photos(root / "real", count=1)[0]

            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from pathlib import Path\n"
                    "from app.services.media_storage import verify_image_integrity\n"
                    "print(json.dumps({\n"
                    f"    'html': verify_image_integrity(Path({str(html_jpg)!r})),\n"
                    f"    'txt': verify_image_integrity(Path({str(txt_jpg)!r})),\n"
                    f"    'real': verify_image_integrity(Path({str(real_photo)!r})),\n"
                    "}))\n"
                ),
                temp_dir=root,
            )
            self.assertFalse(res["html"])
            self.assertFalse(res["txt"])
            self.assertTrue(res["real"])

    def test_f4_03_download_media_file_invalid_404_url_leaves_no_zero_byte_file(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_dl404_") as td:
            root = Path(td)
            out_404 = root / "missing_404.mp4"
            out_ssrf = root / "ssrf_bad.jpg"
            res = run_isolated_json(
                snippet=(
                    "import asyncio, json\n"
                    "from pathlib import Path\n"
                    "from app.services.media_fetcher import download_media_file\n"
                    "async def main():\n"
                    f"    ok1 = await download_media_file('https://vnexpress.net/nonexistent-e2e-boundary-404-999999.mp4', {str(out_404)!r})\n"
                    f"    ok2 = await download_media_file('http://127.0.0.1:8000/health/live', {str(out_ssrf)!r})\n"
                    "    print(json.dumps({\n"
                    "        'ok1': ok1,\n"
                    f"        'exists1': Path({str(out_404)!r}).exists(),\n"
                    "        'ok2': ok2,\n"
                    f"        'exists2': Path({str(out_ssrf)!r}).exists(),\n"
                    "    }))\n"
                    "asyncio.run(main())\n"
                ),
                temp_dir=root,
                timeout=45,
            )
            self.assertFalse(res["ok1"])
            self.assertFalse(res["exists1"])
            self.assertFalse(res["ok2"])
            self.assertFalse(res["exists2"])

    def test_f4_04_extract_article_details_empty_and_minimal_html(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_art_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.services.article_fetcher import extract_article_details\n"
                    "d_empty = extract_article_details('', url='https://vnexpress.net/empty')\n"
                    "d_min = extract_article_details('<html><head><title>Short</title></head><body><p>Hi</p></body></html>', url='https://vnexpress.net/min')\n"
                    "print(json.dumps({'empty': d_empty, 'min': d_min}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertIsInstance(res["empty"], dict)
            self.assertEqual(res["empty"].get("text"), "")
            self.assertIsInstance(res["min"], dict)
            self.assertEqual(res["min"].get("text"), "")

    def test_f4_05_check_deduplication_empty_and_whitespace_only(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_dedup_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.init_db import init_db\n"
                    "from app.services.deduplication import check_deduplication, normalize_post_text, compute_text_hash\n"
                    "init_db()\n"
                    "r_empty = check_deduplication('')\n"
                    "r_ws = check_deduplication('   \\n\\t   ')\n"
                    "print(json.dumps({\n"
                    "    'empty_dup': bool(r_empty.is_duplicate),\n"
                    "    'empty_id': r_empty.original_post_id,\n"
                    "    'ws_dup': bool(r_ws.is_duplicate),\n"
                    "    'ws_id': r_ws.original_post_id,\n"
                    "    'norm_ws': normalize_post_text('   \\n\\t  '),\n"
                    "    'hash_len': len(compute_text_hash('')),\n"
                    "}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertFalse(res["empty_dup"])
            self.assertIsNone(res["empty_id"])
            self.assertFalse(res["ws_dup"])
            self.assertIsNone(res["ws_id"])
            self.assertEqual(res["norm_ws"], "")
            self.assertEqual(res["hash_len"], 64)


class TestF5AiMediaBoundaries(unittest.TestCase):
    """F5: AI Media Analysis Boundaries (5 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f5_01_post_ai_media_invalid_post_and_missing_path_structured_error(self):
        resp = self.http.post(
            "/api/ai-media",
            json={"post_id": 99999999, "action": "image_describe", "media_path": "nonexistent/missing.jpg"},
            timeout=120.0,
        )
        self.assertNotEqual(resp.status_code, 500)
        self.assertIn(resp.status_code, (200, 400, 404, 422))
        data = resp.json()
        self.assertIsInstance(data, dict)
        if resp.status_code == 200:
            self.assertFalse(data.get("ok"), f"Invalid post_id/media_path should not report ok=True: {data}")

    def test_f5_02_get_ai_media_nonexistent_job_id_rejected(self):
        resp = self.http.get("/api/ai-media/jobs/nonexistent-job-id-99999")
        self.assertNotEqual(resp.status_code, 500)
        if resp.status_code == 200:
            data = resp.json()
            self.assertFalse(data.get("ok"), f"Nonexistent job_id must not return ok=True: {data}")
        else:
            self.assertIn(resp.status_code, (400, 404))

    def test_f5_03_clean_srt_empty_and_malformed(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_srt_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.services import ai_media\n"
                    "def _run_srt(val):\n"
                    "    try:\n"
                    "        return {'ok': True, 'val': ai_media.clean_srt(val), 'err': None}\n"
                    "    except ai_media.MediaAIError as exc:\n"
                    "        return {'ok': False, 'val': None, 'err': str(exc)}\n"
                    "r_empty = _run_srt('')\n"
                    "r_bad = _run_srt('malformed garbage without timestamps\\njust plain text')\n"
                    "r_valid = _run_srt('```srt\\n1\\n00:00:00.000 --> 00:00:02.500\\nXin chào\\n```')\n"
                    "print(json.dumps({'empty': r_empty, 'bad': r_bad, 'valid': r_valid}))\n"
                ),
                temp_dir=Path(td),
            )
            # Empty and malformed SRT must either return empty string or raise explicit MediaAIError (never crash)
            self.assertTrue(
                res["empty"]["err"] is not None or res["empty"]["val"] == "",
                f"Unexpected clean_srt('') result: {res['empty']}",
            )
            self.assertTrue(
                res["bad"]["err"] is not None or isinstance(res["bad"]["val"], str),
                f"Unexpected clean_srt(malformed) result: {res['bad']}",
            )
            self.assertTrue(res["valid"]["ok"])
            self.assertIn("00:00:00,000 --> 00:00:02,500", res["valid"]["val"])

    def test_f5_04_chunks_empty_and_tiny_max_chars(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_chunks_") as td:
            root = Path(td)
            empty_file = root / "empty.bin"
            small_file = root / "hello.bin"
            empty_file.write_bytes(b"")
            small_file.write_bytes(b"Hello")
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from pathlib import Path\n"
                    "from app.services import ai_media\n"
                    f"c_empty = [c.hex() for c in ai_media.chunks(Path({str(empty_file)!r}), 100)]\n"
                    f"c_tiny = [c.decode('utf-8') for c in ai_media.chunks(Path({str(small_file)!r}), 1)]\n"
                    "print(json.dumps({'empty': c_empty, 'tiny': c_tiny}))\n"
                ),
                temp_dir=root,
            )
            self.assertEqual(res["empty"], [])
            self.assertEqual(res["tiny"], ["H", "e", "l", "l", "o"])

    def test_f5_05_prepare_image_nonexistent_path_errors_explicitly(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_prepimg_") as td:
            root = Path(td)
            missing_img = root / "does_not_exist.jpg"
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.services import ai_media\n"
                    "raised = None\n"
                    "ret = None\n"
                    "try:\n"
                    f"    ret = ai_media.prepare_image({str(missing_img)!r})\n"
                    "except Exception as exc:\n"
                    "    raised = type(exc).__name__\n"
                    "print(json.dumps({'raised': raised, 'ret_is_none': ret is None}))\n"
                ),
                temp_dir=root,
            )
            self.assertTrue(res["raised"] is not None or res["ret_is_none"])


class TestF6AiCopilotLlmBoundaries(unittest.TestCase):
    """F6: AI Copilot & LLM Provider Boundaries (5 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()
        cls.empty_post_id = _seed_post_in_db(
            cls.server.db_path,
            title="",
            original_text="   ",
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f6_01_api_ai_action_empty_text_or_unknown_action_rejected(self):
        r_empty = self.http.post("/api/ai/action", json={"action": "summarize", "text": ""})
        self.assertNotEqual(r_empty.status_code, 500)
        if r_empty.status_code == 200:
            self.assertFalse(r_empty.json().get("ok"), f"Empty text should be rejected: {r_empty.json()}")
        else:
            self.assertIn(r_empty.status_code, (400, 422))

        r_unknown = self.http.post(
            "/api/ai/action",
            json={"action": "unknown_invalid_action_xyz", "text": "Bản tin thời sự kiểm thử."},
        )
        self.assertNotEqual(r_unknown.status_code, 500)
        if r_unknown.status_code == 200:
            self.assertFalse(r_unknown.json().get("ok"), f"Unknown action should be rejected: {r_unknown.json()}")
        else:
            self.assertIn(r_unknown.status_code, (400, 422))

    def test_f6_02_api_ai_assist_empty_source_or_missing_post_rejected(self):
        r_missing = self.http.post("/api/ai-assist", json={"post_id": 99999999, "action": "summarize"})
        self.assertNotEqual(r_missing.status_code, 500)
        if r_missing.status_code == 200:
            self.assertFalse(r_missing.json().get("ok"))
        else:
            self.assertIn(r_missing.status_code, (400, 404, 422))

        r_empty = self.http.post("/api/ai-assist", json={"post_id": self.empty_post_id, "action": "summarize"})
        self.assertNotEqual(r_empty.status_code, 500)
        if r_empty.status_code == 200:
            self.assertFalse(r_empty.json().get("ok"), f"Empty source post should be rejected: {r_empty.json()}")
        else:
            self.assertIn(r_empty.status_code, (400, 422))

    def test_f6_03_llm_providers_unknown_provider_raises_llm_error(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_llmunk_") as td:
            res = run_isolated_json(
                snippet=(
                    "import asyncio, json\n"
                    "from app.services.llm_providers import complete, LLMError\n"
                    "async def main():\n"
                    "    raised_llm = False\n"
                    "    msg = ''\n"
                    "    try:\n"
                    "        await complete(provider='unknown_provider_xyz', api_key='test-key', prompt='hi')\n"
                    "    except LLMError as exc:\n"
                    "        raised_llm = True\n"
                    "        msg = str(exc)\n"
                    "    print(json.dumps({'raised_llm': raised_llm, 'msg': msg}))\n"
                    "asyncio.run(main())\n"
                ),
                temp_dir=Path(td),
            )
            self.assertTrue(res["raised_llm"])
            self.assertTrue(len(res["msg"]) > 0)

    def test_f6_04_llm_providers_gemini_invalid_key_no_15_downgrade(self):
        llm_src = (REPO_ROOT / "app" / "services" / "llm_providers.py").read_text(encoding="utf-8")
        self.assertNotIn("gemini-1.5", llm_src, "llm_providers.py must not downgrade Gemini 2.5 models to 1.5")

        with tempfile.TemporaryDirectory(prefix="inew_t2_llmgem_") as td:
            res = run_isolated_json(
                snippet=(
                    "import asyncio, json\n"
                    "from app.services.llm_providers import complete, LLMError, DEFAULT_PROVIDER_MODELS\n"
                    "async def main():\n"
                    "    raised_llm = False\n"
                    "    msg = ''\n"
                    "    try:\n"
                    "        await complete(provider='gemini', api_key='invalid-test-key-000', model='gemini-2.5-flash', prompt='hi', timeout=15.0)\n"
                    "    except LLMError as exc:\n"
                    "        raised_llm = True\n"
                    "        msg = str(exc)\n"
                    "    print(json.dumps({'raised_llm': raised_llm, 'msg': msg, 'default_gemini': DEFAULT_PROVIDER_MODELS.get('gemini')}))\n"
                    "asyncio.run(main())\n"
                ),
                temp_dir=Path(td),
                timeout=30,
            )
            self.assertTrue(res["raised_llm"])
            self.assertEqual(res["default_gemini"], "gemini-2.5-flash")

    def test_f6_05_api_ai_keys_test_direct_empty_key_returns_ok_false(self):
        resp = self.http.post(
            "/api/ai-keys/test-direct",
            json={"provider": "gemini", "api_key": ""},
        )
        self.assertIn(resp.status_code, (200, 400, 422))
        data = resp.json()
        self.assertFalse(data.get("ok"))


class TestF7VoiceStudioTtsBoundaries(unittest.TestCase):
    """F7: Voice Studio & TTS Boundaries (5 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f7_01_voice_jobs_empty_whitespace_text_rejected(self):
        for bad_text in ("", "   \n\t  "):
            resp = self.http.post(
                "/api/voice/jobs",
                json={"text": bad_text, "voice_key": "edge:vi-VN-HoaiMyNeural"},
            )
            self.assertIn(resp.status_code, (400, 422), f"Whitespace/empty text must be rejected, got {resp.status_code}: {resp.text}")

    def test_f7_02_voice_job_audio_nonexistent_returns_404(self):
        resp = self.http.get("/api/voice/jobs/999999/audio")
        self.assertEqual(resp.status_code, 404)

    def test_f7_03_voice_profiles_undersized_plain_text_upload_rejected(self):
        resp = self.http.post(
            "/api/voice/profiles",
            data={"name": "InvalidShortProfile", "is_shared": "false"},
            files={"audio": ("invalid.txt", b"short plain text under 1000 bytes", "text/plain")},
        )
        self.assertIn(resp.status_code, (400, 422))

    def test_f7_04_chunk_text_for_tts_empty_and_long_vietnamese_boundaries(self):
        long_vi = " ".join(
            [
                f"Câu bản tin số {i} cập nhật tình hình kinh tế xã hội tại Việt Nam với nhiều chuyển biến tích cực."
                for i in range(1, 16)
            ]
        )
        self.assertGreater(len(long_vi), 900)

        with tempfile.TemporaryDirectory(prefix="inew_t2_tts_chunk_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.services.voice_studio import chunk_text_for_tts\n"
                    "empty_chunks = chunk_text_for_tts('')\n"
                    "ws_chunks = chunk_text_for_tts('   \\n  ')\n"
                    f"chunks = chunk_text_for_tts({long_vi!r}, min_chars=200, max_chars=300)\n"
                    "print(json.dumps({'empty': empty_chunks, 'ws': ws_chunks, 'chunks': chunks}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertEqual(res["empty"], [])
            self.assertEqual(res["ws"], [])
            self.assertGreaterEqual(len(res["chunks"]), 3)
            self.assertTrue(all(0 < len(c) <= 300 for c in res["chunks"]))
            self.assertEqual(" ".join(res["chunks"]).split(), long_vi.split())

    def test_f7_05_synthesize_to_file_empty_text_or_invalid_voice_returns_false(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_ttssynth_") as td:
            root = Path(td)
            out_empty = root / "out_empty.mp3"
            out_bad_voice = root / "out_bad_voice.mp3"
            res = run_isolated_json(
                snippet=(
                    "import asyncio, json\n"
                    "from pathlib import Path\n"
                    "from app.services.voice_studio import synthesize_to_file\n"
                    "async def main():\n"
                    f"    ok_empty = await synthesize_to_file('', 'edge:vi-VN-HoaiMyNeural', Path({str(out_empty)!r}))\n"
                    f"    ok_bad = await synthesize_to_file('Xin chào bản tin.', 'edge:nonexistent-invalid-voice-xyz-999', Path({str(out_bad_voice)!r}))\n"
                    "    print(json.dumps({\n"
                    "        'ok_empty': ok_empty,\n"
                    f"        'exists_empty': Path({str(out_empty)!r}).exists(),\n"
                    "        'ok_bad': ok_bad,\n"
                    f"        'exists_bad': Path({str(out_bad_voice)!r}).exists(),\n"
                    "    }))\n"
                    "asyncio.run(main())\n"
                ),
                temp_dir=root,
                timeout=45,
            )
            self.assertFalse(res["ok_empty"], "synthesize_to_file('') must return False")
            self.assertFalse(res["exists_empty"])
            self.assertFalse(res["ok_bad"], "synthesize_to_file with invalid voice must return False")
            self.assertFalse(res["exists_bad"])


class TestF8ImageSearchStudioBoundaries(unittest.TestCase):
    """F8: Web Image Search & Image Studio / Flow Boundaries (5 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f8_01_image_search_empty_query_rejected(self):
        for q in ("", "   "):
            resp = self.http.post("/api/image-search", json={"query": q})
            self.assertIn(resp.status_code, (400, 422))

    def test_f8_02_image_search_download_ssrf_and_non_image_rejected(self):
        r_ssrf = self.http.post(
            "/api/image-search/download",
            json={"image_url": f"{self.server.base_url}/health/live", "output_path": "outputs/ssrf_probe.jpg"},
        )
        self.assertIn(r_ssrf.status_code, (400, 403, 422, 500))
        self.assertNotEqual(r_ssrf.status_code, 200)
        self.assertFalse((self.server.data_dir / "outputs" / "ssrf_probe.jpg").exists())

        r_html = self.http.post(
            "/api/image-search/download",
            json={"image_url": "https://vnexpress.net/", "output_path": "outputs/html_not_image.jpg"},
        )
        self.assertNotEqual(r_html.status_code, 200)
        self.assertFalse((self.server.data_dir / "outputs" / "html_not_image.jpg").exists())

    def test_f8_03_image_studio_generate_empty_prompt_rejected(self):
        for prompt in ("", "   \n  "):
            resp = self.http.post("/api/image-studio/generate", json={"prompt": prompt})
            self.assertIn(resp.status_code, (400, 422))
            self.assertFalse(resp.json().get("ok"))

    def test_f8_04_image_studio_delete_image_traversal_rejected(self):
        for bad_name in ("../../.env", r"..\..\.env", "../app/config.py", ""):
            resp = self.http.post("/api/image-studio/delete-image", json={"filename": bad_name})
            self.assertIn(resp.status_code, (400, 403, 404))
            self.assertNotEqual(resp.status_code, 200)
        if (REPO_ROOT / ".env").exists():
            self.assertTrue((REPO_ROOT / ".env").is_file())

    def test_f8_05_validate_image_bytes_and_parse_image_results_boundaries(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_imgparse_") as td:
            root = Path(td)
            real_photo = copy_sample_photos(root / "real", count=1)[0]
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from pathlib import Path\n"
                    "from app.services.ai_image import validate_image_bytes\n"
                    "from app.services.web_image_search import parse_image_results\n"
                    f"real_bytes = Path({str(real_photo)!r}).read_bytes()\n"
                    "print(json.dumps({\n"
                    "    'plain': validate_image_bytes(b'plain text not an image'),\n"
                    "    'html': validate_image_bytes(b'<!DOCTYPE html><html><body>err</body></html>' + b'x' * 100),\n"
                    "    'empty': validate_image_bytes(b''),\n"
                    "    'real': validate_image_bytes(real_bytes),\n"
                    "    'bing_empty': parse_image_results('<html></html>', 'bing', 5),\n"
                    "    'ddg_empty': parse_image_results('<html></html>', 'duckduckgo', 5),\n"
                    "    'google_empty': parse_image_results('<html></html>', 'google', 5),\n"
                    "}))\n"
                ),
                temp_dir=root,
            )
            self.assertFalse(res["plain"])
            self.assertFalse(res["html"])
            self.assertFalse(res["empty"])
            self.assertTrue(res["real"])
            self.assertEqual(res["bing_empty"], [])
            self.assertEqual(res["ddg_empty"], [])
            self.assertEqual(res["google_empty"], [])


class TestF9VideoAndLipsyncBoundaries(unittest.TestCase):
    """F9: Video Production, Remix, Editor & Lip-Sync Boundaries (6 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f9_01_produce_video_nonexistent_post_id_returns_404(self):
        resp = self.http.post("/api/produce-video", json={"post_id": 99999999})
        self.assertEqual(resp.status_code, 404)

    def test_f9_02_video_editor_render_empty_voiceover_no_media_rejected_no_zero_byte(self):
        resp = self.http.post(
            "/api/video-editor/render",
            json={"voiceover_text": "", "media_paths": [], "image_paths": []},
        )
        self.assertIn(resp.status_code, (400, 422))
        zero_mp4s = [
            p
            for p in (self.server.data_dir / "outputs").rglob("*.mp4")
            if p.is_file() and p.stat().st_size == 0
        ]
        self.assertEqual(zero_mp4s, [])

    def test_f9_03_render_layered_video_nonexistent_source_media_errors_no_zero_byte(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_vidlay_") as td:
            root = Path(td)
            out_mp4 = root / "data" / "outputs" / "should_not_exist.mp4"
            missing_src = root / "nonexistent_source_999.mp4"
            missing_aud = root / "nonexistent_audio_999.mp3"
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from pathlib import Path\n"
                    "from app.services.video_editor_service import render_layered_video\n"
                    "raised = None\n"
                    "try:\n"
                    "    render_layered_video(\n"
                    f"        source_media=[{str(missing_src)!r}],\n"
                    f"        voiceover_audio={str(missing_aud)!r},\n"
                    f"        output_mp4=Path({str(out_mp4)!r}),\n"
                    "    )\n"
                    "except Exception as exc:\n"
                    "    raised = type(exc).__name__\n"
                    f"out_p = Path({str(out_mp4)!r})\n"
                    "print(json.dumps({\n"
                    "    'raised': raised,\n"
                    "    'exists': out_p.exists(),\n"
                    "    'size': out_p.stat().st_size if out_p.exists() else -1,\n"
                    "}))\n"
                ),
                temp_dir=root,
                timeout=45,
            )
            self.assertIsNotNone(res["raised"], "render_layered_video must raise an explicit error for missing inputs")
            self.assertNotEqual(res["size"], 0, "render_layered_video must never leave a 0-byte .mp4")
            self.assertFalse(res["exists"])

    def test_f9_04_execute_smart_video_remix_invalid_post_id_fails_explicitly(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_remix_") as td:
            root = Path(td)
            res = run_isolated_json(
                snippet=(
                    "import asyncio, json\n"
                    "from pathlib import Path\n"
                    "from app.init_db import init_db\n"
                    "from app.config import settings\n"
                    "from app.services.video_remixer import execute_smart_video_remix\n"
                    "init_db()\n"
                    "async def main():\n"
                    "    out = await execute_smart_video_remix(post_id=99999999)\n"
                    "    vid_dir = settings.final_outputs_dir / 'post_99999999'\n"
                    "    mp4s = list(vid_dir.glob('*.mp4')) if vid_dir.is_dir() else []\n"
                    "    print(json.dumps({'out': out, 'mp4_count': len(mp4s)}))\n"
                    "asyncio.run(main())\n"
                ),
                temp_dir=root,
                timeout=45,
            )
            self.assertIsInstance(res["out"], dict)
            self.assertFalse(res["out"].get("ok"))
            self.assertFalse(res["out"].get("success"))
            self.assertTrue(bool(res["out"].get("error")))
            self.assertEqual(res["mp4_count"], 0)

    def test_f9_05_lipsync_render_missing_avatar_or_empty_script_and_missing_job_404(self):
        r_render = self.http.post(
            "/api/lipsync/render",
            json={"mode": "talking_photo", "avatar_id": "nonexistent_avatar_xyz_999", "text": ""},
        )
        self.assertIn(r_render.status_code, (400, 404, 422))

        r_job = self.http.get("/api/lipsync/jobs/999999")
        self.assertEqual(r_job.status_code, 404)

    def test_f9_06_lipsync_composite_traversal_and_empty_anchor_rejected(self):
        r_trav = self.http.post("/api/lipsync/composite", json={"anchor_video_path": "../../.env"})
        self.assertEqual(r_trav.status_code, 403)

        r_empty = self.http.post("/api/lipsync/composite", json={"anchor_video_path": ""})
        self.assertEqual(r_empty.status_code, 400)


class TestF10EntrypointConcurrencyPublishBoundaries(unittest.TestCase):
    """F10: Entrypoint, Concurrency & Publish Boundaries (6 tests)."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn")
        cls.server.start()
        cls.http = cls.server.login_admin()
        cls.post_id = _seed_post_in_db(
            cls.server.db_path,
            title="Tier 2 Publish Boundary Post",
            original_text="Nội dung bài viết kiểm thử xuất bản đa nền tảng.",
            status="approved",
            workflow_status="approved",
        )
        # Copy a real file into server's isolated data/outputs so publish route reaches target_ids check
        copied = copy_sample_photos(cls.server.data_dir / "outputs", count=1)[0]
        cls.rel_asset = f"outputs/{copied.name}"

    @classmethod
    def tearDownClass(cls):
        try:
            cls.http.close()
        finally:
            cls.server.stop()

    def test_f10_01_publish_video_nonexistent_post_returns_404(self):
        resp = self.http.post(
            "/api/publish-video",
            json={"post_id": 99999999, "target_ids": [1], "video_rel_path": self.rel_asset},
        )
        self.assertEqual(resp.status_code, 404)

    def test_f10_02_publish_video_empty_targets_rejected(self):
        resp = self.http.post(
            "/api/publish-video",
            json={"post_id": self.post_id, "target_ids": [], "video_rel_path": self.rel_asset},
        )
        self.assertEqual(resp.status_code, 400, resp.text)

    def test_f10_03_open_in_finder_invalid_payload_fails_cleanly_no_nameerror(self):
        # Verify api_routes binds sys, subprocess, logger cleanly (no NameError)
        with tempfile.TemporaryDirectory(prefix="inew_t2_finder_") as td:
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from app.web.routes import api_routes\n"
                    "print(json.dumps({\n"
                    "    'has_sys': hasattr(api_routes, 'sys'),\n"
                    "    'has_subprocess': hasattr(api_routes, 'subprocess'),\n"
                    "    'has_logger': hasattr(api_routes, 'logger'),\n"
                    "}))\n"
                ),
                temp_dir=Path(td),
            )
            self.assertTrue(res["has_sys"])
            self.assertTrue(res["has_subprocess"])
            self.assertTrue(res["has_logger"])

        resp = self.http.post("/api/open-in-finder", json={"path": "../../.env"})
        self.assertIn(resp.status_code, (400, 403, 404, 422))

    def test_f10_04_generate_srt_subtitles_empty_and_zero_duration(self):
        with tempfile.TemporaryDirectory(prefix="inew_t2_srtgen_") as td:
            root = Path(td)
            srt_empty = root / "empty.srt"
            srt_zero = root / "zero.srt"
            srt_neg = root / "neg.srt"
            res = run_isolated_json(
                snippet=(
                    "import json\n"
                    "from pathlib import Path\n"
                    "from app.services.video_remixer import generate_srt_subtitles\n"
                    f"generate_srt_subtitles('', 5.0, Path({str(srt_empty)!r}))\n"
                    f"generate_srt_subtitles('Xin chào thế giới', 0.0, Path({str(srt_zero)!r}))\n"
                    f"generate_srt_subtitles('Xin chào thế giới', -2.0, Path({str(srt_neg)!r}))\n"
                    "print(json.dumps({\n"
                    f"    'e': Path({str(srt_empty)!r}).exists(),\n"
                    f"    'z': Path({str(srt_zero)!r}).exists(),\n"
                    f"    'n': Path({str(srt_neg)!r}).exists(),\n"
                    "}))\n"
                ),
                temp_dir=root,
            )
            self.assertFalse(res["e"])
            self.assertFalse(res["z"])
            self.assertFalse(res["n"])

    def test_f10_05_find_free_port_and_already_bound_port_handling(self):
        ports = [find_free_port() for _ in range(25)]
        for p in ports:
            self.assertGreater(p, 0)
            self.assertLess(p, 65536)
            self.assertNotEqual(p, 8000)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen(1)
            occupied_port = int(holder.getsockname()[1])
            self.assertNotEqual(occupied_port, 8000)

            srv = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=6.0)
            srv.port = occupied_port
            srv.base_url = f"http://127.0.0.1:{occupied_port}"
            try:
                with self.assertRaises(RuntimeError):
                    srv.start()
            finally:
                srv.stop()

    def test_f10_06_concurrent_voice_jobs_no_sqlite_locked_500(self):
        cookies = dict(self.http.cookies)

        def _submit(idx: int) -> tuple[int, dict]:
            with httpx.Client(base_url=self.server.base_url, cookies=cookies, timeout=30.0, trust_env=False) as cli:
                r = cli.post(
                    "/api/voice/jobs",
                    json={
                        "text": f"Bản tin thời sự đồng thời số {idx} kiểm tra SQLite WAL.",
                        "voice_key": "edge:vi-VN-HoaiMyNeural",
                    },
                )
                return r.status_code, r.json()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_submit, 1)
            f2 = pool.submit(_submit, 2)
            st1, body1 = f1.result(timeout=30)
            st2, body2 = f2.result(timeout=30)

        self.assertEqual(st1, 200, f"Concurrent job 1 failed: {body1}")
        self.assertEqual(st2, 200, f"Concurrent job 2 failed: {body2}")
        self.assertTrue(body1.get("ok"))
        self.assertTrue(body2.get("ok"))
        self.assertNotEqual(body1.get("job_id"), body2.get("job_id"))


if __name__ == "__main__":
    unittest.main()
