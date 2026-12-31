from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import PublishTarget, User
from app.services import news_insights as insights
from app.services import newsroom as news
from app.web.auth import require_roles, require_admin
from app.web.templating import templates

router = APIRouter(tags=["newsroom"])
reader = require_roles(["admin", "lead"])


@router.get("/newsroom/insights")
def home(request:Request, target:int=0, source:int=0, hours:int=Query(24,ge=1,le=2160),
         minimum:int=Query(1,ge=1,le=100), user:User=Depends(reader), db:Session=Depends(get_db)):
    options = []
    for item in db.query(PublishTarget).order_by(PublishTarget.name):
        config = insights.consent(db,item)
        options.append(dict(id=item.id, name=item.name, platform=item.platform,
                            eligible=insights.eligible(item), enabled=bool(config),
                            stats={k:config.get(k) for k in ("last","updated","errors","skipped","logs")}))
    if target and target not in {o["id"] for o in options}:
        raise HTTPException(404,"Không tìm thấy kênh.")
    return templates.TemplateResponse("news_insights.html",dict(
        request=request,current_user=user,target=target,source=source,hours=hours,minimum=minimum,
        options=options, **insights.coverage(db,hours,target,source,minimum)))


@router.post("/newsroom/insights/sync")
def toggle(request:Request, target:int=Form(), enabled:bool=Form(),
           user:User=Depends(require_admin), db:Session=Depends(get_db)):
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403,"Chỉ nhận lệnh từ giao diện iNew.")
    channel=db.get(PublishTarget,target)
    if not channel or (enabled and not insights.eligible(channel)):
        raise HTTPException(422,"Kênh không hỗ trợ hoặc chưa có kết nối.")
    news.save(db,f"sync.{target}",dict(identity=insights.identity(channel)) if enabled else {})
    return RedirectResponse(f"/newsroom/insights?target={target}#sync",303)
