"""Build tooling only: never imports the application or starts its services."""
from __future__ import annotations

import argparse
import ast
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone

VERSION = "1.0.6"
PE_VERSION = "1.0.6.0"
SCHEMA = "inew-integrated-packaging-evidence/v1"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODES = ("unresolved", "reconstructed", "original-sidecar")
LIMITATIONS = ["reconstructed-source-is-not-original-native-parity",
               "vieneu-supported-cpu-v3-turbo-path-other-native-modes-not-validated",
               "only-declared-public-cpu-models-are-in-scope-other-models-not-included",
               "external-ai-provider-configuration-and-readiness-not-validated"]
AUDIO_PINS = {"soundfile": "0.13.1", "kaldi-native-fbank": "1.22.5"}
PRIVATE_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".cache"}
USER_DIRS = {"data", "logs", "sessions", "flow_browser_profile", "flow_login_tmp"}
PRIVATE_NAMES = {".env", ".env.bak", ".secret_key", ".install_id", "license.json",
                 "license_state.json", "flow_accounts.json", "flow_config.json",
                 "desktop.json", "credentials.json", "token.json", "pyvenv.cfg"}


class BuildError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def private_path(relative: str) -> bool:
    parts = PurePosixPath(relative.replace("\\", "/")).parts
    lowered = [part.lower() for part in parts]
    if lowered and (lowered[0] in USER_DIRS or
                    (len(lowered) > 1 and lowered[0] == "app" and lowered[1] in USER_DIRS)):
        return True
    if any(part in PRIVATE_DIRS for part in lowered) or (lowered and (
            lowered[0].startswith("flow_login_tmp_") or
            (len(lowered) > 1 and lowered[0] == "app" and lowered[1].startswith("flow_login_tmp_")))):
        return True
    name = lowered[-1] if lowered else ""
    return (name in PRIVATE_NAMES or name.startswith(".env.") or
            name.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".session",
                           ".session-journal", ".pyc", ".pyo", ".log")))


def windows_file_version(path: Path) -> str | None:
    if os.name != "nt" or not path.is_file():
        return None
    class FixedInfo(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint32) for name in (
            "signature", "struct_version", "file_ms", "file_ls", "product_ms", "product_ls",
            "flags_mask", "flags", "os", "type", "subtype", "date_ms", "date_ls")]
    api = ctypes.windll.version
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, buffer):
        return None
    pointer = ctypes.c_void_p()
    length = ctypes.c_uint()
    if not api.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
        return None
    info = ctypes.cast(pointer, ctypes.POINTER(FixedInfo)).contents
    return ".".join(map(str, (info.product_ms >> 16, info.product_ms & 65535,
                              info.product_ls >> 16, info.product_ls & 65535)))


def require_relative(value: str) -> str:
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") or ":" in part
                                                 for part in path.parts):
        raise BuildError("Runtime paths must be safe paths relative to the prepared runtime.")
    return path.as_posix()


def checked_files(directory: Path, *, reject_private: bool, scope: str = "",
                  exclusions: list | None = None) -> list[dict]:
    def linked(path):
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()) or (
            os.name == "nt" and path.lstat().st_file_attributes & 0x400)
    if not directory.is_dir() or linked(directory):
        raise BuildError(f"Runtime/source directory is absent or linked: {directory}")
    result = []
    for parent, directories, names in os.walk(directory, followlinks=False):
        for name in list(directories):
            item = Path(parent) / name
            relative = item.relative_to(directory).as_posix()
            if linked(item):
                raise BuildError(f"Linked/reparse runtime content is forbidden: {relative}")
            if private_path(f"{scope}/{relative}" if scope else relative):
                if reject_private:
                    raise BuildError(f"Private/user/runtime-cache directory is forbidden: {relative}")
                directories.remove(name)
                if exclusions is not None:
                    exclusions.append({"path": f"{scope}/{relative}" if scope else relative,
                                       "kind": "directory", "reason": "private-or-cache"})
        for name in names:
            item = Path(parent) / name
            relative = item.relative_to(directory).as_posix()
            if linked(item):
                raise BuildError(f"Linked/reparse runtime content is forbidden: {relative}")
            if private_path(f"{scope}/{relative}" if scope else relative):
                if reject_private:
                    raise BuildError(f"Private/user/runtime-cache content is forbidden: {relative}")
                if exclusions is not None:
                    exclusions.append({"path": f"{scope}/{relative}" if scope else relative,
                                       "kind": "file", "reason": "private-or-cache"})
                continue
            result.append({"path": relative, "size": item.stat().st_size, "sha256": sha256(item)})
    return sorted(result, key=lambda entry: entry["path"])


def source_files(root: Path, exclusions: list | None = None) -> list[dict]:
    directories = {"app", "ffmpeg", "google", "_soundfile_data", "models"}
    for child in root.iterdir():
        if child.is_dir() and not child.name.startswith(".") and (
                (child / "__init__.py").is_file() or child.name.endswith(".libs")):
            directories.add(child.name)
    result = []
    for name in sorted(directories):
        directory = root / name
        if directory.is_dir():
            for entry in checked_files(directory, reject_private=name == "models", scope=name, exclusions=exclusions):
                relative = f"{name}/{entry['path']}"
                if not private_path(relative):
                    result.append({**entry, "path": relative})
    extras = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in (".pyd", ".dll")]
    extras += [root / "scripts_reconstruct" / "iNewLauncher.cs",
               root / "scripts_reconstruct" / "build_integrated_106.py"]
    extras += [p for p in HERE.iterdir() if p.is_file() and p.name != "test_guards.py"]
    for path in extras:
        if path.is_file():
            result.append({"path": path.relative_to(root).as_posix(), "size": path.stat().st_size,
                           "sha256": sha256(path)})
    return sorted(result, key=lambda entry: entry["path"])


def validate_models(root: Path, inventory: list[dict]) -> dict:
    """Check the complete declared public model set; never read a developer cache."""
    manifest_path = "models/MODEL-MANIFEST.json"
    actual = {entry["path"]: entry for entry in inventory if entry["path"].startswith("models/")}
    if manifest_path not in actual:
        raise BuildError("models/MODEL-MANIFEST.json is required in the source/package provenance inventory.")
    raw = (root / manifest_path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != actual[manifest_path]["sha256"]:
        raise BuildError("Public-model manifest changed after its input fingerprint was collected.")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise BuildError("Public-model manifest must be a JSON object.")
    if manifest.get("schema_version") != 1:
        raise BuildError("Unsupported public-model manifest schema.")
    groups = manifest.get("models")
    declarations = manifest.get("files")
    if not isinstance(groups, list) or not isinstance(declarations, list) or not declarations:
        raise BuildError("Public-model manifest must declare model identities and every file.")
    if any(not isinstance(entry, dict) for entry in groups + declarations):
        raise BuildError("Public-model identities and file entries must be JSON objects.")
    directories = {require_relative(model.get("directory", "")): model for model in groups}
    if set(directories) != {"models/vieneu-v3-turbo", "models/moss-codec"} or len(groups) != 2:
        raise BuildError("Only the declared VieNeu CPU v3 Turbo and MOSS codec model directories are permitted.")
    for directory, model in directories.items():
        if model.get("license") != "Apache-2.0" or not model.get("repo_id") or not re.fullmatch(
                r"[0-9a-fA-F]{40,64}", str(model.get("revision", ""))):
            raise BuildError(f"Model {directory} requires explicit public repository, immutable revision and license.")
    expected = set()
    kinds = {directory: set() for directory in directories}
    weight_count = 0
    for entry in declarations:
        path = require_relative(entry.get("path", ""))
        parent = next((directory for directory in directories if path.startswith(directory + "/")), None)
        kind = entry.get("kind")
        if parent is None or private_path(path) or path in expected or kind not in (
                "weight", "model_card", "license", "license_notice"):
            raise BuildError(f"Invalid, duplicate, private or out-of-scope public-model declaration: {path}")
        if not entry.get("repo_id") or not entry.get("revision"):
            raise BuildError(f"Model file lacks source provenance: {path}")
        if kind in ("weight", "model_card"):
            if not entry.get("repo_filename"):
                raise BuildError(f"Repository weight/card path is missing: {path}")
            require_relative(entry["repo_filename"])
        elif entry.get("repo_filename") is not None:
            require_relative(entry["repo_filename"])
        elif not entry.get("origin"):
            raise BuildError(f"License/notice requires its explicit external or local-notice origin: {path}")
        size = entry.get("bytes")
        digest = entry.get("sha256")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0 or not re.fullmatch(
                r"[0-9a-f]{64}", str(digest)):
            raise BuildError(f"Model file lacks an exact positive byte count and SHA256: {path}")
        observed = actual.get(path)
        if observed is None or (observed["size"], observed["sha256"]) != (size, digest):
            raise BuildError(f"Public-model bytes/SHA256 mismatch or missing file: {path}")
        if kind == "weight":
            model = directories[parent]
            if (entry["repo_id"], entry["revision"]) != (model["repo_id"], model["revision"]):
                raise BuildError(f"Weight revision differs from its declared model: {path}")
            weight_count += 1
        kinds[parent].add(kind)
        expected.add(path)
    if set(actual) != expected | {manifest_path}:
        unexpected = sorted(set(actual) - expected - {manifest_path})
        raise BuildError("Undeclared files in public model staging: " + ", ".join(unexpected))
    totals = manifest.get("totals", {})
    if totals.get("files") != len(declarations) or totals.get("bytes") != sum(entry["bytes"] for entry in declarations):
        raise BuildError("Public-model manifest totals do not match its file declarations.")
    for directory, present_kinds in kinds.items():
        if not {"weight", "model_card", "license", "license_notice"}.issubset(present_kinds):
            raise BuildError(f"Model cards, full license and notice are required for {directory}.")
    required = {"models/vieneu-v3-turbo/onnx_update/vieneu_prefill.onnx",
                "models/vieneu-v3-turbo/onnx_int8/vieneu_prefill.onnx",
                "models/vieneu-v3-turbo/speaker_encoder.onnx", "models/vieneu-v3-turbo/denoiser.onnx",
                "models/moss-codec/moss_audio_tokenizer_decode_full.onnx"}
    if weight_count != 22 or not required.issubset(expected):
        raise BuildError("The complete 22-file declared fp32/int8/clone/MOSS CPU model set is required.")
    return {"validated": True, "manifest_sha256": actual[manifest_path]["sha256"],
            "files": len(declarations), "weight_files": weight_count, "bytes": totals["bytes"],
            "models": [{key: model[key] for key in ("repo_id", "revision", "directory", "license")}
                       for model in groups], "never_collected_user_cache": True}


def read_identity(root: Path) -> dict:
    path = root / "app" / "version.py"
    values = {}
    if path.is_file():
        for node in ast.parse(path.read_text(encoding="utf-8-sig")).body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in ("VERSION", "BUILD_ID", "RUNTIME_VARIANT"):
                        try:
                            values[target.id] = ast.literal_eval(node.value)
                        except (ValueError, TypeError):
                            pass
    return {"version": values.get("VERSION"), "build_id": values.get("BUILD_ID"),
            "runtime_variant": values.get("RUNTIME_VARIANT")}


def toolchain(root: Path) -> dict:
    python = root / ".venv" / "Scripts" / "python.exe"
    windows = Path(os.environ.get("WINDIR", "C:/Windows"))
    csc = windows / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [local / "Programs" / "Inno Setup 6" / "ISCC.exe",
                  Path("C:/Program Files (x86)/Inno Setup 6/ISCC.exe"),
                  Path("C:/Program Files/Inno Setup 6/ISCC.exe")]
    if shutil.which("iscc"):
        candidates.insert(0, Path(shutil.which("iscc")))
    iscc = next((p for p in candidates if p.is_file()), None)
    info = {"python": {"available": python.is_file(), "path": str(python)},
            "csc": {"available": csc.is_file(), "path": str(csc)},
            "iscc": {"available": bool(iscc), "path": str(iscc) if iscc else None},
            "pyinstaller": {"available": False}}
    if python.is_file():
        command = [str(python), "-B", "-c", "import sys,json,importlib.metadata as m; "
                   "print(json.dumps({'python_version':sys.version.split()[0],"
                   "'pyinstaller':m.version('pyinstaller'),'hooks':m.version('pyinstaller-hooks-contrib'),"
                   "'distributions':sorted((d.metadata['Name'],d.version) for d in m.distributions()),"
                   "'runtime_packages':{n:next((d.version for d in m.distributions() "
                   "if d.metadata['Name'].lower().replace('_','-').replace('.','-')==n),None) "
                   "for n in ['soundfile','kaldi-native-fbank','soxr','tokenizers','onnxruntime']}}))"]
        result = subprocess.run(command, cwd=root, text=True, capture_output=True, check=False,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if result.returncode == 0:
            metadata = json.loads(result.stdout)
            info["python"]["version"] = metadata["python_version"]
            info["pyinstaller"] = {"available": True, "version": metadata["pyinstaller"],
                                     "hooks": metadata["hooks"],
                                     "runtime_packages": metadata["runtime_packages"],
                                     "distribution_manifest_sha256": canonical_hash(metadata["distributions"])}
        else:
            info["pyinstaller"]["error"] = result.stderr.strip()[-1000:]
    return info


def preflight(root: Path, mode: str, prepared: Path | None = None,
              entrypoint: str | None = None, original_relative: str | None = None) -> tuple[dict, list[dict]]:
    root = root.resolve()
    baseline_exe = root / "output" / "restore106" / "installer" / "{app}" / "iNew.exe"
    baseline = {"kind": "original-native-nuitka", "version": VERSION,
                "product_version": windows_file_version(baseline_exe),
                "sha256": sha256(baseline_exe) if baseline_exe.is_file() else None,
                "size": baseline_exe.stat().st_size if baseline_exe.is_file() else None}
    exclusions = []
    files = source_files(root, exclusions)
    identity = read_identity(root)
    tools = toolchain(root)
    blockers = []
    bundled_models = None
    if mode == "reconstructed":
        try:
            bundled_models = validate_models(root, files)
        except (BuildError, OSError, ValueError, TypeError, KeyError) as error:
            blockers.append("bundled-public-cpu-models:" + str(error))
    excluded_code = [entry["path"] for entry in exclusions if entry["kind"] == "file" and
                     Path(entry["path"]).suffix.lower() in (".py", ".pyd", ".dll")]
    if excluded_code:
        blockers.append("non-cache-source-code-was-excluded")
    if mode == "unresolved":
        blockers.append("runtime-choice-required")
    if not baseline["sha256"] or baseline["product_version"] != PE_VERSION:
        blockers.append("original-1.0.6-baseline-provenance-missing")
    if identity.get("version") != VERSION or not identity.get("build_id") or not identity.get("runtime_variant"):
        blockers.append("app-version-identity-contract-missing")
    for name in ("python", "pyinstaller", "csc", "iscc"):
        if not tools[name]["available"]:
            blockers.append(f"missing-build-tool-{name}")
    if mode == "reconstructed":
        installed_audio = tools["pyinstaller"].get("runtime_packages", {})
        for name, expected in AUDIO_PINS.items():
            if installed_audio.get(name) != expected:
                blockers.append(f"native-audio-pin-required:{name}=={expected}")
        for name in ("soxr", "tokenizers", "onnxruntime"):
            if not installed_audio.get(name):
                blockers.append(f"native-audio-runtime-required:{name}")
    required = ("app/launcher.py", "app/packaged_entry.py", "app/web/static/img/app.ico", "app/web/templates/layout.html",
                "ffmpeg/ffmpeg.exe", "ffmpeg/ffprobe.exe", "vieneu/assets/voices_v3_turbo.json",
                "sea_g2p/sea_g2p.bin", "sea_g2p/sea_g2p_rs.pyd", "scripts_reconstruct/iNewLauncher.cs")
    if mode == "reconstructed":
        required += ("vieneu/_vendor_v3/LICENSE", "vieneu/_vendor_v3/UPSTREAM-MANIFEST.json",
                     "vieneu/_vendor_v3/assets/voices_v3_turbo.json")
    present = {entry["path"] for entry in files}
    blockers.extend(f"missing-runtime-input:{name}" for name in required if name not in present)
    result = {"schema": SCHEMA, "runtime_mode": mode, "build_allowed": not blockers,
              "baseline": baseline, "identity": identity, "source_file_count": len(files),
              "source_bytes": sum(entry["size"] for entry in files),
              "source_manifest_sha256": canonical_hash(files), "tools": tools,
              "excluded_input_count": len(exclusions), "excluded_source_code": excluded_code,
              "bundled_models": bundled_models,
              "_excluded_inputs": exclusions,
              "limitations": LIMITATIONS if mode == "reconstructed" else
                  ["original-sidecar-integration-not-equivalent-to-rebuilding-native-original"],
              "blockers": blockers, "prepared_runtime": None}
    if mode == "original-sidecar":
        if not prepared or not entrypoint or not original_relative:
            blockers.append("prepared-sidecar-runtime-and-entrypoints-required")
        else:
            entrypoint = require_relative(entrypoint)
            original_relative = require_relative(original_relative)
            if entrypoint.lower() == "inew.exe":
                blockers.append("sidecar-entrypoint-collides-with-generated-launcher")
            if entrypoint == original_relative:
                blockers.append("original-sidecar-requires-a-distinct-integrating-entrypoint")
            prepared_files = checked_files(prepared.resolve(), reject_private=True)
            prepared_paths = {entry["path"]: entry for entry in prepared_files}
            if any(name.lower() == "inew.exe" for name in prepared_paths):
                blockers.append("prepared-runtime-collides-with-generated-launcher")
            if entrypoint not in prepared_paths:
                blockers.append("sidecar-entrypoint-missing")
            elif windows_file_version(prepared / entrypoint) != PE_VERSION:
                blockers.append("sidecar-entrypoint-pe-version-mismatch")
            if prepared_paths.get(original_relative, {}).get("sha256") != baseline["sha256"]:
                blockers.append("preserved-native-original-hash-mismatch")
            result["prepared_runtime"] = {"directory": str(prepared.resolve()),
                "entrypoint": entrypoint, "original_executable": original_relative,
                "manifest_sha256": canonical_hash(prepared_files), "file_count": len(prepared_files)}
    result["build_allowed"] = not blockers
    return result, files


def evidence_from(report: dict) -> dict:
    return {key: report[key] for key in ("schema", "runtime_mode", "identity", "baseline",
             "source_manifest_sha256", "limitations", "prepared_runtime", "bundled_models")} | {
             "tool_provenance": report["tools"]["pyinstaller"],
             "decision_note": "Explicit runtime selection; this is technical provenance, not a human approval."}


def validate_evidence(evidence: dict, report: dict) -> None:
    if report["blockers"]:
        raise BuildError("Preflight blocked: " + ", ".join(report["blockers"]))
    expected = evidence_from(report)
    for key in expected:
        if key != "decision_note" and evidence.get(key) != expected[key]:
            raise BuildError(f"Provenance evidence mismatch in {key}; rerun preflight after final source/runtime selection.")


def run(command: list[str], cwd: Path, log: Path) -> None:
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                   "PYTHONNOUSERSITE": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                   "PYINSTALLER_CONFIG_DIR": str(log.parent / "work" / "pyinstaller-config")}
    with log.open("a", encoding="utf-8") as stream:
        stream.write("\nCOMMAND " + json.dumps(command, ensure_ascii=False) + "\n")
        stream.flush()
        result = subprocess.run(command, cwd=cwd, env=environment, stdout=stream,
                                stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        raise BuildError(f"Build tool failed with exit {result.returncode}; see {log}")


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def render_launcher(original: str, runtime_entrypoint: str, build_id: str) -> str:
    parts = PurePosixPath(require_relative(runtime_entrypoint)).parts
    target = "Path.Combine(installation, " + ", ".join(json.dumps(p) for p in parts) + ")"
    old_target = 'Path.Combine(installation, ".venv", "Scripts", "python.exe")'
    if original.count(old_target) != 1 or original.count('start.Arguments = "-B -m app.launcher";') != 1:
        raise BuildError("Current launcher source no longer matches the audited child-process contract.")
    text = original.replace(old_target, target).replace('start.Arguments = "-B -m app.launcher";', 'start.Arguments = "";')
    old_log = 'string logDirectory = Path.Combine(installation, "data", "logs");'
    if text.count(old_log) != 1:
        raise BuildError("Current launcher logging contract changed; inspect before adapting it.")
    text = text.replace(old_log, 'string logDirectory = Path.Combine(Environment.GetFolderPath(' +
        'Environment.SpecialFolder.LocalApplicationData), "iNew", "logs");')
    old_home = 'private const string HomeUrl = "http://127.0.0.1:8000";'
    new_home = '''private static int LauncherPort
    {
        get
        {
            foreach (string variable in new string[] { "INEW_PORT", "PORT" })
            {
                string configured = Environment.GetEnvironmentVariable(variable);
                int port;
                if (Int32.TryParse(configured, out port) && port >= 1 && port <= 65535)
                    return port;
            }
            return 8000;
        }
    }
    private static string HomeUrl
    {
        get { return "http://127.0.0.1:" + LauncherPort.ToString(System.Globalization.CultureInfo.InvariantCulture); }
    }
    private const string ExpectedBuildId = ''' + json.dumps(build_id) + ';'
    if text.count(old_home) != 1:
        raise BuildError("Current launcher URL contract changed; inspect before adapting it.")
    text = text.replace(old_home, new_home)
    text = text.replace('Log("launcher", "An existing healthy iNew server is available on port 8000.");',
                        'Log("launcher", "An existing healthy iNew server is available on port " + LauncherPort + ".");')
    text = text.replace('Log("launcher", "Port 8000 is occupied by a different or unverified build.");',
                        'Log("launcher", "Port " + LauncherPort + " is occupied by a different or unverified build.");')
    text = text.replace('"Cổng 8000 đang được một bản iNew khác hoặc ứng dụng khác sử dụng. " +',
                        '"Cổng " + LauncherPort + " đang được một bản iNew khác hoặc ứng dụng khác sử dụng. " +')
    text = text.replace('Starting iNew source runtime.', 'Starting bundled iNew runtime.')
    text = text.replace('Required .venv Python runtime was not found.', 'Required bundled runtime was not found.')
    text = text.replace('Thiếu bộ chạy Python của iNew tại:', 'Thiếu bộ chạy tích hợp của iNew tại:')
    text = text.replace('khôi phục thư mục .venv của ứng dụng.', 'cài lại đầy đủ bản tích hợp của ứng dụng.')
    text = text.replace('Kiểm tra bộ chạy .venv và quyền truy cập thư mục ứng dụng.',
                        'Kiểm tra bộ chạy tích hợp và quyền truy cập thư mục ứng dụng.')
    text = text.replace('                string python = ' + target + ';', '''                if (IsPortOccupied())
                {
                    Log("launcher", "Port " + LauncherPort + " is occupied by a different or unverified build.");
                    ShowError("Cổng " + LauncherPort + " đang được một bản iNew khác hoặc ứng dụng khác sử dụng. " +
                        "Vui lòng đóng bản cũ trước khi mở bản tích hợp " + ExpectedBuildId + ".");
                    return 3;
                }

                string python = ''' + target + ';')
    text = text.replace('                start.EnvironmentVariables["PYTHONUTF8"] = "1";', '''                start.EnvironmentVariables["PYTHONUTF8"] = "1";
                start.EnvironmentVariables["INEW_PORT"] = LauncherPort.ToString(System.Globalization.CultureInfo.InvariantCulture);
                start.EnvironmentVariables["PORT"] = LauncherPort.ToString(System.Globalization.CultureInfo.InvariantCulture);''')
    text = text.replace('                    object status;', '                    object status;\n                    object buildId;')
    old_health = '''                    return body != null && body.TryGetValue("app", out app) &&
                        body.TryGetValue("status", out status) &&
                        String.Equals(Convert.ToString(status), "ok", StringComparison.OrdinalIgnoreCase) &&
                        Convert.ToString(app).StartsWith("iNew", StringComparison.OrdinalIgnoreCase);'''
    new_health = '''                    return body != null && body.TryGetValue("app", out app) &&
                        body.TryGetValue("status", out status) && body.TryGetValue("build_id", out buildId) &&
                        String.Equals(Convert.ToString(status), "ok", StringComparison.OrdinalIgnoreCase) &&
                        String.Equals(Convert.ToString(buildId), ExpectedBuildId, StringComparison.Ordinal) &&
                        Convert.ToString(app).StartsWith("iNew", StringComparison.OrdinalIgnoreCase);'''
    if text.count(old_health) != 1:
        raise BuildError("Current launcher health contract changed; inspect before adapting it.")
    text = text.replace(old_health, new_health)
    text = text.replace('    private static void OpenBrowser()', '''    private static bool IsPortOccupied()
    {
        try
        {
            using (System.Net.Sockets.TcpClient client = new System.Net.Sockets.TcpClient())
            {
                IAsyncResult attempt = client.BeginConnect("127.0.0.1", LauncherPort, null, null);
                if (!attempt.AsyncWaitHandle.WaitOne(750)) return false;
                client.EndConnect(attempt);
                return true;
            }
        }
        catch { return false; }
    }

    private static void OpenBrowser()''')
    if '.venv' in text or 'ExpectedBuildId' not in text or text.count('IsPortOccupied()') != 2:
        raise BuildError("Generated launcher failed runtime isolation checks.")
    return text


def build(root: Path, evidence: dict, report: dict, files: list[dict], output: Path,
          skip_installer: bool) -> dict:
    validate_evidence(evidence, report)
    output = output.resolve()
    allowed = (root / "output" / "integration-1.0.6").resolve()
    if not output.is_relative_to(allowed) or output == allowed or output.exists():
        raise BuildError("Build output must be a new directory below output/integration-1.0.6; existing output is never erased.")
    build_id = report["identity"]["build_id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,100}", build_id):
        raise BuildError("Build identity is not a safe file/version identifier.")
    output.mkdir(parents=True)
    work = output / "work"
    work.mkdir()
    log = output / "build.log"
    write_json(output / "source-input-manifest.json", files)
    write_json(output / "source-exclusions.json", report["_excluded_inputs"])
    write_json(output / "runtime-evidence.json", evidence)
    for entry in files:
        relative = Path(entry["path"])
        if relative.parts[0] == "scripts_reconstruct":
            destination = work / "build-tool-source" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / relative, destination)
            if sha256(destination) != entry["sha256"]:
                raise BuildError(f"Build tool changed during snapshot: {entry['path']}")
    mode = report["runtime_mode"]
    package = output / "dist" / "iNew"
    if mode == "reconstructed":
        source = output / "source"
        source.mkdir()
        for entry in files:
            relative = Path(entry["path"])
            if relative.parts[0] == "scripts_reconstruct":
                continue
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / relative, destination)
        # Detect concurrent edits while copying; never claim a mixed snapshot matches the evidence.
        for entry in files:
            relative = Path(entry["path"])
            if relative.parts[0] != "scripts_reconstruct" and sha256(source / relative) != entry["sha256"]:
                raise BuildError(f"Source changed during snapshot: {entry['path']}")
        entrypoint = source / "app" / "packaged_entry.py"
        version_file = work / "version_info.txt"
        version_file.write_text((HERE / "version_info.txt.in").read_text(encoding="utf-8").replace(
            "@BUILD_ID@", build_id), encoding="utf-8")
        spec = work / "iNew106.spec"
        spec.write_text((HERE / "iNew106.spec.in").read_text(encoding="utf-8").replace(
            "@SOURCE@", repr(str(source))).replace("@ENTRYPOINT@", repr(str(entrypoint))).replace(
            "@VERSION_FILE@", repr(str(version_file))), encoding="utf-8")
        run([report["tools"]["python"]["path"], "-B", "-m", "PyInstaller", "--noconfirm", "--clean",
             "--workpath", str(work / "pyinstaller"), "--distpath", str(output / "dist"), str(spec)], source, log)
        runtime_entrypoint = "iNewRuntime.exe"
    elif mode == "original-sidecar":
        prepared = report["prepared_runtime"]
        shutil.copytree(prepared["directory"], package)
        if canonical_hash(checked_files(package, reject_private=True)) != prepared["manifest_sha256"]:
            raise BuildError("Prepared runtime changed during copy.")
        runtime_entrypoint = prepared["entrypoint"]
    else:
        raise BuildError("Runtime remains unresolved.")
    original_launcher = root / "scripts_reconstruct" / "iNewLauncher.cs"
    launcher_input = next(entry for entry in files if entry["path"] == "scripts_reconstruct/iNewLauncher.cs")
    if sha256(original_launcher) != launcher_input["sha256"]:
        raise BuildError("Launcher source changed after provenance validation.")
    icon_input = next(entry for entry in files if entry["path"] == "app/web/static/img/app.ico")
    icon_source = root / "app" / "web" / "static" / "img" / "app.ico"
    if sha256(icon_source) != icon_input["sha256"]:
        raise BuildError("Application icon changed after provenance validation.")
    shutil.copy2(icon_source, package / "iNew.ico")
    launcher = work / "iNewLauncher.cs"
    launcher.write_text(render_launcher(original_launcher.read_text(
        encoding="utf-8-sig"), runtime_entrypoint, build_id), encoding="utf-8-sig")
    assembly = work / "AssemblyInfo.cs"
    assembly.write_text('using System.Reflection;\n[assembly: AssemblyTitle("iNew")]\n'
        '[assembly: AssemblyProduct("iNew")]\n[assembly: AssemblyCompany("iNew")]\n'
        '[assembly: AssemblyVersion("1.0.6.0")]\n[assembly: AssemblyFileVersion("1.0.6.0")]\n'
        '[assembly: AssemblyInformationalVersion("1.0.6.0")]\n'
        '[assembly: AssemblyDescription("' + build_id + '")]\n', encoding="utf-8")
    run([report["tools"]["csc"]["path"], "/nologo", "/target:winexe", "/codepage:65001",
         "/reference:System.Windows.Forms.dll", "/reference:System.Web.Extensions.dll",
         "/win32icon:" + str(package / "iNew.ico"),
         "/out:" + str(package / "iNew.exe"), str(assembly), str(launcher)], work, log)
    versions = {"iNew.exe": windows_file_version(package / "iNew.exe"),
                runtime_entrypoint: windows_file_version(package / runtime_entrypoint)}
    if mode == "reconstructed":
        versions["iNewRuntime.exe"] = windows_file_version(package / "iNewRuntime.exe")
        must_exist = ("python313.dll", "base_library.zip", "ffmpeg/ffmpeg.exe", "ffmpeg/ffprobe.exe",
                      "app/web/templates/layout.html", "vieneu/assets/voices_v3_turbo.json", "sea_g2p/sea_g2p.bin",
                      "trafilatura/data/tei_corpus.dtd", "vieneu/_vendor_v3/LICENSE",
                      "vieneu/_vendor_v3/UPSTREAM-MANIFEST.json", "_soundfile_data/libsndfile_x64.dll",
                      "_kaldi_native_fbank.pyd", "kaldi-native-fbank-core.dll")
        absent = [name for name in must_exist if not (package / name).is_file()]
        if absent:
            raise BuildError("Collected package is missing runtime assets: " + ", ".join(absent))
    if any(version != PE_VERSION for version in versions.values()):
        raise BuildError("Generated executable PE version verification failed: " + str(versions))
    package_files = checked_files(package, reject_private=True)
    bundled_models = validate_models(package, package_files) if mode == "reconstructed" else None
    if bundled_models != report["bundled_models"]:
        raise BuildError("Collected public-model provenance differs from its selected source input.")
    manifest = {"schema": "inew-integrated-build/v1", "version": VERSION, "pe_version": PE_VERSION,
        "build_id": build_id, "runtime_variant": report["identity"]["runtime_variant"], "runtime_mode": mode,
        "built_at_utc": datetime.now(timezone.utc).isoformat(), "source_manifest_sha256": report["source_manifest_sha256"],
        "original_baseline": report["baseline"], "tool_provenance": report["tools"]["pyinstaller"],
        "limitations": report["limitations"], "pe_versions": versions, "files": package_files,
        "bundled_models": bundled_models,
        "package_manifest_sha256": canonical_hash(package_files), "verification": {
            "built": True, "private_payload_scan_passed": True, "server_launched": False,
            "installer_launched": False, "native_original_parity_verified": False}}
    write_json(package / "build-manifest.json", manifest)
    installer = None
    if not skip_installer:
        iss = work / "integrated106.iss"
        language_dir = Path(report["tools"]["iscc"]["path"]).parent / "Languages"
        vietnamese = language_dir / "Vietnamese.isl"
        language = 'Name: "vi"; MessagesFile: "' + str(vietnamese) + '"' if vietnamese.is_file() else \
                   'Name: "en"; MessagesFile: "compiler:Default.isl"'
        iss.write_text((HERE / "integrated106.iss.in").read_text(encoding="utf-8").replace(
            "@PACKAGE@", str(package)).replace("@OUTPUT@", str(output / "installer")).replace(
            "@BUILD_ID@", build_id).replace("@LANGUAGE@", language).replace("@LICENSE_SOURCE@",
            str(root / "output" / "restore106" / "installer" / "embedded" / "License.txt")), encoding="utf-8-sig")
        run([report["tools"]["iscc"]["path"], str(iss)], work, log)
        installer = output / "installer" / ("iNew-Setup-" + build_id + ".exe")
        if not installer.is_file():
            raise BuildError("Installer compiler completed without its declared output.")
        if windows_file_version(installer) != PE_VERSION:
            raise BuildError("Installer PE product version does not match 1.0.6.0.")
    result = {"package": str(package), "manifest": str(package / "build-manifest.json"),
              "installer": str(installer) if installer else None,
              "installer_sha256": sha256(installer) if installer else None,
              "build_id": build_id, "runtime_mode": mode, "server_launched": False,
              "installer_launched": False}
    write_json(output / "build-result.json", result)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "build"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--runtime-mode", choices=MODES, default="unresolved")
    parser.add_argument("--prepared-runtime", type=Path)
    parser.add_argument("--runtime-entrypoint")
    parser.add_argument("--original-relative-exe")
    parser.add_argument("--write-evidence", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skip-installer", action="store_true")
    args = parser.parse_args(argv)
    try:
        evidence = None
        if args.action == "build":
            if not args.evidence or not args.evidence.is_file():
                raise BuildError("A matching technical provenance --evidence file is required before creating build output.")
            evidence = json.loads(args.evidence.read_text(encoding="utf-8-sig"))
            args.runtime_mode = evidence.get("runtime_mode", "unresolved")
            if args.runtime_mode not in MODES:
                raise BuildError("Unknown runtime mode in provenance evidence.")
            prepared = evidence.get("prepared_runtime") or {}
            args.prepared_runtime = Path(prepared["directory"]) if prepared.get("directory") else None
            args.runtime_entrypoint = prepared.get("entrypoint")
            args.original_relative_exe = prepared.get("original_executable")
        report, files = preflight(args.root.resolve(), args.runtime_mode, args.prepared_runtime,
                                  args.runtime_entrypoint, args.original_relative_exe)
        if args.action == "preflight":
            if args.write_evidence:
                if report["blockers"]:
                    raise BuildError("Cannot write selected runtime evidence while preflight is blocked: " + ", ".join(report["blockers"]))
                if args.write_evidence.exists():
                    raise BuildError("Evidence output already exists; use a new path to preserve previous provenance.")
                args.write_evidence.parent.mkdir(parents=True, exist_ok=True)
                write_json(args.write_evidence, evidence_from(report))
                report["evidence_written"] = str(args.write_evidence.resolve())
            print(json.dumps({key: value for key, value in report.items() if not key.startswith("_")},
                             indent=2, ensure_ascii=False))
            return 0 if report["build_allowed"] else 2
        output = args.output or (args.root / "output" / "integration-1.0.6" / "builds" / report["identity"]["build_id"])
        result = build(args.root.resolve(), evidence, report, files, output, args.skip_installer)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (BuildError, OSError, ValueError, KeyError, TypeError) as error:
        print("PACKAGING BLOCKED: " + str(error), file=sys.stderr)
        return 2
