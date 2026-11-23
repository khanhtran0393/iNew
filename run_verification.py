#!/usr/bin/env python3
# run_verification.py - Master Clean-Room Verification Runner
import sys
sys.dont_write_bytecode = True
import os
import shutil
import unittest
from pathlib import Path

# 1. Ép buộc không sinh bytecode
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["FASTAPI_ENV"] = "test"
os.environ["DATABASE_URL"] = "sqlite:///data/ak_news.db"

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

def cleanup_transient_pyc():
    """Tự động dọn dẹp các tệp byte-compiled nếu phát sinh trong phiên test"""
    deleted_pyc = 0
    deleted_dirs = 0
    EXCLUDED_DIRS = {".venv", "dist", "build", "iNew.exe_extracted", "_disasm", ".git", ".agents"}

    for root, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        rel_parts = Path(os.path.relpath(root, ROOT_DIR)).parts
        if any(part in EXCLUDED_DIRS for part in rel_parts):
            continue

        for f in files:
            if f.endswith(".pyc"):
                try:
                    os.remove(os.path.join(root, f))
                    deleted_pyc += 1
                except Exception:
                    pass
        for d in list(dirs):
            if d == "__pycache__":
                try:
                    shutil.rmtree(os.path.join(root, d))
                    deleted_dirs += 1
                    dirs.remove(d)
                except Exception:
                    pass
    if deleted_pyc or deleted_dirs:
        print(f"[*] Clean-Room Guard: Đã dọn dẹp {deleted_pyc} tệp .pyc và {deleted_dirs} thư mục __pycache__.")

def main():
    print("=" * 80)
    print("      INEW PRODUCTION UPGRADE — CLEAN-ROOM VERIFICATION TEST SUITE")
    print("=" * 80)
    print(f"Working Directory: {ROOT_DIR}")
    print(f"Python Runtime:    {sys.executable} (v{sys.version.split()[0]})")
    print("-" * 80)

    # Dọn dẹp sạch sẽ trước khi chạy
    cleanup_transient_pyc()

    # Nạp và chạy test suite từ thư mục tests/
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir="tests", pattern="test_*.py")

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    # Dọn dẹp sạch sẽ sau phiên test
    cleanup_transient_pyc()

    # Khẳng định lại các cổng chốt Clean-Room
    print("-" * 80)
    print("Kiểm định cổng chốt Clean-Room Guard...")
    from tests.test_cleanroom_symmetry import TestCleanRoomSymmetry
    clean_test = TestCleanRoomSymmetry()
    clean_test.test_zero_pyc_files()
    clean_test.test_app_and_source_app_symmetry()

    from tests.test_ref_mode_absence import TestRefModeAbsence
    ref_test = TestRefModeAbsence()
    ref_test.test_frontend_templates_and_js_no_ref_mode()
    ref_test.test_flow_service_default_config_no_ref_mode()
    ref_test.test_json_config_files_no_ref_mode()

    if result.wasSuccessful():
        print("\n" + "=" * 80)
        print("  🎉 100% CÁC BÀI TEST TỰ ĐỘNG ĐÃ VƯỢT QUA VỚI EXIT CODE 0!")
        print("  HỆ THỐNG ĐÃ ĐẠT CHUẨN SẴN SÀNG CHO MÔI TRƯỜNG PRODUCTION.")
        print("=" * 80)
        sys.exit(0)
    else:
        print("\n" + "=" * 80)
        print("  [!] CÓ BÀI TEST THẤT BẠI. XIN VUI LÒNG KIỂM TRA LẠI MÃ NGUỒN.")
        print("=" * 80)
        sys.exit(1)

if __name__ == "__main__":
    main()
