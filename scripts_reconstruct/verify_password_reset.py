"""Launch the real app on a SQLite backup and verify its browser password flows."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_user_deletion import UserDeletionTests

fixture = UserDeletionTests
try:
    fixture.setUpClass()
    env = fixture.env.copy()
    output = ROOT / "output" / "password-reset-fix"
    output.mkdir(parents=True, exist_ok=True)
    env.update({"INEW_TEST_BASE_URL": fixture.base_url, "INEW_TEST_USERNAME": fixture.username,
                "INEW_TEST_PASSWORD": fixture.password, "INEW_TEST_OUTPUT": str(output)})
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node runtime unavailable")
    subprocess.run([node, str(ROOT / "scripts_reconstruct" / "verify_password_reset.cjs")],
                   cwd=ROOT, env=env, check=True, timeout=180)
finally:
    fixture.doClassCleanups()
