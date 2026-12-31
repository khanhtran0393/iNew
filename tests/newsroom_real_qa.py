r"""Run manually from D:\iNew with .venv\Scripts\python.exe tests\newsroom_real_qa.py.
Uses an ephemeral snapshot of real data. Lifespan workers remain off.
"""

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
os.chdir(root)
tmp = tempfile.TemporaryDirectory(prefix="inew-newsroom-")
path = Path(tmp.name) / "qa.db"
src = sqlite3.connect("file:data/ak_news.db?mode=ro", uri=True)
dst = sqlite3.connect(path)
src.backup(dst)
src.close()
dst.close()
os.environ["DATABASE_URL"] = "sqlite:///" + path.as_posix()

os.environ["DATA_ROOT_PATH"] = tmp.name
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["NO_PROXY"] = "*"


def internal_only(event, args):
    # Windows Proactor may use ConnectEx without a socket.connect event.
    if event == "socket.getaddrinfo" and args[0] not in (
        None, "localhost", "127.0.0.1", "::1", b"localhost", b"127.0.0.1", b"::1"
    ):
        print("QA blocked DNS", args[0])
        raise PermissionError("QA local only")
    if (
        event == "socket.connect"
        and isinstance(args[1], tuple)
        and args[1][0] not in ("127.0.0.1", "::1")
    ):
        raise PermissionError("QA local only")


sys.addaudithook(internal_only)
from app.main import app
from app.models import User, PublishTarget, AppSetting
from app.services import newsroom as n
from app.services.news_budget import reserve, limits
from app.database import SessionLocal, engine
from app.web.auth import create_session_token
from fastapi.testclient import TestClient
from datetime import timedelta

assert Path(engine.url.database).resolve() == path.resolve()
db = SessionLocal()
client = TestClient(app, follow_redirects=False)


def login(role):
    u = next(u for u in db.query(User).filter_by(is_active=True) if u.role_slug == role)
    client.cookies.set(
        "inew_session", create_session_token(u.id, password_hash=u.password_hash)
    )


def req(url, data=None, code=200):
    r = client.get(url) if data is None else client.post(url, data=data)
    print(url, r.status_code, len(r.content), r.headers.get("location", ""))
    assert r.status_code == code, r.text[:250]
    return r


def run():
    req("/newsroom", code=303)
    login("admin")
    req("/newsroom?mode=recovery")
    target = db.query(PublishTarget).filter_by(is_active=True).first().id
    for url in [
        "/newsroom",
        "/newsroom?mode=hot",
        f"/newsroom?mode=channel&target={target}",
        "/newsroom/metrics",
        "/dashboard",
        "/feed",
        "/videos",
        "/jobs",
    ]:
        req(url)
    import io, zipfile
    from PIL import Image

    z = req(
        "/newsroom/package",
        dict(
            q="Tìm 2 tin trong 24 giờ qua, chưa đăng",
            formats=["facebook", "cards", "script"],
        ),
    )
    with zipfile.ZipFile(io.BytesIO(z.content)) as archive:
        assert archive.testzip() is None
        files = archive.namelist()
        assert len(files) == 12
        for file in files:
            content = archive.read(file)
            if file.endswith(".png"):
                Image.open(io.BytesIO(content)).verify()
            else:
                assert content.decode().strip()
        print("zip", len(files), "files decoded")
    r = n.radar(db, 2160, minimum=2)
    e = r["events"][0]
    print(
        "scanned",
        r["scanned"],
        "multi-source",
        r["total"],
        "event",
        e["id"],
        e["sources"],
        e["title"],
    )
    url = f"/newsroom/event/{e['id']}?hours=2160"
    req(url)
    assert "Trùng nguyên văn" in req(url, dict(draft=e["title"])).text
    summary = n.local_summary(n.members(db, e))
    assert summary and all(
        not c["issues"] for c in n.evidence(summary, n.members(db, e))
    )
    print("local extract", len(summary.split()), "words aligned to original sources")
    watch = "/newsroom/watch/" + str(e["id"])
    req(watch, {})
    assert str(e["id"]) in req("/newsroom?mode=watch&hours=2160").text
    req(watch, {})
    req("/newsroom/metrics?month=2026-11")
    req("/newsroom/hold", dict(pid=e["id"], target=target, paused="1"), 303)
    db.expire_all()
    assert not n.allows_publication(db, db.get(n.P, e["id"]), target, {})
    slot = (n.utc() + timedelta(hours=7)).strftime("%H:%M")
    cfg = dict(
        target=target,
        slots=slot,
        threshold=0,
        count=5,
        words=60,
        hours=24,
        daily=5,
        policy="review",
    )
    req("/newsroom/profile", cfg, 303)
    db.expire_all()
    assert not n.allows_publication(db, db.get(n.P, e["id"]), target, {})
    n.scheduled(db)
    n.scheduled(db)
    scheduled = (
        db.query(AppSetting.key)
        .filter(AppSetting.key.like(f"newsroom.digest.{target}.%.{slot}"))
        .count()
    )
    print("scheduled twice, drafts", scheduled)
    assert scheduled == 1
    req(f"/newsroom/digest?target={target}", {}, 303)
    assert "Nguồn nội bộ" in req(f"/newsroom?mode=digest&target={target}").text
    before = limits(db)["spent"]
    req("/newsroom/budget", dict(maximum=before + 2, unit=1), 303)
    reservations = [reserve() for _ in range(3)]
    print("budget", reservations)
    assert reservations == [True, True, False]
    login("editor")
    for url, data in [
        ("/newsroom/profile", cfg),
        ("/newsroom/metrics", None),
        ("/newsroom/budget", dict(maximum=0, unit=0)),
    ]:
        assert req(url, data, 303).headers["location"] == "/auth/login"
    req("/newsroom")


PAGES = [
    "/dashboard",
    "/newsroom",
    "/feed",
    "/videos",
    "/editor/video",
    "/voice",
    "/jobs",
    "/sources",
    "/topics",
    "/settings/telegram",
    "/settings/ai-config",
    "/audit",
    "/users",
    "/benchmark",
    "/license",
    "/settings/system",
    "/help",
    "/support",
    "/image-studio",
    "/lipsync",
    "/newsroom/metrics",
    "/newsroom/insights",
    "/newsroom/flow",
    "/newsroom/video-digest",
    "/newsroom?mode=channel",
    "/newsroom?mode=forecast",
    "/newsroom?mode=digest",
    "/newsroom?mode=recovery",
    "/newsroom?mode=watch",
    "/newsroom?mode=hot",
    "/newsroom?mode=video",
]


def advanced():
    from app.services import (
        editorial_flow as f,
        editorial_intelligence as ei,
        digest_video as dv,
    )
    from app.services.voice_studio import _load_vieneu_presets_meta
    from app.config import settings

    assert settings.data_dir.resolve() == Path(tmp.name).resolve()
    login("admin")
    for url in PAGES:
        r = client.get(url, follow_redirects=True)
        print("GET", url, r.status_code, len(r.content), r.url.path)
        assert r.status_code == 200
    req("/newsroom/train", {}, 303)
    db.expire_all()
    model = n.read(db, "forecast")
    print("Forecast", {k: v for k, v in model.items() if k != "weights"})
    assert (
        model["test"] > 0
        and "Dự báo lúc xuất hiện" in req("/newsroom?mode=forecast").text
    )
    ids = [
        str(i)
        for i, t in db.query(n.P.id, n.P.edited_text).filter(n.P.deleted_at.is_(None))
        if t and len(t.split()) > 10
    ]
    req("/newsroom/style", dict(ids=",".join(ids), target=0, enabled="on"), 303)
    db.expire_all()
    print("style", ei.style(db, 0))
    assert ei.style(db, 0)["count"] > 0
    req("/newsroom?mode=channel")
    voices = _load_vieneu_presets_meta()
    cfg = {
        **f.DEFAULT,
        "voice": "Hải Đăng" if "Hải Đăng" in voices else next(iter(voices)),
    }
    resp = client.post(
        "/newsroom/flow/plan",
        json=dict(
            plan=cfg,
            command="Chọn 2 tin trong 24 giờ qua chưa đăng, viết Facebook và tạo video",
        ),
    )
    assert resp.status_code == 200, resp.text
    plan = resp.json()
    print("interpreted", plan)
    assert plan["count"] == 2 and "video" in plan["yes"] and not plan["query"]
    for action in ["save", "preview", "run"]:
        r = client.post("/newsroom/flow/run", json=dict(plan=plan, action=action))
        assert r.status_code == 200, r.text
        if action == "preview":
            assert len(r.json()["items"]) == 2
    key = r.json()["key"]
    assert f.tick()
    db.expire_all()
    job = n.read(db, f.PREFIX + key)
    print("workflow", job["state"], [i["done"] for i in job["items"]])
    assert (
        job["state"] == "done"
        and len(job["items"]) == 2
        and all(i.get("review") for i in job["items"])
    )
    assert not f.tick()
    req("/newsroom/flow")
    cfg.update(yes=["review"], no=["summary", "review"], minimum=50, count=1)
    k = f.submit(db, 1, cfg)
    assert f.tick()
    db.expire_all()
    assert n.read(db, f.PREFIX + k)["items"][0]["branch"] == "no"
    print("branches yes + no, no duplicate job")
    if "--render" in sys.argv:
        assert dv.tick()
        db.expire_all()
        draft = n.read(db, dv.PREFIX + job["video"])
        print("actual render", draft["state"], draft.get("quality"), draft.get("note"))
        assert draft["state"] == "done"
        dest = root / "output/newsroom-v2-qa"
        dest.mkdir(exist_ok=True, parents=True)
        for ext in ["mp4", "srt"]:
            r = req("/newsroom/video-digest/" + job["video"] + "/" + ext)
            (dest / ("bulletin." + ext)).write_bytes(r.content)
        assert not dv.tick()
        req("/newsroom/video-digest")
    login("editor")
    for url in ["/newsroom/train", "/newsroom/style", "/newsroom/insights/sync"]:
        assert req(url, {}, 303).headers["location"] == "/auth/login"
    req("/newsroom/insights", code=303)


def interrupt_flow():
    import time,subprocess
    from app.services import editorial_flow as f
    user=next(u for u in db.query(User).filter_by(is_active=True) if u.role_slug=="admin")
    key=f.submit(db,user.id,dict(f.DEFAULT,count=10,common=['summary','style','check','watch'],yes=['review'],no=['review']))
    from contextlib import closing
    with closing(sqlite3.connect(path)) as observer:
        child=subprocess.Popen([sys.executable,'-c','from app.services.editorial_flow import tick;tick()'],cwd=root,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        try:
            end=time.monotonic()+30
            while time.monotonic()<end and child.poll() is None:
                (value,)=observer.execute("select value from app_settings where key=?",('newsroom.'+f.PREFIX+key,)).fetchone()
                if '"common.summary"' in value:
                    child.terminate()
                    break
                time.sleep(.002)
        finally:
            child.wait(timeout=15)
    db.expire_all()
    old=n.read(db,f.PREFIX+key)
    print("interrupted",old["state"],old["items"][0]["done"])
    assert old["state"]=="running" and old['items'][0]['done']
    assert f.tick()
    db.expire_all()
    done=n.read(db,f.PREFIX+key)
    assert done["state"]=="done" and done['tries']==2 and len(done['items'])==10
    assert all(len(i["done"])==len(set(i['done'])) and i["complete"] for i in done['items'])
    print("recovery",len(done['items']),"completed, duplicate steps 0")
    assert not f.tick()


def voice_retry():
    import asyncio
    from app.services import voice_studio as voice, job_registry as registry
    from app.web.routes.jobs import resume,jobs_list
    user=next(u for u in db.query(User).filter_by(is_active=True) if u.role_slug=="admin")
    post=db.query(n.P).filter(n.P.deleted_at.is_(None),n.P.title!="").order_by(n.P.id.desc()).first()
    assert registry._schema_path().parent==Path(tmp.name).resolve()
    async def check():
        job=voice.start_job(db,user.id,post.title,"vieneu:Hải Đăng",post.id)
        task=voice._job_tasks[job.id]
        key=registry.job_key("voice",job.id)
        for _ in range(200):
            await asyncio.sleep(.025)
            db.refresh(job)
            if job.status=="running":
                break
        assert job.status=="running" and voice.cancel_job(db,job.id)
        await asyncio.gather(task,return_exceptions=True)
        db.refresh(job)
        state=registry.get(key)
        print("Stopped real voice job",job.id,job.status,state["status"])
        assert state['status']=='cancelled'
        assert voice.can_restart_local(job,user.id)
        assert any(r['key']==key and r['can_resume'] for r in jobs_list(user,50,0,None,None,None,False)['jobs'])
        result=await resume(key,user,db)
        assert result['ok']
        await voice._job_tasks[job.id]
        db.refresh(job)
        print('Voice retry',job.status,job.duration_seconds,registry.get(key)['resume_count'])
        assert job.status=='done' and registry.get(key)['resume_count']==1
        assert voice._verify_audio_file(Path(job.output_path))[0]
        out=root/'output/newsroom-v2-qa'
        out.mkdir(exist_ok=True,parents=True)
        (out/'voice-resumed.mp3').write_bytes(Path(job.output_path).read_bytes())
    asyncio.run(check())

def browser():
    import threading, socket, time, uvicorn
    from playwright.sync_api import sync_playwright

    login("admin")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        def serve_local():
            import asyncio
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(server.serve(sockets=[sock]))

        t = threading.Thread(target=serve_local, daemon=True)
        t.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            with sync_playwright() as pw:
                b = pw.chromium.launch(channel="msedge")
                page = b.new_page()
                page.context.add_cookies(
                    [
                        dict(
                            name="inew_session",
                            value=client.cookies["inew_session"],
                            url=origin,
                        )
                    ]
                )
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if route.request.url.startswith(origin + "/")
                        else route.abort()
                    ),
                )
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                if "--advanced" in sys.argv:
                    page.set_default_timeout(10000)
                    for url in PAGES:
                        response = page.goto(
                            origin + url, wait_until="domcontentloaded"
                        )
                        page.wait_for_timeout(170)
                        print(
                            "UI", url, response.status, page.title()[:36], len(errors)
                        )
                        assert response.ok
                    page.goto(origin + "/newsroom/flow")
                    page.locator("#command").fill(
                        "Chọn 3 tin trong 24 giờ qua chưa đăng, viết Facebook"
                    )
                    page.locator("#interpret").click()
                    page.wait_for_function(
                        "document.querySelector('#count').value==='3'"
                    )
                    page.locator("[data-action=preview]").click()
                    page.locator("#matches a").first.wait_for()
                    assert page.locator("#matches a").count() == 3
                    page.locator("[data-lane=common] li").first.drag_to(
                        page.locator("[data-lane=no] ol")
                    )
                    assert page.locator("[data-lane=no] li").count() == 2
                    print("assistant preview 3, drag between branches ok")
                page.goto(origin + "/newsroom")
                for width in [1366, 390]:
                    page.set_viewport_size(dict(width=width, height=850))
                    overflow = page.evaluate(
                        "document.documentElement.scrollWidth-innerWidth"
                    )
                    print("viewport", width, "overflow", overflow)
                    assert overflow <= 1
                page.locator("#nr [data-watch]").first.click()
                page.get_by_text("Bỏ theo dõi", exact=True).first.wait_for()
                page.get_by_text("Đối chiếu nguồn", exact=True).first.click()
                page.locator("#nr textarea").wait_for()
                page.get_by_text("Sản xuất nội dung →", exact=True).click()
                first = page.locator("#bundle-steps li").first
                initial = first.inner_text()
                first.press("ArrowDown")
                assert first.inner_text() != initial
                page.locator("#bundle-start").click()
                page.locator("#bundle-output").get_by_role("textbox").first.wait_for()
                assert page.locator('[aria-label="Văn bản sản xuất"]').count() == 1
                print(
                    "browser",
                    page.locator("#bundle-status").inner_text(),
                    "JS errors",
                    errors,
                )
                assert not errors
                b.close()
        finally:
            server.should_exit = True
            t.join(8)


try:
    if "--interrupt" in sys.argv:
        interrupt_flow()
    if "--voice-retry" in sys.argv:
        voice_retry()
    if "--advanced" in sys.argv:
        advanced()
    if "--only-advanced" not in sys.argv:
        client.cookies.clear()
        run()
    if "--browser" in sys.argv:
        browser()
finally:
    client.close()
    db.close()
    engine.dispose()
    tmp.cleanup()
