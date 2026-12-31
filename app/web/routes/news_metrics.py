"""Read-only usage and publishing dashboard. Dates are Vietnamese civil dates."""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Request

from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    AppSetting,
    AiUsageLog as AI,
    PublishLog,
    PublishTarget,
    RawPost,
    User,
)
from app.web.auth import require_roles, require_admin
from app.services.news_budget import breakdown, limits
from app.services.newsroom import save, read, utc
import json
from fastapi import Form
from fastapi.responses import RedirectResponse
from app.web.templating import templates

router = APIRouter(tags=["newsroom"])
VN = timedelta(hours=7)
reader = require_roles(["admin", "lead"])


@router.get("/newsroom/metrics")
def news_metrics(
    request: Request,
    month: str = "",
    post: int | None = None,
    user: User = Depends(reader),
    db: Session = Depends(get_db),
):
    today = datetime.now(timezone(VN)).date()
    try:
        first = (
            datetime.strptime(month, "%Y-%m").date() if month else today.replace(day=1)
        )
        if not 1900 <= first.year <= 2200:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Tháng không hợp lệ")
    end = (first + timedelta(days=32)).replace(day=1)
    start_utc = datetime.combine(first, time.min) - VN
    end_utc = datetime.combine(end, time.min) - VN
    days = [first + timedelta(days=i) for i in range((end - first).days)]
    logs = (
        db.query(
            PublishLog.created_at,
            PublishLog.raw_post_id,
            PublishLog.status,
            PublishLog.publish_target_id,
            PublishTarget.name,
            PublishTarget.platform,
            RawPost.title,
        )
        .outerjoin(PublishTarget, PublishLog.publish_target_id == PublishTarget.id)
        .outerjoin(RawPost, PublishLog.raw_post_id == RawPost.id)
        .filter(PublishLog.created_at >= start_utc, PublishLog.created_at < end_utc)
    )
    if post:
        logs = logs.filter(PublishLog.raw_post_id == post)
    channels, calendar = defaultdict(Counter), defaultdict(list)
    posts = defaultdict(set)
    entries = []
    feedback = read(db, "performance")
    for stamp, pid, status, tid, name, platform, title in logs.order_by(
        PublishLog.created_at
    ):
        local = stamp + VN
        channel = f"{name or 'Kênh đã xóa'} · {platform or '—'} #{tid}"
        channels[channel][status] += 1
        posts[channel].add(pid)
        if status == "success":
            entries.append(
                dict(
                    pid=pid,
                    tid=tid,
                    name=channel,
                    stats=feedback.get(f"{tid}.{pid}", {}),
                )
            )
        calendar[local.date()].append(
            (local.strftime("%H:%M"), pid, status, channel, title)
        )

    # Retain day boundaries without relying on vendor-specific SQL date modifiers.
    usage = db.query(
        AI.created_at,
        AI.provider,
        AI.model,
        AI.task,
        AI.prompt_tokens,
        AI.completion_tokens,
        AI.success,
        AI.raw_post_id,
    ).filter(AI.created_at >= start_utc, AI.created_at < end_utc)
    if post:
        usage = usage.filter(AI.raw_post_id == post)
    rates, daily = {}, defaultdict(Counter)
    for stamp, provider, model, task, prompt, completion, ok, pid in usage.yield_per(
        500
    ):
        label = (provider or "—", model or "—", task or "—")
        key = sha256(repr(label).encode()).hexdigest()[:24]
        rates[key] = label
        row = daily[((stamp + VN).date().isoformat(), key)]
        row.update(
            calls=1,
            failed=int(not ok),
            prompt=prompt or 0,
            output=completion or 0,
            unknown=int(not prompt and not completion),
        )
    targets = (
        db.query(PublishTarget.id, PublishTarget.name, PublishTarget.platform)
        .filter(PublishTarget.is_active.is_(True))
        .order_by(PublishTarget.name)
        .all()
    )
    holds = [
        json.loads(v)
        for (v,) in db.query(AppSetting.value)
        .filter(AppSetting.key.like("newsroom.hold.%"))
        .order_by(AppSetting.updated_at.desc())
        .limit(100)
    ]
    return templates.TemplateResponse(
        "news_metrics.html",
        dict(
            holds=holds,
            entries=entries,
            budget=limits(db),
            reservations=breakdown(db),
            request=request,
            current_user=user,
            days=days,
            today=today,
            channels=dict(channels),
            distinct_posts={k: len(v) for k, v in posts.items()},
            calendar=dict(calendar),
            targets=targets,
            rates=rates,
            first=first,
            prev=first - timedelta(days=1),
            after=end,
            post=post,
            usage=[
                dict(day=day, key=key, **info) for (day, key), info in daily.items()
            ],
            calls=sum(x["calls"] for x in daily.values()),
            successes=sum(x["success"] for x in channels.values()),
            pending=sum(x["manual_ready"] for x in channels.values()),
        ),
    )


@router.post("/newsroom/budget")
def set_budget(
    maximum: int = Form(ge=0, le=10**12),
    unit: int = Form(ge=0, le=10**12),
    image: int | None = Form(None, ge=0, le=10**12),
    voice: int | None = Form(None, ge=0, le=10**12),
    video: int | None = Form(None, ge=0, le=10**12),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rates = {name: unit if value is None else value for name, value in
             (("unit", unit), ("image", image), ("voice", voice), ("video", video))}
    if maximum and any(not 0 < value <= maximum for value in rates.values()):
        raise HTTPException(422, "Dự phòng phải dương và không vượt quá ngân sách.")
    save(db, "budget", dict(maximum=maximum, **rates))
    return RedirectResponse("/newsroom/metrics", 303)


@router.post("/newsroom/feedback")
def save_feedback(
    pid: int = Form(),
    target: int = Form(),
    views: int = Form(ge=0, le=10**12),
    interactions: int = Form(ge=0, le=10**12),
    month: str = Form(pattern=r"^\d{4}-\d{2}$"),
    user: User = Depends(reader),
    db: Session = Depends(get_db),
):
    if (
        not db.query(PublishLog.id)
        .filter_by(raw_post_id=pid, publish_target_id=target, status="success")
        .first()
    ):
        raise HTTPException(404, "Chưa có lượt đăng thành công.")
    feedback = read(db, "performance")
    feedback[f"{target}.{pid}"] = dict(views=views, interactions=interactions)
    save(db, "performance", feedback)
    return RedirectResponse("/newsroom/metrics?month=" + month, 303)


@router.post("/newsroom/hold")
def hold_post(
    pid: int = Form(),
    target: int = Form(),
    due: str = Form(""),
    paused: bool = Form(False),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    channel = db.query(PublishTarget).filter_by(id=target, is_active=True).first()
    if (
        not channel
        or not db.query(RawPost.id).filter_by(id=pid, deleted_at=None).first()
    ):
        raise HTTPException(404, "Không tìm thấy tin hoặc kênh.")
    if not paused:
        try:
            if datetime.strptime(due, "%Y-%m-%dT%H:%M") <= utc() + VN:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Chọn giờ trong tương lai.")
    save(
        db,
        f"hold.{target}.{pid}",
        dict(name=channel.name, pid=pid, due=due, paused=paused),
    )
    return RedirectResponse("/newsroom/metrics", 303)
