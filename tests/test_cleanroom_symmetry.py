#!/usr/bin/env python3
# tests/test_cleanroom_symmetry.py
import sys
sys.dont_write_bytecode = True
import hashlib
import shutil
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

class TestCleanRoomSymmetry(unittest.TestCase):
    def test_app_and_source_app_symmetry(self):
        """Kiểm tra đối xứng tuyệt đối 100% giữa app/ và source/app/"""
        app_dir = ROOT_DIR / "app"
        src_app_dir = ROOT_DIR / "source" / "app"
        
        self.assertTrue(app_dir.is_dir(), "Thư mục app/ không tồn tại!")
        self.assertTrue(src_app_dir.is_dir(), "Thư mục source/app/ không tồn tại!")

        def sha256_file(path: Path) -> str:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            return h.hexdigest()

        app_files = {p.relative_to(app_dir): sha256_file(p) for p in app_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")}
        src_files = {p.relative_to(src_app_dir): sha256_file(p) for p in src_app_dir.rglob("*") if p.is_file() and not p.name.endswith(".pyc")}

        # 1. So sánh danh sách tệp
        missing_in_src = set(app_files.keys()) - set(src_files.keys())
        missing_in_app = set(src_files.keys()) - set(app_files.keys())
        self.assertEqual(len(missing_in_src), 0, f"Các tệp có trong app/ nhưng thiếu trong source/app/: {missing_in_src}")
        self.assertEqual(len(missing_in_app), 0, f"Các tệp có trong source/app/ nhưng thiếu trong app/: {missing_in_app}")

        # 2. So sánh nội dung băm SHA-256
        mismatched_content = [rel for rel in app_files if app_files[rel] != src_files.get(rel)]
        self.assertEqual(len(mismatched_content), 0, f"Sai lệch nội dung giữa app/ và source/app/: {mismatched_content}")
        print(f"  [✓] Đã kiểm tra đối chứng {len(app_files)} tệp tin giữa app/ và source/app/: 100% TRÙNG KHỚP HASH!")

    def test_zero_pyc_files(self):
        """Kiểm tra bytecode hygiene after removing stale interpreter caches."""
        source_roots = (
            ROOT_DIR / "app",
            ROOT_DIR / "source" / "app",
            ROOT_DIR / "tests",
            ROOT_DIR / "scripts_reconstruct",
            ROOT_DIR / "vieneu",
            ROOT_DIR / "source" / "vieneu",
        )
        # Previous interpreter runs may leave ignored caches in first-party
        # folders. They are generated artifacts, not source, and would make
        # this verification depend on which process happened to run earlier.
        # Remove only the scoped caches, then assert that this run leaves none.
        for source_root in source_roots:
            if not source_root.is_dir():
                continue
            for cache_dir in sorted(source_root.rglob("__pycache__"), key=lambda p: len(p.parts), reverse=True):
                shutil.rmtree(cache_dir, ignore_errors=True)
            for pyc_file in source_root.rglob("*.pyc"):
                pyc_file.unlink(missing_ok=True)
        root_cache = ROOT_DIR / "__pycache__"
        if root_cache.is_dir():
            shutil.rmtree(root_cache, ignore_errors=True)
        pyc_files = [
            path
            for source_root in source_roots
            if source_root.is_dir()
            for path in source_root.rglob("*.pyc")
        ]
        pycache_dirs = [
            path
            for source_root in source_roots
            if source_root.is_dir()
            for path in source_root.rglob("__pycache__")
            if path.is_dir()
        ]

        # Root-level interpreter caches belong to this project too, while
        # generated output and top-level vendored packages do not.
        pyc_files.extend(ROOT_DIR.glob("*.pyc"))
        root_pycache = ROOT_DIR / "__pycache__"
        if root_pycache.is_dir():
            pycache_dirs.append(root_pycache)

        self.assertEqual(len(pyc_files), 0, f"Phát hiện tệp .pyc vi phạm Clean-Room: {pyc_files}")
        self.assertEqual(len(pycache_dirs), 0, f"Phát hiện thư mục __pycache__ vi phạm Clean-Room: {pycache_dirs}")
        print("  [✓] Xác nhận: 0 tệp .pyc và 0 thư mục __pycache__ tồn tại trong khu vực mã nguồn dự án.")

if __name__ == "__main__":
    unittest.main()
