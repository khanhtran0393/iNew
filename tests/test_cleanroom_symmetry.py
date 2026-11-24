#!/usr/bin/env python3
# tests/test_cleanroom_symmetry.py
import os
import sys
sys.dont_write_bytecode = True
import hashlib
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
        """Kiểm tra tuyệt đối 0 tệp .pyc và 0 thư mục __pycache__ trong khu vực mã nguồn"""
        pyc_files = []
        pycache_dirs = []

        EXCLUDED_DIRS = {".venv", "dist", "build", "iNew.exe_extracted", "_disasm", ".git", ".agents"}

        for root, dirs, files in os.walk(ROOT_DIR):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
            rel_parts = Path(os.path.relpath(root, ROOT_DIR)).parts
            if any(part in EXCLUDED_DIRS for part in rel_parts):
                continue

            for f in files:
                if f.endswith(".pyc"):
                    pyc_files.append(os.path.join(root, f))
            for d in list(dirs):
                if d == "__pycache__":
                    pycache_dirs.append(os.path.join(root, d))

        self.assertEqual(len(pyc_files), 0, f"Phát hiện tệp .pyc vi phạm Clean-Room: {pyc_files}")
        self.assertEqual(len(pycache_dirs), 0, f"Phát hiện thư mục __pycache__ vi phạm Clean-Room: {pycache_dirs}")
        print("  [✓] Xác nhận: 0 tệp .pyc và 0 thư mục __pycache__ tồn tại trong khu vực mã nguồn dự án.")

if __name__ == "__main__":
    unittest.main()
