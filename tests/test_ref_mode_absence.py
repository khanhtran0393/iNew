#!/usr/bin/env python3
# tests/test_ref_mode_absence.py
import sys
sys.dont_write_bytecode = True
import os
import re
import json
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

class TestRefModeAbsence(unittest.TestCase):
    def test_frontend_templates_and_js_no_ref_mode(self):
        """Kiểm tra toàn bộ template và JS không còn bất kỳ dấu vết UI của Chế Độ Ref hoặc Tag Ref"""
        target_dirs = [
            ROOT_DIR / "app" / "web" / "templates",
            ROOT_DIR / "app" / "web" / "static" / "js",
            ROOT_DIR / "source" / "app" / "web" / "templates",
            ROOT_DIR / "source" / "app" / "web" / "static" / "js"
        ]
        banned_patterns = [
            r"cfg-ref-mode",
            r"Chế\s*Độ\s*Ref",
            r"\[tên-ref\]",
            r"@tên-ref",
            r"Mọi dòng dính tất cả ref"
        ]

        violations = []
        for d in target_dirs:
            if not d.exists():
                continue
            for p in d.rglob("*"):
                if p.is_file() and p.suffix in (".html", ".js"):
                    text = p.read_text(encoding="utf-8", errors="ignore")
                    for pat in banned_patterns:
                        if re.search(pat, text, re.IGNORECASE):
                            violations.append((str(p.relative_to(ROOT_DIR)), pat))

        self.assertEqual(len(violations), 0, f"Phát hiện dấu vết UI Chế Độ Ref hoặc Tag Ref chưa xóa bỏ: {violations}")
        print("  [✓] Giao diện người dùng: 100% không còn Chế Độ Ref hoặc hướng dẫn tag [tên-ref]/@tên-ref.")

    def test_flow_service_default_config_no_ref_mode(self):
        """Kiểm tra cấu hình mặc định flow_service.DEFAULT_CONFIG không còn refMode"""
        from app.services.flow_service import DEFAULT_CONFIG as app_cfg, get_flow_config
        self.assertNotIn("refMode", app_cfg, "DEFAULT_CONFIG trong app/services/flow_service.py vẫn chứa refMode!")
        
        cfg = get_flow_config()
        self.assertNotIn("refMode", cfg, "get_flow_config() vẫn trả về refMode!")
        print("  [✓] Backend config: flow_service.DEFAULT_CONFIG và get_flow_config() không còn refMode.")

    def test_json_config_files_no_ref_mode(self):
        """Kiểm tra toàn bộ tệp flow_config.json không còn khóa refMode"""
        config_files = [
            ROOT_DIR / "app" / "data" / "flow_config.json",
            ROOT_DIR / "data" / "flow_config.json",
            ROOT_DIR / "source" / "app" / "data" / "flow_config.json",
            ROOT_DIR / "source" / "data" / "flow_config.json"
        ]
        for cfg_path in config_files:
            if cfg_path.exists():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertNotIn("refMode", data, f"Tệp {cfg_path} vẫn chứa khóa refMode!")
        print("  [✓] Tệp JSON: Tất cả flow_config.json đã loại bỏ sạch sẽ refMode.")

    def test_prompt_integrity_with_brackets_and_mentions(self):
        """Kiểm tra backend bảo toàn 100% prompt chứa ngoặc vuông, ký tự @ và ký tự đặc biệt"""
        from app.services.flow_browser import build_image_payload
        test_prompt = "Tin nóng đặc biệt [bản-tin-1] với sự kiện @hàng_không lúc 12:00 & thời tiết giông lốc #hanoi!"
        payload = build_image_payload(test_prompt, "proj_test_123", "cap_token_xyz", 1)
        extracted = payload[1][0][8][0][0][0]
        self.assertEqual(extracted, test_prompt, "Prompt bị biến dạng hoặc cắt xén khi đóng gói payload!")
        print(f"  [✓] Bảo toàn Prompt: Chuỗi chứa '[...]', '@' được giữ nguyên vẹn 100%.")

if __name__ == "__main__":
    unittest.main()
