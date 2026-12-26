"""Extract the actual new setup without installing it and compare every payload byte."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts_reconstruct/packaging106"))
from core import checked_files, windows_file_version


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--unpacker", type=Path, default=Path(r"C:\Users\Khanh\AppData\Local\Microsoft\WinGet\Packages\JurgenRathlev.innounp_Microsoft.Winget.Source_8wekyb3d8bbwe\innounp.exe"))
    args = parser.parse_args()
    build = args.build.resolve()
    assert build.is_relative_to(ROOT / "output/integration-1.0.6")
    result = json.loads((build / "build-result.json").read_text(encoding="utf-8"))
    package, installer = Path(result["package"]), Path(result["installer"])
    assert package.is_dir() and installer.is_file() and args.unpacker.is_file()
    assert sha256(installer) == result["installer_sha256"]
    assert windows_file_version(installer) == "1.0.6.0"
    manifest = json.loads((package / "build-manifest.json").read_text(encoding="utf-8"))
    expected = {item["path"]: (item["size"], item["sha256"]) for item in manifest["files"]}
    metadata = package / "build-manifest.json"
    expected[metadata.name] = (metadata.stat().st_size, sha256(metadata))
    current = {item["path"]: (item["size"], item["sha256"])
               for item in checked_files(package, reject_private=True)}
    assert current == expected, "Package changed since its immutable build manifest"
    work = Path(tempfile.mkdtemp(prefix="actual-installer-", dir=build))
    destination = work / "extracted"
    command = [str(args.unpacker.resolve()), "-x", "-m", "-a", "-b", "-y", "-u", "-d" + str(destination), str(installer)]
    extraction = subprocess.run(command, cwd=work, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=240,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (work / "extraction.stdout.log").write_text(extraction.stdout, encoding="utf-8")
    (work / "extraction.stderr.log").write_text(extraction.stderr, encoding="utf-8")
    assert extraction.returncode == 0, f"Unpack failed; inspect {work}"
    payload = destination / "{app}"
    actual = {item["path"]: (item["size"], item["sha256"])
              for item in checked_files(payload, reject_private=True)}
    assert actual == expected, "Extracted setup payload differs from the verified package"
    versions = {name: windows_file_version(payload / name) for name in ("iNew.exe", "iNewRuntime.exe")}
    assert all(value == "1.0.6.0" for value in versions.values())
    proof = {"passed": True, "installer": str(installer), "installer_sha256": sha256(installer),
        "installer_bytes": installer.stat().st_size, "payload_files": len(actual),
        "payload_bytes": sum(value[0] for value in actual.values()), "all_payload_paths_sizes_hashes_match": True,
        "private_payload_scan_passed": True, "pe_versions": versions,
        "unpacker": str(args.unpacker.resolve()), "unpacker_sha256": sha256(args.unpacker.resolve()),
        "installer_executed": False, "production_written": False, "evidence": str(work)}
    (work / "verification.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print("ACTUAL_SETUP_EXTRACTED_PAYLOAD_HASHES_MATCH=" + str(len(actual)))
    print("ACTUAL_SETUP_AND_BOTH_EXECUTABLE_PE_VERSION=1.0.6.0")
    print("PRIVATE_PAYLOAD_SCAN_PASSED INSTALLER_EXECUTED=False")
    print("EVIDENCE=" + str(work))


if __name__ == "__main__":
    main()
