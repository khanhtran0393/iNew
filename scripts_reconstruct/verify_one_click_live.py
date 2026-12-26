"""Run the original one-click endpoint and providers; never substitute media or APIs."""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.database import SessionLocal
from app.models import User
from app.services import one_click_video as flow
from app.web.routes.one_click import StartRequest, start, retry, saved_run_settings

EVIDENCE = ROOT / "output/one-click-20261206"


async def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(username="admin").one()
        options = flow.preferences(db, user.id)
        expected = saved_run_settings(db, 6874)
        if len(sys.argv) > 1:
            run_id = sys.argv[1]
            await retry(run_id, user, db)
            result = {"run_id": run_id, "studio_url": f"/editor/video?post_id=6874&run={run_id}"}
            print("ACTUAL_RETRY_FROM_SAVED_OUTPUTS=" + run_id, flush=True)
        else:
            result = await start(StartRequest(post_id=6874, options=options), user, db)
        run_id = result["run_id"]
        print("ACTUAL_ENDPOINT_RUN=" + run_id, flush=True)
        print("STUDIO_URL=http://127.0.0.1:8000" + result["studio_url"], flush=True)
        print("SAVED_OPTIONS=" + json.dumps(options, ensure_ascii=False), flush=True)
        (EVIDENCE / "run-id.txt").write_text(run_id, encoding="utf-8")
        task = flow.TASKS.get(run_id)
        if not task:
            raise RuntimeError("An existing run needs to finish in the application before another generation can start")
        previous = None
        while not task[1].done():
            run = flow.RunStore().read(run_id, user.id)
            state = (run["status"], [(s["key"], s["status"], s.get("message")) for s in run["stages"]])
            if state != previous:
                print(datetime.now().isoformat(timespec="seconds") + " " + json.dumps(state, ensure_ascii=False), flush=True)
                previous = state
            await asyncio.wait([task[1]], timeout=2)
        await task[1]
        run = flow.RunStore().read(run_id, user.id)
        (EVIDENCE / "live-result.json").write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        assert run["config"] == options
        assert run["settings"] == expected
        print("FINAL_STATUS=" + run["status"], flush=True)
        if run.get("error"):
            print("ACTUAL_STAGE_ERROR=" + run["error"], flush=True)
        if run.get("voice_key"):
            assert run["voice_key"] == expected["voice_key"]
            print("ACTUAL_VOICE=" + run["voice_key"], flush=True)
        if run.get("image_sources"):
            print("ACTUAL_IMAGE_SOURCES=" + json.dumps(run["image_sources"], ensure_ascii=False), flush=True)
        print("NO_BROWSER_AUTOMATION_AVAILABLE=local browser use disabled in Work settings", flush=True)
        return 0 if run["status"] in {"prepared", "done"} else 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
