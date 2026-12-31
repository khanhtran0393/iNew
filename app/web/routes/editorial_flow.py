import json
import re
import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.database import get_db
from app.models import AppSetting, RawPost
from app.services import (
    editorial_flow as flow,
    editorial_intelligence as ei,
    newsroom as n,
)
from app.services.voice_studio import _load_vieneu_presets_meta
from app.web.auth import require_admin, require_editor
from app.web.templating import templates
from app.web.routes.newsroom import channels

router = APIRouter(prefix="/newsroom", tags=["newsroom"])


@router.post("/train")
def train(target: int = 0, user=Depends(require_admin), db=Depends(get_db)):
    channels(db, target)
    try:
        ei.train(db)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return RedirectResponse(f"/newsroom?mode=forecast&target={target}", 303)


@router.post("/style")
def style(
    target: int = Form(),
    ids: str = Form("", max_length=800),
    enabled: bool = Form(False),
    user=Depends(require_admin),
    db=Depends(get_db),
):
    channels(db, target)
    if not re.fullmatch(r"[\d, \t]*", ids):
        raise HTTPException(422, "Chỉ nhập mã bài, phân tách bằng dấu phẩy.")
    keys = {int(v) for v in re.findall(r"\d+", ids)}
    if len(keys) > 50 or any(k > 2**63 - 1 for k in keys):
        raise HTTPException(422, "Tối đa 50 mã hợp lệ.")
    valid = {
        i
        for i, text in db.query(RawPost.id, RawPost.edited_text).filter(
            RawPost.id.in_(keys), RawPost.deleted_at.is_(None)
        )
        if len((text or "").split()) >= 10
    }
    if keys - valid:
        raise HTTPException(
            422,
            "Không có bản biên tập đủ 10 từ cho mã "
            + ", ".join(map(str, keys - valid)),
        )
    n.save(db, f"examples.{target}", dict(ids=sorted(keys), enabled=enabled))
    return RedirectResponse(f"/newsroom?mode=channel&target={target}", 303)


@router.get("/flow")
def home(
    request: Request, target: int = 0, user=Depends(require_editor), db=Depends(get_db)
):
    options = channels(db, target)
    voices = list(_load_vieneu_presets_meta())
    cfg = {
        **flow.DEFAULT,
        "target": target,
        "voice": ("Hải Đăng" if "Hải Đăng" in voices else next(iter(voices), "")),
        **n.read(db, f"flow.{user.id}.{target}"),
    }
    jobs = []
    for (raw,) in (
        db.query(AppSetting.value)
        .filter(AppSetting.key.like("newsroom." + flow.PREFIX + "%"))
        .order_by(AppSetting.created_at.desc())
    ):
        job = json.loads(raw)
        if job["user"] == user.id and job["plan"]["target"] == target:
            jobs.append(job)
            if len(jobs) >= 15:
                break
    return templates.TemplateResponse(
        "editorial_flow.html",
        dict(
            request=request,
            current_user=user,
            channels=options,
            voices=voices,
            plan=cfg,
            target=target,
            actions=flow.ACTIONS,
            conditions=flow.CONDITIONS,
            jobs=jobs,
        ),
    )


@router.post("/flow/plan")
def plan(payload: dict, user=Depends(require_editor), db=Depends(get_db)):
    try:
        cfg = flow.validate(payload.get("plan"))
        channels(db, cfg["target"])
        command = str(payload.get("command", "")).strip()[:600]
        if payload.get("local"):
            schema = {
                **flow.DEFAULT,
                "common": list(flow.ACTIONS),
                "condition": list(flow.CONDITIONS),
            }
            system = f"Chỉ trả JSON theo các trường {json.dumps(schema, ensure_ascii=False)}. Chọn một condition. common,yes,no là danh sách mã bước. query chỉ gồm từ khóa tiêu đề. Không đăng thật."
            with httpx.Client(
                base_url="http://127.0.0.1:11434", timeout=60, trust_env=False
            ) as client:
                tags = (
                    client.get("/api/tags", timeout=3)
                    .raise_for_status()
                    .json()["models"]
                )
                tags=[v for v in tags if v.get("size",0)>0 and "cloud" not in v["name"].lower() and not v.get("remote_host")]
                if not tags:
                    raise ValueError("Chưa có mô hình Ollama tại máy.")
                model = next(
                    (v["name"] for v in tags if "llama3.2" in v["name"]),
                    tags[0]["name"],
                )
                res = client.post(
                    "/api/generate",
                    json=dict(
                        model=model,
                        system=system,
                        prompt=command,
                        stream=False,
                        format="json",
                    ),
                ).raise_for_status()
                proposed = json.loads(res.json()["response"])
                if not isinstance(proposed, dict):
                    raise ValueError("Mô hình không trả cấu hình hợp lệ.")
                proposed.update(target=cfg["target"], voice=cfg["voice"])
        else:
            proposed = flow.interpret(command, cfg)
        return flow.validate(proposed)
    except httpx.HTTPError as exc:
        raise HTTPException(
            503, "Ollama chưa sẵn sàng. Dùng bộ phân tích tích hợp tại máy."
        ) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/flow/run")
def submit(payload: dict, user=Depends(require_editor), db=Depends(get_db)):
    try:
        cfg = flow.validate(payload.get("plan"))
        channels(db, cfg["target"])
        action = payload.get("action")
        if action == "save":
            n.save(db, f"flow.{user.id}.{cfg['target']}", cfg)
            return {"message": "Đã lưu quy trình cho tài khoản và kênh này."}
        if action == "preview":
            return {
                "items": [
                    dict(
                        title=e["title"],
                        id=e["id"],
                        score=e["score"],
                        sources=e["sources"],
                    )
                    for e in flow.selection(db, cfg)
                ]
            }
        if action == "run":
            return {"key": flow.submit(db, user.id, cfg)}
        raise ValueError("Thao tác không hợp lệ")
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/flow/retry/{job_id}")
def retry(job_id: str, user=Depends(require_editor), db=Depends(get_db)):
    key = flow.PREFIX + job_id
    job = n.read(db, key)
    if job.get("user") != user.id or job.get("state") != "failed":
        raise HTTPException(409, "Chỉ tiếp tục được quy trình bị lỗi của bạn.")
    job.update(state="queued", after="", error="", tries=0)
    n.save(db, key, job)
    return RedirectResponse("/newsroom/flow?target=" + str(job["plan"]["target"]), 303)
