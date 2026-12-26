"""Exercise Studio persistence with an existing real project in isolated storage.

No provider, media, application function or system clock is replaced. The input
project is read only; every write stays under a newly created evidence folder.
"""
import argparse
import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]


def design(project):
    return {key: value for key, value in project.items() if key not in {"saved_at", "saved_by"}}


def load_input(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("objects"), list) or not data["objects"]:
        raise ValueError("Provide an existing saved Studio project containing actual objects")
    return data


def worker(args):
    sys.path.insert(0, str(ROOT))
    from app.services import studio_store
    actual = load_input(args.project)
    failures = []
    time.sleep(max(0, args.start_at - time.time()))
    for index in range(16):
        try:
            if args.worker == "write":
                studio_store.save_project(copy.deepcopy(actual), f"process-{os.getpid()}-{index}", 6874)
            else:
                loaded = studio_store.load_project(6874)
                if design(loaded) != design(actual):
                    raise AssertionError("Reader observed incomplete or different design")
        except Exception as exc:
            failures.append({"type": type(exc).__name__, "error": str(exc)})
    print(json.dumps({"worker": args.worker, "operations": 16, "failures": failures}, ensure_ascii=False))
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--worker", choices=("write", "read"))
    parser.add_argument("--start-at", type=float, default=0)
    args = parser.parse_args()
    args.project = args.project.resolve(strict=True)
    if args.worker:
        return worker(args)
    actual = load_input(args.project)
    before_hash = hashlib.sha256(args.project.read_bytes()).hexdigest()
    out = (args.out or ROOT / "output/blocker-repair-20261208" / ("studio-" + uuid.uuid4().hex[:8])).resolve()
    out.mkdir(parents=True, exist_ok=False)
    data = out / "data"
    os.environ.update(DATA_ROOT_PATH=str(data), DATABASE_URL="sqlite:///" + (data / "qa.db").as_posix(),
                      PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    sys.path.insert(0, str(ROOT))
    from app.services import studio_store
    checks = []

    def emit(name, passed, **detail):
        result = {"check": name, "passed": bool(passed), **detail}
        checks.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        (out / "result.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")

    ids = [studio_store.save_project(copy.deepcopy(actual), f"standalone-{index}") for index in range(8)]
    emit("standalone_saves_retain_independent_projects", len(set(ids)) == len(ids)
         and all(studio_store.load_project(pid).get("saved_by") == f"standalone-{index}" for index, pid in enumerate(ids)),
         ids=ids)
    emit("standalone_ids_roundtrip_in_javascript", all(isinstance(pid, int) and 0 < pid < 2**53
         and int(float(pid)) == pid for pid in ids))

    pid = studio_store.save_project(copy.deepcopy(actual), "before-concurrent-saves", 6874)
    emit("existing_post_project_mapping_is_preserved", pid == 6874
         and design(studio_store.load_project(6874)) == design(actual))
    barrier, stop = threading.Barrier(10), threading.Event()

    def write_many(index):
        failures = []
        barrier.wait(timeout=15)
        for sequence in range(8):
            try:
                studio_store.save_project(copy.deepcopy(actual), f"writer-{index}-{sequence}", 6874)
            except Exception as exc:
                failures.append({"type": type(exc).__name__, "error": str(exc)})
        return failures

    def read_many():
        failures, reads = [], 0
        barrier.wait(timeout=15)
        while not stop.is_set():
            try:
                loaded = studio_store.load_project(6874)
                if design(loaded) != design(actual):
                    raise AssertionError("Reader observed incomplete or different design")
            except Exception as exc:
                failures.append({"type": type(exc).__name__, "error": str(exc)})
            reads += 1
        return failures, reads

    with ThreadPoolExecutor(max_workers=10) as pool:
        writers = [pool.submit(write_many, index) for index in range(8)]
        readers = [pool.submit(read_many) for _ in range(2)]
        write_errors = [error for future in writers for error in future.result(timeout=60)]
        stop.set()
        read_results = [future.result(timeout=15) for future in readers]
    reader_errors = [error for errors, _ in read_results for error in errors]
    emit("windows_concurrent_writers_and_readers", not write_errors and not reader_errors,
         writes=64, reads=sum(reads for _, reads in read_results), writer_errors=write_errors[:8],
         writer_error_count=len(write_errors), reader_errors=reader_errors[:8], reader_error_count=len(reader_errors))

    start = time.time() + 3
    processes = [subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--project", str(args.project),
                 "--worker", mode, "--start-at", str(start)], cwd=ROOT, env=os.environ.copy(),
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                 for mode in ("write", "write", "read", "read")]
    process_results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=45)
        process_results.append({"returncode": process.returncode, "stdout": stdout.strip(), "stderr": stderr[-2000:]})
    emit("independent_process_writers_and_readers", all(item["returncode"] == 0 for item in process_results),
         processes=process_results)

    projects = studio_store._studio_dir() / "projects"
    emit("temporary_files_are_cleaned", not list(projects.glob("*.tmp")),
         temporary_files=[path.name for path in projects.glob("*.tmp")])
    emit("original_saved_design_is_unchanged", before_hash == hashlib.sha256(args.project.read_bytes()).hexdigest(),
         original_sha256=before_hash, actual_objects=len(actual["objects"]))
    print("EVIDENCE=" + str(out), flush=True)
    return 0 if all(check["passed"] for check in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
