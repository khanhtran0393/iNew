#!/usr/bin/env python3
# start_app.py - Cross-platform REA Application Orchestrator & PID Manager
import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import time
import subprocess
import urllib.request
import json
import atexit
import socket

DEFAULT_PORT = 8000


def configured_port(environ=None):
    values = os.environ if environ is None else environ
    for name in ("INEW_PORT", "PORT"):
        try:
            port = int(values.get(name))
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            return port
    return DEFAULT_PORT


PORT = configured_port()
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_SCRIPT = os.path.join(BACKEND_DIR, "app", "launcher.py")

backend_proc = None

def cleanup():
    global backend_proc
    if backend_proc and backend_proc.poll() is None:
        print("[*] Đang đóng tiến trình Backend (PID: %d)..." % backend_proc.pid)
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(backend_proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            else:
                backend_proc.terminate()
                backend_proc.wait(timeout=3)
        except Exception:
            try:
                backend_proc.kill()
            except Exception:
                pass
        print("[✓] Backend đã được giải phóng.")

atexit.register(cleanup)

def is_expected_health(status_code, body, expected_build_id):
    return (
        status_code == 200
        and isinstance(body, dict)
        and body.get("status") == "ok"
        and body.get("app") == "iNew"
        and body.get("build_id") == expected_build_id
    )


def check_backend_alive(port, expected_build_id, timeout=12, process=None):
    start = time.time()
    url = f"http://127.0.0.1:{port}/health/info"
    while time.time() - start < timeout:
        if process is not None and process.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if is_expected_health(resp.status, body, expected_build_id) and (
                    process is None or process.poll() is None
                ):
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def port_is_occupied(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False

def main():
    global backend_proc
    from app.version import BUILD_ID

    print("=" * 65)
    print("      REA APPLICATION ORCHESTRATOR & RUNTIME LAUNCHER")
    print("=" * 65)

    # 1. Tự động kiểm tra file .env
    env_example = os.path.join(BACKEND_DIR, ".env.example")
    env_file = os.path.join(BACKEND_DIR, ".env")
    if os.path.exists(env_example) and not os.path.exists(env_file):
        print("[*] Đang tự động nạp cấu hình từ .env.example sang .env...")
        with open(env_example, "r", encoding="utf-8") as f_in, open(env_file, "w", encoding="utf-8") as f_out:
            f_out.write(f_in.read())

    if check_backend_alive(PORT, BUILD_ID, timeout=1):
        print(f"[✓] Đang dùng iNew build {BUILD_ID} đã chạy trên cổng {PORT}.")
        return 0
    if port_is_occupied(PORT):
        print(f"[!] Cổng {PORT} đang được tiến trình khác sử dụng; iNew chưa được khởi chạy.")
        return 3

    # 2. Khởi chạy Backend (enforce -B and PYTHONDONTWRITEBYTECODE)
    child_env = os.environ.copy()
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env["INEW_PORT"] = str(PORT)
    child_env["PORT"] = str(PORT)
    b_cmd = [sys.executable, "-B", "-m", "app.launcher"]
    print(f"[*] Khởi chạy iNew Launcher trên cổng {PORT}...")
    backend_proc = subprocess.Popen(b_cmd, cwd=BACKEND_DIR, env=child_env)

    # 3. Chờ Backend sẵn sàng
    print(f"[*] Đang thẩm định trạng thái cổng {PORT}...")
    if check_backend_alive(PORT, BUILD_ID, timeout=12, process=backend_proc):
        print(f"[✓] Backend đã kích hoạt thành công trên http://127.0.0.1:{PORT}!")
    elif backend_proc.poll() is not None:
        print(f"[!] Backend đã dừng sớm với mã lỗi {backend_proc.returncode}.")
    else:
        print(f"[!] Cảnh báo: Backend chưa phản hồi sau 12s, vẫn tiến hành theo dõi tiến trình.")

    try:
        backend_proc.wait()
    except KeyboardInterrupt:
        pass

    print("[*] Phiên làm việc kết thúc.")
    return backend_proc.returncode

if __name__ == "__main__":
    main()
