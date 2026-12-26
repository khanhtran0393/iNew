from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Request, Depends, Query
from fastapi.responses import RedirectResponse
from app.web.templating import templates
from app.web.auth import get_current_user
from app.database import SessionLocal
from app.benchmark_report import build_report
from app.services.benchmark_service import (
    latency_stats,
    resource_stats,
    hourly_series,
    completeness_history,
    restart_benchmark,
    benchmark_started_at,
    per_source_stats,
    last_completeness_result,
    completeness_check_running,
    run_completeness_check,
    LATENCY_TARGET_SECONDS,
)

router = APIRouter(prefix="/benchmark", tags=["benchmark"])


@router.get("")
def benchmark_view(
    request: Request,
    hours: int = Query(24, ge=0, le=8760),
    user = Depends(get_current_user)
):
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        started_time = benchmark_started_at(db)
    if started_time is not None and started_time.tzinfo is None:
        started_time = started_time.replace(tzinfo=timezone.utc)
    running_hours = round(max(0, (now - started_time).total_seconds() / 3600), 2) if started_time else 0.0
    lat = latency_stats(hours=hours)
    res = resource_stats(hours=hours)
    series = hourly_series(hours=hours)
    c_hist = completeness_history()
    completeness = last_completeness_result()
    source_rows = per_source_stats(hours=hours)
    report = build_report(now=now, started=started_time, hours_run=running_hours,
                          lat=lat, res=res, history=c_hist, series=series,
                          channels=len(source_rows), completeness=completeness)

    return templates.TemplateResponse(
        "benchmark.html",
        {
            "request": request,
            "current_user": user,
            "report": report,
            "target_channels": 20,
            "target_hours": 24,
            "target_latency": LATENCY_TARGET_SECONDS,
            "latency": lat,
            "resources": res,
            "running_hours": running_hours,
            "started": started_time,
            "hours": hours,
            "check_running": completeness_check_running(),
            "completeness_history": c_hist,
            "completeness": completeness,
            "per_source": [row for row in source_rows if row["total"]],
            "silent_sources": [row["source"] for row in source_rows if not row["total"]],
            "series": series,
        }
    )


@router.post("/check")
async def run_benchmark_check(user = Depends(get_current_user)):
    from app.services.tasks import spawn
    spawn(run_completeness_check())
    return RedirectResponse(url="/benchmark", status_code=303)


@router.post("/restart")
def restart_benchmark_endpoint(user = Depends(get_current_user)):
    restart_benchmark()
    return RedirectResponse(url="/benchmark", status_code=303)
