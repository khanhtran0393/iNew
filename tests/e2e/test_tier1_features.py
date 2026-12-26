#!/usr/bin/env python3
"""
Tier 1 E2E Test Suite — Isolated Happy-Path Feature Coverage (F1–F10).

Zero-Mocking & Clean-Room Rules:
- Zero `unittest.mock`, zero fake media byte literals, zero `.pyc` files.
- All DB/service tests execute in isolated temp workspaces (`DATA_ROOT_PATH`,
  `DATABASE_URL`) via `e2e_harness.py`; live `d:\\iNew\\data\\ak_news.db`,
  `D:\\AK_News_Data`, and port `8000` are never mutated.
"""
import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import ast
import io
import json
import sqlite3
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

import httpx

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent

for _p in (str(E2E_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from e2e_harness import (  # noqa: E402
    IsolatedServer,
    assert_valid_audio,
    assert_valid_image,
    assert_valid_srt,
    assert_valid_video,
    copy_sample_photos,
    create_isolated_env,
    find_forbidden_pyc,
    find_forbidden_media,
    run_isolated_json,
    scan_cleanroom_symmetry,
)


def _insert_raw_post(
    db_path: Path,
    title: str,
    original_text: str,
    source_channel_id: int = 1,
    status: str = "new",
    workflow_status: str = "claimed",
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """
            INSERT INTO raw_posts (
                source_channel_id, title, original_text, status,
                workflow_status, is_source_edited, fetched_at, has_media,
                media_count, is_source_deleted, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 0, datetime('now'), 0, 0, 0, datetime('now'), datetime('now'))
            """,
            (source_channel_id, title, original_text, status, workflow_status),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _insert_media_item(
    db_path: Path,
    raw_post_id: int,
    file_path: Path,
    media_type: str = "photo",
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        size = file_path.stat().st_size if file_path.exists() else 0
        cur = conn.execute(
            """
            INSERT INTO media_items (
                raw_post_id, media_type, file_path, file_size,
                origin, sort_order, created_at
            )
            VALUES (?, ?, ?, ?, 'source', 0, datetime('now'))
            """,
            (raw_post_id, media_type, str(file_path), size),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _insert_publish_target(
    db_path: Path,
    platform: str,
    name: str,
    target_id: str,
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """
            INSERT INTO publish_targets (
                platform, name, target_id, extra_config, is_active, created_at, updated_at
            )
            VALUES (?, ?, ?, '{"publish_mode":"manual"}', 1, datetime('now'), datetime('now'))
            """,
            (platform, name, target_id),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


# =============================================================================
# F1: Clean-Room Symmetry & Repo Hygiene (5 tests)
# =============================================================================


class TestF1CleanRoomSymmetryAndHygiene(unittest.TestCase):
    def test_f1_01_app_and_source_app_sha256_symmetry(self):
        report = scan_cleanroom_symmetry(REPO_ROOT / "app", REPO_ROOT / "source" / "app")
        self.assertGreaterEqual(report["total_checked"], 120)
        self.assertEqual(report["missing"], [], f"Missing in source/app: {report['missing']}")
        self.assertEqual(report["extra"], [], f"Extra in source/app: {report['extra']}")
        self.assertEqual(report["mismatched"], [], f"SHA-256 mismatch: {report['mismatched']}")

    def test_f1_02_companion_packages_symmetry_and_sea_g2p_loadable(self):
        for pkg in ("sea_g2p", "vieneu", "vieneu_utils"):
            src_pkg = REPO_ROOT / pkg
            mir_pkg = REPO_ROOT / "source" / pkg
            self.assertTrue(src_pkg.is_dir(), f"Missing package dir: {src_pkg}")
            if mir_pkg.is_dir():
                rep = scan_cleanroom_symmetry(src_pkg, mir_pkg)
                self.assertEqual(rep["missing"], [], f"{pkg} missing in source/{pkg}: {rep['missing']}")
                self.assertEqual(rep["extra"], [], f"{pkg} extra in source/{pkg}: {rep['extra']}")
                self.assertEqual(rep["mismatched"], [], f"{pkg} mismatch: {rep['mismatched']}")

        with tempfile.TemporaryDirectory(prefix="inew_t1_f1_") as tmp:
            data = run_isolated_json(
                """
import json
from sea_g2p import G2P
g = G2P(lang="vi")
out = g.convert("Xin chào Việt Nam")
print(json.dumps({"ok": True, "out": out}, ensure_ascii=False))
""",
                Path(tmp),
            )
            self.assertTrue(data["ok"])
            self.assertTrue(data["out"].strip())

    def test_f1_03_pyc_scanner_detects_first_party_bytecode(self):
        # The CLI runner performs the single repository-wide first-party scan
        # after all tests. Keep this case independent of checkout cache state.
        with tempfile.TemporaryDirectory(prefix="inew_t1_f1_pyc_scope_") as tmp:
            root = Path(tmp)
            (root / "app" / "__pycache__").mkdir(parents=True)
            forbidden = root / "app" / "__pycache__" / "module.pyc"
            forbidden.write_bytes(b"bytecode placeholder")
            self.assertEqual(find_forbidden_pyc(root), [forbidden.resolve()])

    def test_f1_04_zero_dummy_mock_media_files_on_disk(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f1_media_hygiene_") as tmp:
            env = create_isolated_env(Path(tmp))
            isolated_data = Path(env["DATA_ROOT_PATH"])
            hits = find_forbidden_media(isolated_data)
            self.assertEqual(
                hits,
                [],
                f"Dummy/mock or empty media files in isolated test data: {hits[:15]}",
            )

    def test_f1_05_zero_unittest_mock_in_e2e_suite(self):
        forbidden_mod = "unittest" + ".mock"
        violations = []
        for py_file in sorted(E2E_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == forbidden_mod or alias.name.endswith(".mock"):
                            violations.append(f"{py_file.name}:{node.lineno} import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == forbidden_mod or (mod == "unittest" and any(a.name == "mock" for a in node.names)):
                        violations.append(f"{py_file.name}:{node.lineno} from {mod} import ...")
        self.assertEqual(violations, [], f"Forbidden mock imports in tests/e2e: {violations}")


# =============================================================================
# F2: Config, Unified Data Root & DB Hygiene (5 tests)
# =============================================================================


class TestF2ConfigDataRootAndDBHygiene(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f2_01_unified_data_root_and_dotenv_consistency(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f2_cfg_") as tmp:
            res = run_isolated_json(
                """
import json, os
from pathlib import Path
from app.config import settings
from app.services.diagnostics import _resolve_sqlite_db_path

env_root = Path(os.environ["DATA_ROOT_PATH"]).resolve()
db_path = _resolve_sqlite_db_path()
print(json.dumps({
    "data_dir": str(settings.data_dir.resolve()),
    "env_root": str(env_root),
    "db_path": str(db_path.resolve()) if db_path else None,
    "expected_db": str((env_root / "ak_news.db").resolve()),
}))
""",
                Path(tmp),
            )
            self.assertEqual(res["data_dir"], res["env_root"])
            self.assertEqual(res["db_path"], res["expected_db"])

        dotenv_path = REPO_ROOT / ".env"
        self.assertTrue(dotenv_path.is_file(), "Missing workspace .env")
        env_lines = {}
        for raw in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env_lines[k.strip()] = v.strip()

        self.assertIn("DATA_ROOT_PATH", env_lines, ".env must define DATA_ROOT_PATH")
        self.assertTrue(env_lines["DATA_ROOT_PATH"], "DATA_ROOT_PATH must not be empty")
        configured_root = Path(env_lines["DATA_ROOT_PATH"])
        if not configured_root.is_absolute():
            configured_root = (REPO_ROOT / configured_root).resolve()
        else:
            configured_root = configured_root.resolve()
        self.assertEqual(configured_root, (REPO_ROOT / "data").resolve())

    def test_f2_02_media_storage_disk_usage_compatible_with_disk_alert(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f2_disk_") as tmp:
            res = run_isolated_json(
                """
import json
from app.init_db import init_db
from app.database import SessionLocal
from app.services.media_storage import get_disk_usage
from app.services.maintenance_service import send_disk_alert

init_db()
usage = get_disk_usage()
db = SessionLocal()
try:
    send_disk_alert(usage, db)
finally:
    db.close()

print(json.dumps({"usage": usage}))
""",
                Path(tmp),
            )
            usage = res["usage"]
            for key in ("free_gb", "used_gb", "total_gb", "used_percent"):
                self.assertIn(key, usage)
                self.assertIsInstance(usage[key], (int, float))
            self.assertGreater(usage["total_gb"], 0)
            self.assertTrue(
                ("path" in usage or "root_path" in usage) and ("free_bytes" in usage),
                f"get_disk_usage() missing path/root_path or free_bytes: {usage}",
            )

    def test_f2_03_media_download_serves_real_files_under_data_dir(self):
        copied_final = copy_sample_photos(self.server.data_dir / "final_outputs" / "t1_post", count=1)[0]
        copied_out = copy_sample_photos(self.server.data_dir / "outputs" / "t1_sub", count=1)[0]
        expected_final_bytes = copied_final.read_bytes()
        expected_out_bytes = copied_out.read_bytes()

        with self.server.client() as client:
            self.server.login_admin(client)
            r1 = client.get(f"/media/download?path=final_outputs/t1_post/{copied_final.name}")
            self.assertEqual(r1.status_code, 200, r1.text[:300])
            self.assertEqual(r1.content, expected_final_bytes)

            r2 = client.get(f"/api/media/download?path=outputs/t1_sub/{copied_out.name}")
            self.assertEqual(r2.status_code, 200, r2.text[:300])
            self.assertEqual(r2.content, expected_out_bytes)

    def test_f2_04_diagnostics_reports_ffmpeg_902_and_db_path(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f2_diag_") as tmp:
            res = run_isolated_json(
                """
import json
from app.init_db import init_db
from app.services.diagnostics import check_ffmpeg_presence, get_system_diagnostics

init_db()
ff = check_ffmpeg_presence()
diag = get_system_diagnostics()
print(json.dumps({"ff": ff, "diag": diag}))
""",
                Path(tmp),
            )
            ff = res["ff"]
            diag = res["diag"]
            self.assertTrue(ff["ffmpeg_available"])
            self.assertTrue(ff["ffprobe_available"])
            self.assertIn("9.0.2", ff["ffmpeg_version"])
            self.assertGreater(diag["db_size_bytes"], 0)
            self.assertEqual(Path(diag["data_dir"]).resolve(), Path(tmp, "data").resolve())

    def test_f2_05_init_db_seeds_and_encrypts_plaintext_secrets(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f2_init_") as tmp:
            res = run_isolated_json(
                """
import inspect, json
from app.init_db import init_db, encrypt_plaintext_secrets
from app.database import SessionLocal
from app.models import User, SourceChannel, AiApiKey
from app.services.security_crypto import decrypt_secret

src_code = inspect.getsource(encrypt_plaintext_secrets)
init_db()

db = SessionLocal()
try:
    admin = db.query(User).filter_by(username="admin").first()
    rss_count = db.query(SourceChannel).filter_by(source_type="rss").count()

    key_row = AiApiKey(provider="gemini", label="t1-plain", api_key_encrypted="AIzaPlaintextSecret1234567890")
    db.add(key_row)
    db.commit()
    db.refresh(key_row)

    encrypt_plaintext_secrets(db)
    db.refresh(key_row)
    stored = key_row.api_key_encrypted
    decrypted = decrypt_secret(stored)

    print(json.dumps({
        "has_admin": admin is not None,
        "rss_count": rss_count,
        "is_stub_pass": src_code.strip().endswith("pass"),
        "encrypted_changed": stored != "AIzaPlaintextSecret1234567890",
        "decrypted_match": decrypted == "AIzaPlaintextSecret1234567890",
    }))
finally:
    db.close()
""",
                Path(tmp),
            )
            self.assertTrue(res["has_admin"])
            self.assertGreaterEqual(res["rss_count"], 5)
            self.assertFalse(res["is_stub_pass"])
            self.assertTrue(res["encrypted_changed"])
            self.assertTrue(res["decrypted_match"])


# =============================================================================
# F3: Web Routes & Dashboard Integrity (6 tests)
# =============================================================================


class TestF3WebRoutesAndDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(
            copy_db=False,
            entrypoint="uvicorn",
            extra_env={"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_API_ID": "", "TELEGRAM_API_HASH": ""},
            startup_timeout=30.0,
        )
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f3_01_health_probes_and_root_redirect(self):
        with self.server.client(follow_redirects=False) as client:
            r_live = client.get("/health/live")
            self.assertEqual(r_live.status_code, 200)
            self.assertEqual(r_live.json(), {"status": "ok"})

            r_ready = client.get("/health/ready")
            self.assertEqual(r_ready.status_code, 200)
            self.assertEqual(r_ready.json().get("status"), "ready")
            self.assertEqual(r_ready.json().get("database"), "ok")

            r_root = client.get("/")
            self.assertEqual(r_root.status_code, 303)
            loc = r_root.headers.get("location", "")
            self.assertTrue(loc.endswith("/dashboard") or loc.endswith("/setup"), f"Unexpected root redirect: {loc}")

    def test_f3_02_login_sets_httponly_cookie_and_grants_dashboard(self):
        with self.server.client(follow_redirects=False) as client:
            resp = client.post("/auth/login", data={"username": "admin", "password": "admin123456"})
            self.assertEqual(resp.status_code, 303)
            set_cookies = resp.headers.get_list("set-cookie")
            joined = "\n".join(set_cookies).lower()
            self.assertIn("inew_session=", joined)
            self.assertIn("httponly", joined)

            dash = client.get("/dashboard")
            self.assertEqual(dash.status_code, 200)
            self.assertIn("iNew", dash.text)

    def test_f3_03_dashboard_real_health_status_and_stats(self):
        with self.server.client() as client:
            self.server.login_admin(client)
            dash = client.get("/dashboard")
            self.assertEqual(dash.status_code, 200)

        with tempfile.TemporaryDirectory(prefix="inew_t1_f3_health_") as tmp:
            res = run_isolated_json(
                """
import json
from app.web.routes.dashboard import _telegram_health_state
print(json.dumps(_telegram_health_state()))
""",
                Path(tmp),
                extra_env={"TELEGRAM_API_ID": "", "TELEGRAM_API_HASH": "", "TELEGRAM_BOT_TOKEN": ""},
            )
            self.assertEqual(res["state"], "not_configured")

    def test_f3_04_posts_date_filter_no_nameerror(self):
        with self.server.client() as client:
            self.server.login_admin(client)
            resp = client.get("/posts?date_from=2026-01-01&date_to=2026-12-31")
            self.assertEqual(resp.status_code, 200, resp.text[:300])

    def test_f3_05_core_pages_and_diagnostics_zip(self):
        with self.server.client() as client:
            self.server.login_admin(client)
            for route in ("/sources", "/voice", "/videos", "/editor/video", "/settings/ai", "/support"):
                r = client.get(route)
                self.assertEqual(r.status_code, 200, f"GET {route} returned {r.status_code}")

            rz = client.get("/support/diagnostics.zip")
            self.assertEqual(rz.status_code, 200)
            self.assertTrue(rz.content.startswith(b"PK"), "Diagnostics ZIP missing PK signature")
            with zipfile.ZipFile(io.BytesIO(rz.content)) as zf:
                names = zf.namelist()
                self.assertIn("diagnostics.json", names)
                diag_data = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                self.assertIn("ffmpeg_status", diag_data)
                self.assertIn("data_dir", diag_data)

    def test_f3_06_unauthenticated_api_returns_json_401(self):
        with self.server.client(follow_redirects=False) as client:
            resp = client.get("/api/voice/profiles")
            self.assertEqual(resp.status_code, 401)
            body = resp.json()
            self.assertFalse(body.get("ok", True))


# =============================================================================
# F4: Ingestion, Media Fetcher, Storage & Metrics (5 tests)
# =============================================================================


class TestF4IngestionStorageAndMetrics(unittest.TestCase):
    def test_f4_01_live_rss_ingestion_vnexpress(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f4_rss_") as tmp:
            res = run_isolated_json(
                """
import json
from app.init_db import init_db
from app.database import SessionLocal
from app.models import SourceChannel, RawPost
from app.services.rss_collector import fetch_and_ingest_rss

init_db()
db = SessionLocal()
try:
    src = db.query(SourceChannel).filter_by(rss_url="https://vnexpress.net/rss/thoi-su.rss").first()
    db.expunge(src)
finally:
    db.close()

ingested = fetch_and_ingest_rss(src)
db2 = SessionLocal()
try:
    count = db2.query(RawPost).filter_by(source_channel_id=src.id).count()
    sample = db2.query(RawPost).filter_by(source_channel_id=src.id).first()
    print(json.dumps({
        "ingested": ingested,
        "count": count,
        "title": sample.title if sample else "",
        "url": sample.source_url if sample else "",
    }, ensure_ascii=False))
finally:
    db2.close()
""",
                Path(tmp),
                timeout=90,
            )
            self.assertGreater(res["ingested"], 0)
            self.assertGreater(res["count"], 0)
            self.assertTrue(res["title"].strip())
            self.assertTrue(res["url"].startswith("http"))

    def test_f4_02_article_fetcher_live_vnexpress_article(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f4_art_") as tmp:
            res = run_isolated_json(
                """
import asyncio, json, httpx
from app.services.rss_collector import parse_feed_items
from app.services.article_fetcher import fetch_article_details

async def main():
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get("https://vnexpress.net/rss/thoi-su.rss")
        items = parse_feed_items(r.text)
    for it in items[:8]:
        url = it.get("link", "")
        if not url or "/video/" in url:
            continue
        ok, details, reason = await fetch_article_details(url)
        if ok and len(details.get("text", "").strip()) >= 100:
            print(json.dumps({
                "ok": True,
                "url": url,
                "text_len": len(details["text"]),
                "title": details.get("title", ""),
            }, ensure_ascii=False))
            return
    print(json.dumps({"ok": False, "url": "", "text_len": 0}))

asyncio.run(main())
""",
                Path(tmp),
                timeout=90,
            )
            self.assertTrue(res["ok"], f"Failed to extract live VnExpress article: {res}")
            self.assertGreaterEqual(res["text_len"], 100)

    def test_f4_03_media_storage_file_sha256_and_dedupe_media_item(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f4_sha_") as tmp:
            photos = copy_sample_photos(Path(tmp) / "src_photos", count=2)
            p1 = str(photos[0])
            p2 = str(photos[1]) if len(photos) > 1 else str(photos[0])
            res = run_isolated_json(
                f"""
import json
from pathlib import Path
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost, MediaItem, MediaType
from app.services.media_storage import file_sha256, dedupe_media_item

init_db()
p1 = Path({p1!r})
p2 = Path({p2!r})
h1 = file_sha256(p1)
db = SessionLocal()
try:
    post = RawPost(title="Media dedupe test", original_text="Noi dung kiem thu media SHA256")
    db.add(post)
    db.commit()
    db.refresh(post)

    mi = MediaItem(raw_post_id=post.id, media_type=MediaType.PHOTO.value, file_path=str(p1), file_sha256=h1, file_size_bytes=p1.stat().st_size)
    db.add(mi)
    db.commit()

    dup_same = dedupe_media_item(db, post.id + 1, p1)
    dup_other = dedupe_media_item(db, post.id + 1, p2) if p1 != p2 else False
    print(json.dumps({{"sha_len": len(h1), "dup_same": dup_same, "dup_other": dup_other}}))
finally:
    db.close()
""",
                Path(tmp),
            )
            self.assertEqual(res["sha_len"], 64)
            self.assertTrue(res["dup_same"], "dedupe_media_item should detect matching MediaItem.file_sha256")
            if len(photos) > 1:
                self.assertFalse(res["dup_other"])

    def test_f4_04_deduplication_exact_near_and_distinct(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f4_dedup_") as tmp:
            res = run_isolated_json(
                """
import json
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost
from app.services.deduplication import check_deduplication, compute_text_hash

init_db()
base_text = (
    "Sáng nay tại Hà Nội, Ủy ban nhân dân thành phố đã tổ chức hội nghị triển khai "
    "kế hoạch phát triển hạ tầng giao thông đô thị thông minh giai đoạn mới với sự tham dự của nhiều chuyên gia."
)
near_text = (
    "Sáng nay tại Hà Nội, Ủy ban nhân dân thành phố đã tổ chức hội nghị triển khai "
    "kế hoạch phát triển hạ tầng giao thông đô thị thông minh giai đoạn mới với sự tham gia của nhiều chuyên gia!"
)
distinct_text = (
    "Thị trường xuất khẩu thủy sản tại Đồng bằng sông Cửu Long ghi nhận mức tăng trưởng ấn tượng "
    "trong quý đầu năm nhờ nhu cầu tiêu thụ tăng mạnh từ châu Âu và Nhật Bản."
)

db = SessionLocal()
try:
    p = RawPost(title="Tin giao thông Hà Nội", original_text=base_text, text_hash=compute_text_hash(base_text))
    db.add(p)
    db.commit()
    db.refresh(p)

    exact_res = check_deduplication(db, base_text)
    near_res = check_deduplication(db, near_text)
    diff_res = check_deduplication(db, distinct_text)
    print(json.dumps({
        "exact": bool(exact_res.is_duplicate),
        "exact_id": exact_res.original_post_id,
        "near": bool(near_res.is_duplicate),
        "diff": bool(diff_res.is_duplicate),
        "post_id": p.id,
    }))
finally:
    db.close()
""",
                Path(tmp),
            )
            self.assertTrue(res["exact"])
            self.assertEqual(res["exact_id"], res["post_id"])
            self.assertTrue(res["near"])
            self.assertFalse(res["diff"])

    def test_f4_05_benchmark_service_queries_real_system_metrics(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f4_bench_") as tmp:
            res = run_isolated_json(
                """
import json
from datetime import datetime, timezone
from app.init_db import init_db
from app.database import SessionLocal
from app.models import SystemMetric
from app.services.benchmark_service import _Sampler, latency_stats, resource_stats, hourly_series

init_db()
empty_series = hourly_series()
empty_lat = latency_stats()

sample = _Sampler().sample()

db = SessionLocal()
try:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(SystemMetric(metric_name="cpu_percent", metric_value=17.5, created_at=now))
    db.add(SystemMetric(metric_name="memory_rss_mb", metric_value=333.0, created_at=now))
    db.add(SystemMetric(metric_name="threads_count", metric_value=9.0, created_at=now))
    db.commit()
finally:
    db.close()

res_stats = resource_stats()
pop_series = hourly_series()
print(json.dumps({
    "sample": sample,
    "empty_series_len": len(empty_series),
    "empty_lat": empty_lat,
    "res_stats": res_stats,
    "pop_series_len": len(pop_series),
}))
""",
                Path(tmp),
            )
            sample = res["sample"]
            self.assertIn("cpu", sample)
            self.assertGreater(sample["ram_mb"], 0)
            self.assertGreaterEqual(sample["threads"], 1)
            # With real SystemMetric integration, DB-backed averages must reflect the inserted 333.0 MB RSS, not hardcoded 220.0
            self.assertAlmostEqual(res["res_stats"]["ram_avg_mb"], 333.0, delta=5.0)
            self.assertAlmostEqual(res["res_stats"]["cpu_avg"], 17.5, delta=1.0)
            self.assertEqual(res["empty_series_len"], 0)


# =============================================================================
# F5: AI Media Video/Image Analysis (`ai_media.py`) (5 tests)
# =============================================================================


class TestF5AiMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f5_01_ai_media_exports_manifest_functions(self):
        required = [
            "MEDIA_AI_ACTIONS",
            "start_media_job",
            "job_status",
            "upload_video",
            "prepare_image",
            "generate",
            "clean_srt",
            "delete_uploaded",
            "_download_remote",
            "_error_text",
            "_execute",
            "_run_job",
            "chunks",
        ]
        with tempfile.TemporaryDirectory(prefix="inew_t1_f5_exp_") as tmp:
            res = run_isolated_json(
                f"""
import json
import app.services.ai_media as am
req = {required!r}
missing = [name for name in req if not hasattr(am, name)]
print(json.dumps({{"missing": missing, "actions": list(am.MEDIA_AI_ACTIONS.keys())}}))
""",
                Path(tmp),
            )
            self.assertEqual(res["missing"], [], f"ai_media.py missing manifest exports: {res['missing']}")
            self.assertIn("image_describe", res["actions"])

    def test_f5_02_ai_media_clean_srt_normalizes_subtitles(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f5_srt_") as tmp:
            res = run_isolated_json(
                """
import json
from app.services.ai_media import clean_srt

raw = '''```srt
1
00:00:00,000 --> 00:00:02,500
Xin chào Việt Nam

2
00:00:02,600 --> 00:00:05,000
Bản tin thời sự hôm nay
```'''
cleaned = clean_srt(raw)
print(json.dumps({"cleaned": cleaned}, ensure_ascii=False))
""",
                Path(tmp),
            )
            cleaned = res["cleaned"]
            self.assertNotIn("```", cleaned)
            self.assertIn("00:00:00,000 --> 00:00:02,500", cleaned)
            self.assertIn("Xin chào Việt Nam", cleaned)

    def test_f5_03_ai_media_chunks_splits_bounded_parts(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f5_chk_") as tmp:
            photo = copy_sample_photos(Path(tmp) / "chunks_src", count=1)[0]
            res = run_isolated_json(
                f"""
import hashlib, json
from pathlib import Path
from app.services.ai_media import chunks

p = Path({str(photo)!r})
parts = list(chunks(p, chunk_size=4096))
reconstructed = b"".join(parts)
print(json.dumps({{
    "orig_size": p.stat().st_size,
    "orig_sha": hashlib.sha256(p.read_bytes()).hexdigest(),
    "recon_size": len(reconstructed),
    "recon_sha": hashlib.sha256(reconstructed).hexdigest(),
    "part_count": len(parts),
    "max_part_len": max((len(c) for c in parts), default=0),
}}))
""",
                Path(tmp),
            )
            self.assertGreater(res["orig_size"], 4096)
            self.assertGreaterEqual(res["part_count"], 2)
            self.assertLessEqual(res["max_part_len"], 4096)
            self.assertEqual(res["recon_size"], res["orig_size"])
            self.assertEqual(res["recon_sha"], res["orig_sha"])

    def test_f5_04_ai_media_prepare_image_accepts_real_jpeg(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f5_img_") as tmp:
            photo = copy_sample_photos(Path(tmp) / "photos", count=1)[0]
            res = run_isolated_json(
                f"""
import asyncio, inspect, json
from pathlib import Path
from app.services.ai_media import prepare_image

p = Path({str(photo)!r})
if inspect.iscoroutinefunction(prepare_image):
    val = asyncio.run(prepare_image(p))
else:
    val = prepare_image(p)

if isinstance(val, tuple):
    raw_bytes, mime = val[0], val[1]
    ok = isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) > 100 and "image/" in str(mime)
elif isinstance(val, (bytes, bytearray)):
    ok = len(val) > 100
elif isinstance(val, dict):
    ok = bool(val)
else:
    ok = bool(val)
print(json.dumps({{"ok": ok, "type": type(val).__name__}}))
""",
                Path(tmp),
            )
            self.assertTrue(res["ok"], f"prepare_image failed on real JPEG: {res}")

    def test_f5_05_post_api_ai_media_with_real_copied_image(self):
        photo = copy_sample_photos(self.server.data_dir / "raw_media" / "f5_test", count=1)[0]
        post_id = _insert_raw_post(
            self.server.db_path,
            title="Tin ảnh thử nghiệm AI Media",
            original_text="Bài viết kiểm tra mô tả ảnh từ hồ Hoàn Kiếm Hà Nội.",
        )
        _insert_media_item(self.server.db_path, post_id, photo, media_type="photo")

        with self.server.client(timeout=60.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/ai-media",
                json={"post_id": post_id, "action": "image_describe", "media_path": str(photo)},
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertIn("ok", data)
            self.assertTrue(data.get("job_id"))
            self.assertEqual(data.get("media_path"), str(photo))
            self.assertIn("result", data)
            self.assertIsInstance(data["result"], str)
            if data.get("ok"):
                self.assertEqual(data.get("status"), "completed")
                self.assertTrue(data["result"].strip())
            else:
                self.assertEqual(data.get("status"), "failed")
                err = str(data.get("error") or "")
                self.assertTrue(err.strip(), f"Failed /api/ai-media must return explicit error: {data}")
                self.assertIn("Vision/OCR", err)

            r_job = client.get(f"/api/ai-media/jobs/{data['job_id']}")
            self.assertEqual(r_job.status_code, 200)
            self.assertTrue(r_job.json().get("ok"))
            self.assertEqual(r_job.json()["job"]["media_path"], str(photo))


# =============================================================================
# F6: AI Copilot, LLM Providers & Key Routing (5 tests)
# =============================================================================


class TestF6AiCopilotAndProviders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f6_01_pollinations_live_completion_without_api_key(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f6_poll_") as tmp:
            res = run_isolated_json(
                """
import asyncio, json
from app.services.llm_providers import complete

async def main():
    txt = await complete(
        provider="pollinations",
        model="openai",
        prompt="Hãy viết đúng một câu tiếng Việt giới thiệu Thủ đô Hà Nội.",
        max_tokens=120,
        timeout=60.0,
    )
    print(json.dumps({"ok": True, "text": txt}, ensure_ascii=False))

asyncio.run(main())
""",
                Path(tmp),
                timeout=120,
            )
            self.assertTrue(res["ok"])
            self.assertGreater(len(res["text"].strip()), 5)

    def test_f6_02_gemini_2_5_not_downgraded_to_1_5(self):
        llm_src = (REPO_ROOT / "app" / "services" / "llm_providers.py").read_text(encoding="utf-8")
        self.assertNotIn('"gemini-1.5-flash"', llm_src)
        self.assertNotIn('"gemini-1.5-pro"', llm_src)

        with tempfile.TemporaryDirectory(prefix="inew_t1_f6_gem_") as tmp:
            res = run_isolated_json(
                """
import json
from app.services.llm_providers import DEFAULT_PROVIDER_MODELS, provider_meta
print(json.dumps({
    "default_gemini": DEFAULT_PROVIDER_MODELS["gemini"],
    "meta_default": provider_meta("gemini")["default_model"],
}))
""",
                Path(tmp),
            )
            self.assertEqual(res["default_gemini"], "gemini-2.5-flash")
            self.assertEqual(res["meta_default"], "gemini-2.5-flash")

    def test_f6_03_api_ai_action_summarize_keyless_fallback(self):
        with self.server.client(timeout=120.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/ai/action",
                json={
                    "action": "summarize",
                    "text": (
                        "Sáng nay tại Hà Nội, Bộ Giao thông Vận tải phối hợp Ủy ban nhân dân thành phố "
                        "tổ chức lễ thông xe tuyến đường sắt đô thị mới dài 12 km phục vụ hơn 50.000 lượt khách mỗi ngày."
                    ),
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertTrue(data.get("ok"))
            self.assertGreater(len(data.get("result", "").strip()), 10)
            self.assertNotIn("Chưa cấu hình API", data.get("result", ""))

    def test_f6_04_api_ai_script_scenes_returns_structured_scenes(self):
        news_script = (
            "Tại Hà Nội sáng nay, tuyến đường sắt đô thị mới chính thức vận hành thương mại. "
            "Hàng trăm người dân hào hứng trải nghiệm chuyến tàu đầu tiên kết nối khu vực phía Tây với trung tâm. "
            "Theo cơ quan quản lý, tuyến đường sẽ giúp giảm 30 phần trăm ùn tắc giờ cao điểm."
        )
        post_id = _insert_raw_post(
            self.server.db_path,
            title="Khai trương tuyến đường sắt đô thị Hà Nội",
            original_text=news_script,
        )
        with self.server.client(timeout=120.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/ai/script-scenes",
                json={"post_id": post_id, "script_text": news_script, "aspect_ratio": "9:16"},
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertTrue(data.get("ok"))
            scenes = data.get("scenes")
            self.assertIsInstance(scenes, list)
            self.assertGreaterEqual(len(scenes), 1)
            self.assertIn("scene_id", scenes[0])

    def test_f6_05_ai_models_purposes_and_key_router(self):
        with self.server.client() as client:
            self.server.login_admin(client)
            r_mod = client.get("/api/ai-models?provider=gemini")
            self.assertEqual(r_mod.status_code, 200)
            m_data = r_mod.json()
            self.assertTrue(m_data.get("ok"))
            self.assertIn("gemini-2.5-flash", m_data.get("models", []))

            r_pur = client.get("/api/ai-purposes")
            self.assertEqual(r_pur.status_code, 200)
            p_data = r_pur.json()
            self.assertTrue(p_data.get("ok"))
            self.assertGreater(len(p_data.get("purposes", [])), 0)

        with tempfile.TemporaryDirectory(prefix="inew_t1_f6_kr_") as tmp:
            res = run_isolated_json(
                """
import json
from app.init_db import init_db
from app.database import SessionLocal
from app.models import AiApiKey
from app.services.ai_key_router import resolve_candidates, test_ai_key, test_gemini_api_key

init_db()
cands = resolve_candidates("rewrite")
db = SessionLocal()
try:
    k = AiApiKey(provider="gemini", label="inactive-test", api_key_encrypted="AIzaInvalidShort", is_active=False)
    db.add(k)
    db.commit()
    db.refresh(k)
    inactive_ok = test_ai_key(k.id)
finally:
    db.close()

short_gem_ok = test_gemini_api_key("short_invalid")
print(json.dumps({
    "cands_count": len(cands),
    "providers": [c.get("provider") for c in cands],
    "inactive_ok": inactive_ok,
    "short_gem_ok": short_gem_ok,
}))
""",
                Path(tmp),
            )
            self.assertGreaterEqual(res["cands_count"], 1)
            self.assertIn("pollinations", res["providers"])
            self.assertFalse(res["inactive_ok"])
            self.assertFalse(res["short_gem_ok"])


# =============================================================================
# F7: Audio / VieNeu TTS & Voice Studio (5 tests)
# =============================================================================


class TestF7VoiceStudioAndTTS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f7_01_voice_status_profiles_and_preset_voices(self):
        with self.server.client() as client:
            self.server.login_admin(client)
            r_stat = client.get("/api/voice/status")
            self.assertEqual(r_stat.status_code, 200)
            stat = r_stat.json()
            self.assertIn("engine", stat)

            r_prof = client.get("/api/voice/profiles")
            self.assertEqual(r_prof.status_code, 200)
            pdata = r_prof.json()
            self.assertTrue(pdata.get("ok"))
            self.assertIsInstance(pdata.get("profiles"), list)

        with tempfile.TemporaryDirectory(prefix="inew_t1_f7_presets_") as tmp:
            res = run_isolated_json(
                """
import json
from app.services.voice_studio import list_preset_voices
voices = list_preset_voices()
keys = [v["key"] for v in voices]
print(json.dumps({"keys": keys}))
""",
                Path(tmp),
            )
            self.assertIn("edge:vi-VN-HoaiMyNeural", res["keys"])
            self.assertIn("edge:vi-VN-NamMinhNeural", res["keys"])

    def test_f7_02_voice_preview_synthesizes_valid_mp3(self):
        with self.server.client(timeout=60.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/voice/preview",
                json={
                    "voice_key": "edge:vi-VN-HoaiMyNeural",
                    "text": "Xin chào quý vị, đây là bản tin thời sự buổi sáng tại Hà Nội.",
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text[:300])
            self.assertIn("audio", resp.headers.get("content-type", "").lower())

            with tempfile.TemporaryDirectory(prefix="inew_t1_f7_prev_") as tmp:
                mp3 = Path(tmp) / "preview.mp3"
                mp3.write_bytes(resp.content)
                info = assert_valid_audio(mp3, min_duration=0.5, check_non_silent=True)
                self.assertGreater(info["duration"], 0.5)

    def test_f7_03_voice_job_completes_and_serves_valid_audio(self):
        with self.server.client(timeout=60.0) as client:
            self.server.login_admin(client)
            r_create = client.post(
                "/api/voice/jobs",
                json={
                    "text": "Bản tin cập nhật tình hình kinh tế và giao thông tại Thành phố Hồ Chí Minh.",
                    "voice_key": "edge:vi-VN-NamMinhNeural",
                },
            )
            self.assertEqual(r_create.status_code, 200, r_create.text[:300])
            job_id = r_create.json()["job_id"]

            status = ""
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                rj = client.get(f"/api/voice/jobs/{job_id}")
                self.assertEqual(rj.status_code, 200)
                status = rj.json()["job"]["status"]
                if status in ("done", "failed", "cancelled"):
                    break
                time.sleep(0.5)
            self.assertEqual(status, "done", f"VoiceJob #{job_id} ended with status={status}")

            r_audio = client.get(f"/api/voice/jobs/{job_id}/audio")
            self.assertEqual(r_audio.status_code, 200)
            with tempfile.TemporaryDirectory(prefix="inew_t1_f7_job_") as tmp:
                mp3 = Path(tmp) / f"job_{job_id}.mp3"
                mp3.write_bytes(r_audio.content)
                info = assert_valid_audio(mp3, min_duration=0.5, check_non_silent=True)
                self.assertGreater(info["duration"], 0.5)

    def test_f7_04_sea_g2p_and_vieneu_phonemize_text_no_attribute_error(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f7_g2p_") as tmp:
            res = run_isolated_json(
                """
import json
from sea_g2p import G2P
from vieneu_utils.phonemize_text import phonemize_text

g = G2P(lang="vi")
direct = g.convert("Xin chào Việt Nam")
ph = phonemize_text("Xin chào Việt Nam")
print(json.dumps({"direct": direct, "ph": ph}, ensure_ascii=False))
""",
                Path(tmp),
            )
            self.assertTrue(res["direct"].strip())
            self.assertTrue(res["ph"].strip())
            self.assertEqual(
                res["ph"],
                res["direct"],
                f"phonemize_text() did not invoke sea_g2p.G2P.convert() cleanly: ph={res['ph']!r} vs direct={res['direct']!r}",
            )

    def test_f7_05_voice_studio_synthesize_vieneu_writes_valid_audio(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f7_syn_") as tmp:
            out_mp3 = Path(tmp) / "vieneu_out.mp3"
            res = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file

out_p = Path({str(out_mp3)!r})
ok = asyncio.run(synthesize_to_file("Xin chào bản tin hôm nay", "vieneu:nu_mien_bac", out_p))
print(json.dumps({{"ok": ok, "exists": out_p.is_file(), "size": out_p.stat().st_size if out_p.is_file() else 0}}))
""",
                Path(tmp),
                timeout=90,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["exists"])
            self.assertGreater(res["size"], 0)
            assert_valid_audio(out_mp3, min_duration=0.4, check_non_silent=True)


# =============================================================================
# F8: Web Image Search & Google Flow / AI Image (5 tests)
# =============================================================================


class TestF8ImageSearchAndFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f8_01_web_image_search_bing_live_returns_http_urls(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f8_bing_") as tmp:
            res = run_isolated_json(
                """
import asyncio, json
from app.services.web_image_search import search_web_images

async def main():
    items = await search_web_images("Hà Nội", engine="bing", max_results=5)
    print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False))

asyncio.run(main())
""",
                Path(tmp),
                timeout=60,
            )
            self.assertGreaterEqual(res["count"], 1)
            for item in res["items"]:
                self.assertTrue(str(item.get("image_url", "")).startswith("http"))

    def test_f8_02_web_image_search_download_valid_image(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f8_dl_") as tmp:
            out_img = Path(tmp) / "downloaded_hanoi.jpg"
            res = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.services.web_image_search import search_web_images, download_image
from app.services.ai_image import validate_image_bytes

async def main():
    items = await search_web_images("Hà Nội", engine="bing", max_results=5)
    out_p = Path({str(out_img)!r})
    for it in items:
        url = it.get("image_url", "")
        if not url:
            continue
        ok = await download_image(url, str(out_p))
        if ok and out_p.is_file() and validate_image_bytes(out_p.read_bytes()):
            print(json.dumps({{"ok": True, "url": url}}))
            return
    print(json.dumps({{"ok": False, "url": ""}}))

asyncio.run(main())
""",
                Path(tmp),
                timeout=90,
            )
            self.assertTrue(res["ok"], "Failed to download a valid image from Bing search results")
            assert_valid_image(out_img, min_bytes=200)

    def test_f8_03_post_api_image_search_endpoint(self):
        with self.server.client(timeout=60.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/image-search",
                json={"query": "Hà Nội", "engines": ["bing"], "max_results": 3},
            )
            self.assertEqual(resp.status_code, 200, resp.text[:300])
            data = resp.json()
            self.assertTrue(data.get("success") or data.get("ok"))
            self.assertIsInstance(data.get("results"), list)
            self.assertGreaterEqual(len(data["results"]), 1)

    def test_f8_04_image_studio_generate_produces_valid_image(self):
        with self.server.client(timeout=120.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/image-studio/generate",
                json={
                    "prompt": "Hoan Kiem Lake in Hanoi at sunrise, realistic editorial photography",
                    "aspect_ratio": "9:16",
                    "engine": "pollinations",
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertTrue(data.get("ok"))
            saved = self.server.data_dir / "outputs" / "image_studio" / data["filename"]
            assert_valid_image(saved, min_bytes=500)

    def test_f8_05_flow_config_and_accounts_zero_contamination(self):
        bad_markers = ("custom_key_123", "EXPIRED_TOKEN", "@invalid_email")
        for cfg_path in (REPO_ROOT / "data" / "flow_config.json", REPO_ROOT / "app" / "data" / "flow_config.json"):
            self.assertTrue(cfg_path.is_file(), f"Missing {cfg_path}")
            raw_txt = cfg_path.read_text(encoding="utf-8")
            for marker in bad_markers:
                self.assertNotIn(marker, raw_txt, f"Dummy marker {marker!r} found in {cfg_path}")

        acc_path = REPO_ROOT / "data" / "flow_accounts.json"
        self.assertTrue(acc_path.is_file(), f"Missing {acc_path}")
        acc_data = json.loads(acc_path.read_text(encoding="utf-8"))
        accounts = acc_data.get("accounts", []) if isinstance(acc_data, dict) else acc_data
        bad_profiles = []
        for acc in accounts:
            prof = str(acc.get("chromeProfile", "")).replace("/", "\\").lower()
            if "app\\data\\flow_browser_profile" in prof:
                bad_profiles.append((acc.get("id"), acc.get("chromeProfile")))
        self.assertEqual(bad_profiles, [], f"Broken chromeProfile paths in flow_accounts.json: {bad_profiles}")


# =============================================================================
# F9: Video Production, Remix, Editor & Lip-Sync (5 tests)
# =============================================================================


class TestF9VideoProductionAndLipSync(unittest.TestCase):
    def test_f9_01_video_producer_create_title_card(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f9_tc_") as tmp:
            out_png = Path(tmp) / "title_card.png"
            res = run_isolated_json(
                f"""
import json
from pathlib import Path
from app.services.video_producer import create_title_card

p = create_title_card(
    "Tin nóng thời sự kinh tế Việt Nam",
    source_name="iNew News",
    width=1080,
    height=1920,
    theme="dark",
    output_path=Path({str(out_png)!r}),
)
print(json.dumps({{"path": str(p)}}))
""",
                Path(tmp),
            )
            w, h = assert_valid_image(Path(res["path"]), min_bytes=5000)
            self.assertEqual((w, h), (1080, 1920))

    def test_f9_02_video_producer_full_pipeline_produces_mp4_srt_capcut(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f9_full_") as tmp:
            photos = copy_sample_photos(Path(tmp) / "photos", count=2)
            photo_strs = [str(p) for p in photos]
            res = run_isolated_json(
                f"""
import asyncio, json
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost
from app.services.video_producer import produce_full_video_pipeline

init_db()
db = SessionLocal()
try:
    post = RawPost(title="Bản tin buổi sáng Hà Nội", original_text="Chào mừng quý vị đến với bản tin thời sự buổi sáng tại Hà Nội.")
    db.add(post)
    db.commit()
    db.refresh(post)
    pid = post.id
finally:
    db.close()

out = asyncio.run(produce_full_video_pipeline(
    post_id=pid,
    script_text="Chào mừng quý vị đến với bản tin thời sự buổi sáng tại Hà Nội với nhiều thông tin nổi bật.",
    media_paths={photo_strs!r},
    voice="edge:vi-VN-HoaiMyNeural",
    aspect_ratio="9:16",
))
print(json.dumps(out, default=str, ensure_ascii=False))
""",
                Path(tmp),
                timeout=180,
            )
            self.assertTrue(res.get("success"), f"produce_full_video_pipeline failed: {res}")
            mp4 = Path(res["file_path"])
            vinfo = assert_valid_video(mp4, require_audio=True, min_duration=1.0, check_non_silent=True)
            self.assertGreater(vinfo["duration"], 1.0)
            srt = Path(res["subtitles_srt"])
            assert_valid_srt(srt)
            capcut_doc = mp4.parent / "HUONG_DAN_CAPCUT.txt"
            self.assertTrue(capcut_doc.is_file(), f"Missing CapCut guide: {capcut_doc}")
            self.assertGreater(capcut_doc.stat().st_size, 50)

    def test_f9_03_video_remixer_execute_smart_remix_no_nameerror(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f9_remix_") as tmp:
            photos = copy_sample_photos(Path(tmp) / "data" / "raw_media", count=2)
            photo_strs = [str(p) for p in photos]
            res = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.init_db import init_db
from app.database import SessionLocal
from app.models import RawPost, MediaItem, MediaType
from app.services.video_remixer import execute_smart_video_remix

init_db()
db = SessionLocal()
try:
    post = RawPost(
        title="Remix tin thời sự",
        original_text="Bản tin nhanh cập nhật tình hình giao thông đô thị buổi sáng hôm nay.",
    )
    db.add(post)
    db.commit()
    db.refresh(post)
    for sp in {photo_strs!r}:
        p = Path(sp)
        db.add(MediaItem(raw_post_id=post.id, media_type=MediaType.PHOTO.value, file_path=str(p), file_size_bytes=p.stat().st_size))
    db.commit()
    pid = post.id
finally:
    db.close()

out = asyncio.run(execute_smart_video_remix(
    post_id=pid,
    language="vi",
    burn_subtitles=True,
    aspect_ratio="9:16",
    voice_key="edge:vi-VN-HoaiMyNeural",
))
print(json.dumps(out, default=str, ensure_ascii=False))
""",
                Path(tmp),
                timeout=180,
            )
            self.assertTrue(res.get("success") or res.get("ok"), f"execute_smart_video_remix failed: {res}")
            self.assertGreater(float(res.get("duration_seconds") or 0), 0.5)
            assert_valid_video(Path(res["video_path"]), require_audio=True, min_duration=1.0, check_non_silent=True)
            assert_valid_srt(Path(res["srt_path"]))

    def test_f9_04_video_editor_render_layered_video(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f9_ed_") as tmp:
            photo = copy_sample_photos(Path(tmp) / "photos", count=1)[0]
            out_mp4 = Path(tmp) / "layered_out.mp4"
            overlay_png = Path(tmp) / "overlay.png"
            audio_mp3 = Path(tmp) / "voice.mp3"
            res = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file
from app.services.video_editor_service import OverlayLayer, create_editor_overlay_graphic, render_layered_video

audio_p = Path({str(audio_mp3)!r})
ok_tts = asyncio.run(synthesize_to_file("Đây là bản tin thử nghiệm trình chỉnh sửa video nhiều lớp.", "edge:vi-VN-HoaiMyNeural", audio_p))
ov_p = create_editor_overlay_graphic(1080, 1920, header_text="TIN NÓNG", output_png=Path({str(overlay_png)!r}))
ol = OverlayLayer(png=str(ov_p), start=0.0, end=10.0, width=1080, height=1920)
out_p = render_layered_video(
    source_media=[{str(photo)!r}],
    voiceover_audio=str(audio_p),
    output_mp4=Path({str(out_mp4)!r}),
    aspect_ratio="9:16",
    layers=[{{"png": ol.png, "start": ol.start, "end": ol.end, "width": ol.width, "height": ol.height, "x": 0, "y": 0}}],
)
print(json.dumps({{"ok_tts": ok_tts, "out": str(out_p)}}))
""",
                Path(tmp),
                timeout=120,
            )
            self.assertTrue(res["ok_tts"])
            assert_valid_video(Path(res["out"]), require_audio=True, min_duration=1.0, check_non_silent=True)

    def test_f9_05_lipsync_render_talking_photo_clip(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f9_ls_") as tmp:
            photo = copy_sample_photos(Path(tmp) / "avatars", count=1)[0]
            audio_mp3 = Path(tmp) / "anchor.mp3"
            out_mp4 = Path(tmp) / "talking.mp4"
            res = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file
from app.services.lipsync_service import render_talking_photo_clip

audio_p = Path({str(audio_mp3)!r})
ok_tts = asyncio.run(synthesize_to_file("Xin chào, tôi là biên tập viên ảo của hệ thống iNew.", "edge:vi-VN-HoaiMyNeural", audio_p))
ok_clip = asyncio.run(render_talking_photo_clip({str(photo)!r}, str(audio_p), {str(out_mp4)!r}, width=720, height=1280))
print(json.dumps({{"ok_tts": ok_tts, "ok_clip": ok_clip}}))
""",
                Path(tmp),
                timeout=120,
            )
            self.assertTrue(res["ok_tts"])
            self.assertTrue(res["ok_clip"])
            assert_valid_video(out_mp4, require_audio=True, min_duration=1.0, check_non_silent=True)


# =============================================================================
# F10: Genuine Zero-Mock E2E Execution & Entrypoints (6 tests)
# =============================================================================


class TestF10EntrypointsAndHttpE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer(copy_db=False, entrypoint="uvicorn", startup_timeout=30.0)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_f10_01_main_entrypoint_honors_inew_env_vars(self):
        with IsolatedServer(copy_db=False, entrypoint="main", startup_timeout=35.0) as srv:
            self.assertNotEqual(srv.port, 8000)
            with srv.client() as client:
                r = client.get("/health/ready")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json().get("status"), "ready")
                self.assertEqual(r.json().get("database"), "ok")
            self.assertTrue(srv.db_path.is_file(), f"main.py did not create DB under INEW_DATA_DIR: {srv.db_path}")

    def test_f10_02_documented_start_app_python_entrypoint_hygiene(self):
        start_py = REPO_ROOT / "start_app.py"
        self.assertTrue(start_py.is_file())
        start_src = start_py.read_text(encoding="utf-8")
        ast.parse(start_src, filename=str(start_py))
        self.assertIn("dont_write_bytecode = True", start_src)
        self.assertIn('"-B"', start_src)
        self.assertIn('child_env["PYTHONDONTWRITEBYTECODE"] = "1"', start_src)
        self.assertIn("python start_app.py", (REPO_ROOT / "README.md").read_text(encoding="utf-8"))

    def test_f10_03_static_and_outputs_mount_under_isolated_root(self):
        copied = copy_sample_photos(self.server.data_dir / "outputs", count=1)[0]
        expected_bytes = copied.read_bytes()

        with self.server.client() as client:
            r_out = client.get(f"/outputs/{copied.name}")
            self.assertEqual(r_out.status_code, 200)
            self.assertEqual(r_out.content, expected_bytes)

            r_css = client.get("/static/css/app.css")
            self.assertEqual(r_css.status_code, 200)
            self.assertGreater(len(r_css.content), 100)

    def test_f10_04_http_produce_video_creates_db_record_and_downloadable_mp4(self):
        photos = copy_sample_photos(self.server.data_dir / "raw_media" / "f10_prod", count=2)
        post_id = _insert_raw_post(
            self.server.db_path,
            title="Video sản xuất qua HTTP API",
            original_text="Bản tin tổng hợp tình hình thời sự và giao thông buổi sáng tại Hà Nội.",
        )
        for ph in photos:
            _insert_media_item(self.server.db_path, post_id, ph, media_type="photo")

        with self.server.client(timeout=180.0) as client:
            self.server.login_admin(client)
            resp = client.post(
                "/api/produce-video",
                json={"post_id": post_id, "voice": "edge:vi-VN-HoaiMyNeural", "aspect_ratio": "9:16"},
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertTrue(data.get("success"), f"/api/produce-video failed: {data}")
            dl_url = data.get("download_url") or data.get("video_url")
            self.assertTrue(dl_url, f"Missing download_url in response: {data}")

            r_dl = client.get(dl_url)
            self.assertEqual(r_dl.status_code, 200)
            with tempfile.TemporaryDirectory(prefix="inew_t1_f10_mp4_") as tmp:
                dl_mp4 = Path(tmp) / "downloaded.mp4"
                dl_mp4.write_bytes(r_dl.content)
                assert_valid_video(dl_mp4, require_audio=True, min_duration=1.0, check_non_silent=True)

        conn = sqlite3.connect(str(self.server.db_path))
        try:
            row = conn.execute(
                "SELECT id, status, output_path FROM generated_videos WHERE raw_post_id = ? ORDER BY id DESC LIMIT 1",
                (post_id,),
            ).fetchone()
            self.assertIsNotNone(row, f"No GeneratedVideo row found for post_id={post_id}")
            self.assertEqual(row[1], "ready")
        finally:
            conn.close()

    def test_f10_05_http_publish_video_manual_pack_logs_publish(self):
        post_id = _insert_raw_post(
            self.server.db_path,
            title="Xuất bản gói thủ công YouTube",
            original_text="Bản tin ngắn sẵn sàng đăng tải YouTube Shorts.",
            status="approved",
            workflow_status="approved",
        )
        target_id = _insert_publish_target(
            self.server.db_path,
            platform="youtube",
            name="YouTube Shorts Test",
            target_id="yt_channel_test",
        )

        # Render a real valid MP4 inside isolated final_outputs/ using real copied photo + real TTS
        photo = copy_sample_photos(self.server.data_dir / "raw_media" / "f10_pub", count=1)[0]
        rel_video = "final_outputs/f10_pub_test.mp4"
        abs_video = self.server.data_dir / rel_video
        with tempfile.TemporaryDirectory(prefix="inew_t1_f10_prep_") as tmp:
            audio_p = Path(tmp) / "pub_voice.mp3"
            prep = run_isolated_json(
                f"""
import asyncio, json
from pathlib import Path
from app.services.voice_studio import synthesize_to_file
from app.services.lipsync_service import render_talking_photo_clip

audio_p = Path({str(audio_p)!r})
ok_tts = asyncio.run(synthesize_to_file("Bản tin xuất bản thử nghiệm.", "edge:vi-VN-HoaiMyNeural", audio_p))
ok_vid = asyncio.run(render_talking_photo_clip({str(photo)!r}, str(audio_p), {str(abs_video)!r}, width=720, height=1280))
print(json.dumps({{"ok_tts": ok_tts, "ok_vid": ok_vid}}))
""",
                Path(tmp),
                timeout=120,
            )
            self.assertTrue(prep["ok_tts"] and prep["ok_vid"])

        # Publication requires an explicit ready GeneratedVideo selection.  A
        # real MP4 on disk is not sufficient: the endpoint intentionally
        # rejects path-only requests so the selected library record can be
        # included in the human review fingerprint.
        conn = sqlite3.connect(str(self.server.db_path))
        try:
            cur = conn.execute(
                """
                INSERT INTO generated_videos (
                    raw_post_id, hook_title, file_path, duration_seconds,
                    voice_used, status, mode, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'ready', 'manual', datetime('now'), datetime('now'))
                """,
                (post_id, "Xuất bản gói thủ công YouTube", rel_video, 1.0, "edge:vi-VN-HoaiMyNeural"),
            )
            video_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        with self.server.client() as client:
            self.server.login_admin(client)
            post_resp = client.get(f"/api/posts/{post_id}")
            self.assertEqual(post_resp.status_code, 200, post_resp.text[:400])
            payload = {
                "post_id": post_id,
                "video_id": video_id,
                "video_rel_path": rel_video,
                "target_ids": [target_id],
                "editorial_revision": post_resp.json()["post"]["revision"],
            }
            review_resp = client.post("/api/publish-video/preflight", json=payload)
            self.assertEqual(review_resp.status_code, 200, review_resp.text[:400])
            payload["review_token"] = review_resp.json()["review_token"]
            resp = client.post(
                "/api/publish-video",
                json=payload,
            )
            self.assertEqual(resp.status_code, 200, resp.text[:400])
            data = resp.json()
            self.assertTrue(data.get("ok"))
            results = data.get("results", [])
            self.assertGreaterEqual(len(results), 1)
            self.assertEqual(results[0].get("status"), "manual_ready")

        conn = sqlite3.connect(str(self.server.db_path))
        try:
            row = conn.execute(
                "SELECT status, external_post_id FROM publish_logs WHERE raw_post_id = ? AND publish_target_id = ?",
                (post_id, target_id),
            ).fetchone()
            self.assertIsNotNone(row, "Expected PublishLog row after /api/publish-video")
            self.assertEqual(row[0], "manual_ready")
        finally:
            conn.close()

    def test_f10_06_clean_voiceover_script_strips_markdown_markers(self):
        with tempfile.TemporaryDirectory(prefix="inew_t1_f10_cv_") as tmp:
            res = run_isolated_json(
                """
import json
from app.services.voice_studio import clean_voiceover_script

raw = (
    "HÌNH ẢNH GỢI Ý: Toàn cảnh cầu Nhật Tân lúc bình minh\\n"
    "**LỜI BÌNH:** Xin chào quý vị đến với bản tin thời sự buổi sáng!\\n"
    "CAMERA: Quay toàn cảnh phố cổ Hà Nội\\n"
    "#tintuc #hanoi"
)
cleaned = clean_voiceover_script(raw)
print(json.dumps({"cleaned": cleaned}, ensure_ascii=False))
""",
                Path(tmp),
            )
            self.assertIn("Xin chào quý vị", res["cleaned"])
            self.assertNotIn("**", res["cleaned"])
            self.assertNotIn("HÌNH ẢNH GỢI Ý", res["cleaned"])
            self.assertNotIn("CAMERA", res["cleaned"])
            self.assertNotIn("#tintuc", res["cleaned"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
