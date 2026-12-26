"""Read-only integration checks for the real packaging guard CLI.

No application process, database import, installer, or model runtime is started.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "scripts_reconstruct" / "build_integrated_106.py"


class GuardCliTests(unittest.TestCase):
    def call(self, *args):
        self.assertTrue(ENTRY.is_file(), "guarded packaging entry point is missing")
        return subprocess.run([sys.executable, "-B", str(ENTRY), *args], cwd=ROOT,
                              text=True, capture_output=True, check=False)

    def test_preflight_defaults_to_unresolved_and_cannot_build(self):
        result = self.call("preflight")
        self.assertEqual(result.returncode, 2, result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["runtime_mode"], "unresolved")
        self.assertFalse(body["build_allowed"])
        self.assertIn("runtime-choice-required", body["blockers"])
        self.assertEqual(body["baseline"]["product_version"], "1.0.6.0")

    def test_build_requires_provenance_evidence_before_any_output(self):
        result = self.call("build", "--evidence", str(ROOT / "output" / "integration-1.0.6" /
                                                     "missing-packaging-evidence.json"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("evidence", result.stderr.lower())

    def test_preflight_selected_source_reports_known_native_parity_limit(self):
        result = self.call("preflight", "--runtime-mode", "reconstructed")
        self.assertIn(result.returncode, (0, 2), result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["runtime_mode"], "reconstructed")
        self.assertIn("reconstructed-source-is-not-original-native-parity", body["limitations"])
        self.assertIn("only-declared-public-cpu-models-are-in-scope-other-models-not-included", body["limitations"])
        self.assertEqual(len(body["source_manifest_sha256"]), 64)
        self.assertTrue(body["tools"]["pyinstaller"]["available"])

    def test_stale_source_evidence_is_rejected_before_build(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        report, files = core.preflight(ROOT, "reconstructed")
        self.assertTrue(files)
        evidence = core.evidence_from(report)
        evidence["source_manifest_sha256"] = "0" * 64
        # This calls the real build guard against the actual source manifest.
        if report["blockers"]:
            with self.assertRaises(core.BuildError):
                core.validate_evidence(evidence, report)
        else:
            with self.assertRaisesRegex(core.BuildError, "source_manifest_sha256"):
                core.validate_evidence(evidence, report)

    def test_source_inventory_excludes_real_user_configuration_and_data(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        files = core.source_files(ROOT)
        paths = {entry["path"] for entry in files}
        self.assertNotIn(".env", paths)
        self.assertFalse(any(path.lower().startswith(("data/", ".venv/", "output/")) for path in paths))
        self.assertIn("ffmpeg/ffmpeg.exe", paths)
        self.assertIn("sea_g2p/sea_g2p.bin", paths)
        self.assertTrue("trafilatura/data/tei_corpus.dtd" in paths,
                        "vendor resource data must survive the user-data exclusion policy")

    def test_vendor_session_code_is_not_treated_as_user_sessions(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        self.assertFalse(core.private_path("anthropic/resources/beta/sessions/__init__.py"))
        self.assertFalse(core.private_path("telethon/sessions/sqlite.py"))
        self.assertFalse(core.private_path("telethon/sessions/__init__.py"))
        self.assertFalse(core.private_path("trafilatura/data/tei_corpus.dtd"))
        self.assertTrue(core.private_path("sessions/account.session"))
        self.assertTrue(core.private_path("data/ak_news.db"))

    def test_model_manifest_cannot_be_omitted_from_provenance(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        validator = getattr(core, "validate_models", None)
        self.assertTrue(callable(validator), "declared public-model validator is missing")
        files = [entry for entry in core.source_files(ROOT)
                 if entry["path"] != "models/MODEL-MANIFEST.json"]
        with self.assertRaises(core.BuildError):
            validator(ROOT, files)

    def test_tampered_real_model_fingerprint_is_rejected(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        files = core.source_files(ROOT)
        entry = next(item for item in files if item["path"] ==
                     "models/vieneu-v3-turbo/onnx_update/vieneu_prefill.onnx")
        entry["sha256"] = "0" * 64
        with self.assertRaisesRegex(core.BuildError, "bytes/SHA256 mismatch"):
            core.validate_models(ROOT, files)

    def test_official_audio_wheel_names_resolve_with_normalized_metadata(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        packages = core.toolchain(ROOT)["pyinstaller"]["runtime_packages"]
        self.assertEqual(packages["soundfile"], "0.13.1")
        self.assertEqual(packages["kaldi-native-fbank"], "1.22.5")

    def test_generated_launcher_uses_the_same_configured_port_as_backend(self):
        sys.path.insert(0, str(ENTRY.parent / "packaging106"))
        import core
        source = (ROOT / "scripts_reconstruct" / "iNewLauncher.cs").read_text(encoding="utf-8-sig")
        generated = core.render_launcher(source, "iNewRuntime.exe", "test-build")
        self.assertIn('foreach (string variable in new string[] { "INEW_PORT", "PORT" })', generated)
        self.assertIn('"127.0.0.1", LauncherPort', generated)
        self.assertIn('"http://127.0.0.1:" + LauncherPort', generated)
        self.assertIn('start.EnvironmentVariables["INEW_PORT"] = LauncherPort', generated)
        self.assertIn('start.EnvironmentVariables["PORT"] = LauncherPort', generated)
        self.assertNotIn('Port 8000 is occupied', generated)
        self.assertNotIn('Cổng 8000 đang', generated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
