"""Continue the actual installed HTTP job; preserve completed stages and log real progress."""
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.one_click_recovery import safe_error

RUN_ID = "79b37bab1db641adb3e20cbc69528122"
FOLDER = ROOT / "output/one-click-20261206-resumed-http"
RUN_FOLDER = ROOT / "data/outputs/one_click" / RUN_ID
ORIGINALS = ["01-script.md", "02-narration.txt", "02-voice.mp3", "02-subtitles.srt", "03-scenes.json"]


def hashes():
    return {name: hashlib.sha256((RUN_FOLDER / name).read_bytes()).hexdigest() for name in ORIGINALS}


def main():
    FOLDER.mkdir(parents=True, exist_ok=True)
    before = hashes()
    (FOLDER / "original-hashes.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=20, follow_redirects=False) as client:
        response = client.post("/login", data={"username": os.environ.get("INEW_TEST_USERNAME", "admin"),
                                                "password": os.environ.get("INEW_TEST_PASSWORD", "admin123456")})
        assert response.status_code == 303, f"Normal login failed HTTP {response.status_code}"
        print("ACTUAL_NORMAL_LOGIN_HTTP=303", flush=True)
        run = client.get(f"/api/one-click/{RUN_ID}").json()["run"]
        if run["status"] == "failed":
            response = client.post(f"/api/one-click/{RUN_ID}/retry", json={})
            assert response.is_success, f"Retry HTTP {response.status_code}: {safe_error(response.text)}"
            print("ACTUAL_HTTP_RETRY_ACCEPTED=" + RUN_ID, flush=True)
        else:
            print("CONTINUING_EXISTING_STATUS=" + run["status"], flush=True)
        deadline, previous = time.monotonic() + 300, None
        while time.monotonic() < deadline:
            response = client.get(f"/api/one-click/{RUN_ID}")
            response.raise_for_status()
            run = response.json()["run"]
            state = {"status": run["status"], "stages": [(stage["key"], stage["status"], stage.get("message"))
                                                          for stage in run["stages"]]}
            if state != previous:
                print(datetime.now().isoformat(timespec="seconds") + " " + json.dumps(state, ensure_ascii=False), flush=True)
                previous = state
            (FOLDER / "result.json").write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
            if run["status"] in {"failed", "prepared", "done"}:
                break
            time.sleep(2)
        print("FINAL_STATUS=" + run["status"], flush=True)
        if run.get("error"):
            print("ACTUAL_STAGE_ERROR=" + safe_error(run["error"]), flush=True)
        print("ORIGINAL_COMPLETED_ASSETS_UNCHANGED=" + str(hashes() == before), flush=True)
        assert hashes() == before, "Previously completed original assets changed during retry"
        if run.get("image_sources"):
            print("ACTUAL_IMAGE_SOURCES=" + json.dumps(run["image_sources"], ensure_ascii=False), flush=True)
        return 0 if run["status"] in {"prepared", "done"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
