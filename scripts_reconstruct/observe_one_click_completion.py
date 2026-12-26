"""Observe the real installed application; never acknowledge Studio or start a render."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.database import SessionLocal
from app.models import GeneratedVideo
from app.services.one_click_recovery import safe_error, verify_video

RUN_ID = "79b37bab1db641adb3e20cbc69528122"
EVIDENCE = ROOT / "output/one-click-20261206-source-photo"


def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=25, follow_redirects=False) as client:
        login = client.post("/login", data={"username": os.environ.get("INEW_TEST_USERNAME", "admin"),
                                          "password": os.environ.get("INEW_TEST_PASSWORD", "admin123456")})
        assert login.status_code == 303
        studio = client.get("/editor/video", params={"post_id": 6874, "run": RUN_ID})
        assert studio.status_code == 200 and "video_studio.js" in studio.text
        print("ACTUAL_INSTALLED_STUDIO_PAGE_HTTP=200", flush=True)
        last = None
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            response = client.get(f"/api/one-click/{RUN_ID}")
            response.raise_for_status()
            run = response.json()["run"]
            summary = {"status": run["status"], "stages": [
                [s["key"], s["status"], s.get("message")] for s in run["stages"]]}
            if summary != last:
                print(json.dumps(summary, ensure_ascii=False), flush=True)
                last = summary
            (EVIDENCE / "observed-run.json").write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
            if run["status"] == "failed":
                raise RuntimeError(safe_error(run.get("error")))
            if run["status"] == "done":
                result = run["result"]
                assert result["render_mode"] == "studio", "Must preserve Studio rendering"
                path = Path(result["file_path"])
                prepared = json.loads(Path(run["prepared_path"]).read_text(encoding="utf-8"))
                duration = verify_video(path, prepared["voice_duration"])
                with SessionLocal() as db:
                    video = db.query(GeneratedVideo).filter_by(id=result["video_id"], status="ready", raw_post_id=6874).one()
                    assert Path(video.file_path).resolve() == path.resolve()
                    assert video.voice_used == run["voice_key"]
                print("ACTUAL_STUDIO_RENDER_DONE=True", flush=True)
                print("ACTUAL_LIBRARY_VIDEO_ID=" + str(result["video_id"]), flush=True)
                print("ACTUAL_H264_AAC_DURATION=" + str(duration), flush=True)
                print("ACTUAL_FILE=" + str(path.resolve()), flush=True)
                print("ACTUAL_FILE_SHA256=" + hashlib.sha256(path.read_bytes()).hexdigest(), flush=True)
                return 0
            time.sleep(3)
        print("AWAITING_REAL_STUDIO_UI=True FINAL_STATUS=" + run["status"], flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
