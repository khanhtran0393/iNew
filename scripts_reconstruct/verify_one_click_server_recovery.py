"""Run the real background recovery endpoint using a completed run's real assets."""
import asyncio
import copy
import json
import os
from pathlib import Path

import httpx

from app.config import settings
from app.database import SessionLocal
from app.models import GeneratedVideo
from app.services.one_click_recovery import verify_video
from app.services.one_click_video import RunStore


async def main():
    store = RunStore()
    original = store.read("244b402df4ac4fdaaabb6f0a7e09b890", 1)
    if original["status"] != "done":
        raise ValueError("Chờ lượt tiếp tục thực tế hoàn thành trước khi kiểm tra bản xuất nhẹ")
    base = os.environ.get("INEW_BASE_URL", "http://127.0.0.1:61179")
    folder = Path("output/one-click-recovery-server")
    folder.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(base_url=base, follow_redirects=True, timeout=30) as client:
        login = await client.post("/login", data={"username": os.environ.get("INEW_TEST_USERNAME", settings.ADMIN_USERNAME),
            "password": os.environ.get("INEW_TEST_PASSWORD", settings.ADMIN_PASSWORD)})
        if login.url.path != "/dashboard":
            raise ValueError("Đăng nhập thực tế không thành công")
        run = store.create(original["post_id"], original["user_id"], original["config"])
        run.update({"status": "prepared", "settings": copy.deepcopy(original["settings"]),
            "prepared_path": original["prepared_path"], "resume_of": original["id"],
            "verification": "native server recovery from retained real script, TTS, SRT and six images"})
        run["stages"][:5] = copy.deepcopy(original["stages"][:5])
        store.save(run)
        print("REAL_ASSET_RESUME_RUN=" + run["id"], flush=True)
        response = await client.post(f"/api/one-click/{run['id']}/recover-render", json={})
        response.raise_for_status()
        repeated = await client.post(f"/api/one-click/{run['id']}/recover-render", json={})
        repeated.raise_for_status()
        assert repeated.json().get("queued") is True
        previous = None
        for _ in range(240):
            response = await client.get(f"/api/one-click/{run['id']}")
            response.raise_for_status()
            current = response.json()["run"]
            if current["status"] != previous:
                print("REAL_SERVER_RECOVERY=" + current["status"], flush=True)
                previous = current["status"]
            if current["status"] in {"done", "failed"}:
                break
            await asyncio.sleep(1.5)
        (folder / "result.json").write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        if current["status"] != "done":
            raise ValueError(current.get("error") or "Xuất nền chưa hoàn tất")
        result = current["result"]
        assert result["render_mode"] == "simple" and result["video_id"]
        data = json.loads(Path(current["prepared_path"]).read_text(encoding="utf-8"))
        verify_video(result["file_path"], data["voice_duration"])
        db = SessionLocal()
        try:
            records = db.query(GeneratedVideo).filter(GeneratedVideo.file_path == result["file_path"]).all()
            assert len(records) == 1 and records[0].id == result["video_id"] and records[0].status == "ready"
        finally:
            db.close()
        repeated = await client.post(f"/api/one-click/{run['id']}/recover-render", json={})
        assert repeated.json()["video_id"] == result["video_id"]
        print("REAL_SERVER_LIBRARY_ROWS=1", flush=True)
        print("REAL_SERVER_VIDEO=" + json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
