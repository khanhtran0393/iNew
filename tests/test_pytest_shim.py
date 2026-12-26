import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TestPytestNoBytecodeOption(unittest.TestCase):
    def test_dash_b_option_prevents_project_module_bytecode(self):
        """The pytest shim's -B option must prevent imported modules writing .pyc files."""
        with tempfile.TemporaryDirectory(prefix="inew_pytest_no_bytecode_") as directory:
            project = Path(directory)
            (project / "module_to_import.py").write_text("VALUE = 1\n", encoding="utf-8")
            (project / "test_import_target.py").write_text(
                "import module_to_import\n\n"
                "def test_target_imports():\n"
                "    assert module_to_import.VALUE == 1\n",
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.pop("PYTHONDONTWRITEBYTECODE", None)
            inherited_path = environment.get("PYTHONPATH", "")
            environment["PYTHONPATH"] = os.pathsep.join(
                value for value in (str(ROOT), inherited_path) if value
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "pytest_shim",
                    "-B",
                    "--confcutdir",
                    str(project),
                    str(project / "test_import_target.py"),
                ],
                cwd=project,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            caches = list(project.rglob("*.pyc"))
            self.assertEqual(caches, [], f"pytest -B wrote bytecode files: {caches}")


if __name__ == "__main__":
    unittest.main()
