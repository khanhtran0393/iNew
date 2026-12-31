import os
import sys

# Clean-Room: Zero bytecode generation
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import asyncio
import logging
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from app.config import settings
from app.version import VERSION, BUILD_ID, RUNTIME_VARIANT
from app.resources import get_asset_path
from app.init_db import init_db
from app.services.licensing import evaluate_state, license_enforced
from app.services.tasks import spawn

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("inew")

_background_tasks = []
_bot_instance = None
_dp_instance = None
_bot_task = None
_bot_lock = asyncio.Lock()
_startup_complete = False


async def outbox_worker_loop():
    logger.info("Outbox Dispatcher background worker started.")
    while True:
        try:
            from app.services.outbox_dispatcher import dispatch_pending_outbox
            await dispatch_pending_outbox(check_backoff=True)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in outbox dispatcher: {e}")
        await asyncio.sleep(5)


async def rss_sync_worker_loop():
    logger.info("RSS Mainstream News Collector background worker started.")
    while True:
        try:
            from app.services.rss_collector import sync_all_rss_sources
            await asyncio.to_thread(sync_all_rss_sources, due_only=True)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in RSS sync worker: {e}")
        await asyncio.sleep(300)


async def _stop_bot_unlocked():
    global _bot_instance, _dp_instance, _bot_task
    task, bot = _bot_task, _bot_instance
    _bot_task = _bot_instance = _dp_instance = None
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if bot is not None:
        await bot.session.close()


async def stop_bot():
    async with _bot_lock:
        await _stop_bot_unlocked()


async def _start_bot_unlocked():
    global _bot_instance, _dp_instance, _bot_task
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.info("Chưa có token bot. Bỏ qua khởi động Telegram Bot.")
        return {"ok": False, "state": "not_configured", "error": "Chưa cấu hình Bot Token."}
    bot = None
    try:
        from aiogram import Bot, Dispatcher
        from app.services.telegram_bot import setup_bot_handlers
        bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
        dp = Dispatcher()
        setup_bot_handlers(dp)
        me = await asyncio.wait_for(bot.get_me(), timeout=15)
        logger.info(f"Telegram Editorial Bot @{me.username} polling started.")
        _bot_instance = bot
        _dp_instance = dp
        _bot_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="telegram_bot_polling")
        _background_tasks.append(_bot_task)
        return {"ok": True, "state": "running", "username": me.username}
    except Exception as e:
        if bot is not None:
            await bot.session.close()
        _bot_instance = _dp_instance = _bot_task = None
        logger.error(f"Failed to start Telegram Bot: {e}")
        return {"ok": False, "state": "error", "error": "Không khởi động được Bot; kiểm tra token và kết nối Telegram."}


async def start_bot():
    async with _bot_lock:
        if _bot_task is not None and not _bot_task.done():
            return {"ok": True, "state": "running"}
        await _stop_bot_unlocked()
        return await _start_bot_unlocked()


async def restart_bot():
    async with _bot_lock:
        await _stop_bot_unlocked()
        return await _start_bot_unlocked()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _startup_complete
    _startup_complete = False
    # Startup
    logger.info(f"Starting {settings.APP_NAME} v{settings.VERSION}...")
    init_db()
    from app.services.runtime_config import apply_saved_config
    apply_saved_config()

    from app.services.job_registry import recover_dead_owners, sync_history
    from app.database import SessionLocal
    with SessionLocal() as registry_db:
        sync_history(registry_db)
    from app.services.job_registry import mark_history_sync_completed
    mark_history_sync_completed()
    recover_dead_owners()

    try:
        from app.services.voice_studio import recover_pending_voice_jobs
        recover_pending_voice_jobs()
    except Exception as e:
        logger.warning(f"Could not run voice job recovery: {e}")

    try:
        from app.services.auto_video_service import recover_pending_video_jobs
        recovered = recover_pending_video_jobs()
        logger.info("Recovered %d interrupted video jobs.", recovered)
    except Exception as e:
        logger.warning(f"Could not run video job recovery: {e}")

    from app.services.lipsync_service import recover_pending_lipsync_jobs
    logger.info("Recovered %d interrupted voice/video composition jobs.", recover_pending_lipsync_jobs())
    from app.services.tasks import registry_worker_loop
    _background_tasks.append(asyncio.create_task(registry_worker_loop(), name="job_ownership"))

    # Core background tasks
    from app.services.newsroom import worker as newsroom_worker
    from app.services.digest_video import worker as digest_worker
    from app.services.news_insights import worker as insights_worker
    from app.services.editorial_flow import worker as editorial_worker
    for task, name in ((digest_worker,"local_bulletins"), (insights_worker,"channel_metrics"), (editorial_worker,"editorial_drafts")):
        _background_tasks.append(asyncio.create_task(task(), name=name))
    _background_tasks.append(asyncio.create_task(newsroom_worker(),name="newsroom_digest"))
    _background_tasks.append(asyncio.create_task(outbox_worker_loop()))
    _background_tasks.append(asyncio.create_task(rss_sync_worker_loop()))
    _background_tasks.append(asyncio.create_task(start_bot()))
    from app.services.updates import update_worker_loop
    _background_tasks.append(asyncio.create_task(update_worker_loop(), name="update_metadata"))

    # Launch automated backend daemon workers
    try:
        from app.services.backup_service import backup_worker_loop
        _background_tasks.append(asyncio.create_task(backup_worker_loop()))
        logger.info("Automated SQLite Gzip backup worker loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize backup worker: {e}")

    try:
        from app.services.benchmark_service import benchmark_worker_loop
        _background_tasks.append(asyncio.create_task(benchmark_worker_loop()))
        logger.info("Benchmark telemetry worker loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize benchmark worker: {e}")

    try:
        from app.services.maintenance_service import maintenance_worker_loop
        _background_tasks.append(asyncio.create_task(maintenance_worker_loop()))
        logger.info("Automated disk & storage maintenance worker loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize maintenance worker: {e}")

    try:
        from app.services.article_fetcher import article_worker_loop
        _background_tasks.append(asyncio.create_task(article_worker_loop()))
        logger.info("Automated Trafilatura article extractor loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize article extractor worker: {e}")

    try:
        from app.services.auto_video_service import auto_video_worker_loop
        _background_tasks.append(asyncio.create_task(auto_video_worker_loop()))
        logger.info("Automated video production scheduler loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize auto video worker: {e}")

    try:
        from app.services.auto_publish_service import auto_publish_worker_loop
        _background_tasks.append(asyncio.create_task(auto_publish_worker_loop()))
        logger.info("Automatic publication worker loop initialized (disabled by default).")
    except Exception as e:
        logger.warning(f"Could not initialize auto publication worker: {e}")

    try:
        from app.services.telegram_web_collector import telegram_web_worker_loop
        _background_tasks.append(asyncio.create_task(telegram_web_worker_loop()))
        logger.info("Public Telegram web channel collector loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize telegram web worker: {e}")

    try:
        from app.services.web_news_collector import web_news_worker_loop
        _background_tasks.append(asyncio.create_task(web_news_worker_loop()))
        logger.info("Automated newspaper web news crawler worker loop initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize web news worker: {e}")

    try:
        from app.services.telegram_ingestion import ingestion_service
        ingestion_task = asyncio.create_task(ingestion_service.start())
        _background_tasks.append(ingestion_task)
        logger.info("Telegram MTProto live ingestion service initialized.")
    except Exception as e:
        logger.warning(f"Could not initialize telegram ingestion service: {e}")

    _startup_complete = True
    yield

    # Shutdown
    _startup_complete = False
    await stop_bot()
    try:
        from app.telegram_login import cancel_login
        await cancel_login()
        from app.services.telegram_ingestion import ingestion_service
        await ingestion_service.stop()
    except Exception:
        pass

    for t in _background_tasks:
        t.cancel()
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
    _background_tasks.clear()
    from app.services.tasks import shutdown_tasks
    remaining = await shutdown_tasks()
    if not remaining:
        from app.services.tasks import close_sync_worker_loop
        await asyncio.to_thread(close_sync_worker_loop, 5)
    logger.info("Shutdown completed.")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.VERSION,
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Static assets mount
static_dir = get_asset_path("app/web/static")
if static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

outputs_dir = settings.outputs_dir
outputs_dir.mkdir(parents=True, exist_ok=True)
app.mount("/outputs", StaticFiles(directory=str(outputs_dir)), name="outputs")


@app.middleware("http")
async def license_gate(request: Request, call_next):
    path = request.url.path
    # Exempt endpoints
    exempt_prefixes = (
        "/license", "/static", "/outputs", "/auth/login", "/auth/logout",
        "/auth", "/login", "/logout",
        "/setup", "/health", "/docs", "/openapi.json",
        "/api/flow", "/flow", "/api/settings/flow"
    )
    if any(path.startswith(p) for p in exempt_prefixes):
        return await call_next(request)

    if license_enforced():
        state = evaluate_state()
        if not state.get("licensed"):
            return RedirectResponse(url="/license", status_code=303)

    return await call_next(request)


@app.exception_handler(HTTPException)
async def http_exception_redirect_handler(request: Request, exc: HTTPException):
    if exc.status_code in (401, 403):
        path = request.url.path
        accept = request.headers.get("accept", "")
        if path.startswith(("/api/", "/flow/")) or "application/json" in accept or "application/json" in request.headers.get("content-type", ""):
            return JSONResponse(
                status_code=exc.status_code,
                content={"ok": False, "error": exc.detail, "detail": exc.detail}
            )
        return RedirectResponse(url="/auth/login", status_code=303)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/")
def root_redirect():
    from app.services.runtime_config import setup_completed
    if not setup_completed():
        return RedirectResponse(url="/setup", status_code=303)
    return RedirectResponse(url="/dashboard", status_code=303)


@app.get("/health/live")
def health_live():
    return {"status": "ok"}


@app.get("/health/info")
def health_info():
    return {
        "status": "ok", "app": "iNew", "one_click_flow": True,
        "version": VERSION, "build_id": BUILD_ID,
        "runtime_variant": RUNTIME_VARIANT,
    }


@app.get("/health/ready")
def health_ready():
    if not _startup_complete:
        return JSONResponse(status_code=503, content={"status": "starting"})
    try:
        from sqlalchemy import text
        from app.database import engine
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "not_ready", "database": "unavailable"})
    return {"status": "ready", "database": "ok"}


# Import and register routers
def _include_routes():
    from app.web.routes.auth_routes import router as auth_router
    from app.web.routes.dashboard import router as dashboard_router
    from app.web.routes.posts import router as posts_router
    from app.web.routes.sources import router as sources_router
    from app.web.routes.license_routes import router as license_router
    from app.web.routes.settings_routes import router as settings_router
    from app.web.routes.api_routes import router as api_router
    from app.web.routes.voice import router as voice_router
    from app.web.routes.videos import router as videos_router
    from app.web.routes.lipsync import router as lipsync_router
    from app.web.routes.studio import router as studio_router
    from app.web.routes.one_click import router as one_click_router
    from app.web.routes.users import router as users_router
    from app.web.routes.topics import router as topics_router
    from app.web.routes.audit import router as audit_router
    from app.web.routes.benchmark import router as benchmark_router
    from app.web.routes.setup_routes import router as setup_router
    from app.web.routes.system_routes import router as system_router
    from app.web.routes.image_studio import router as image_studio_router
    from app.web.routes.jobs import router as jobs_router
    from app.web.routes.readiness import router as readiness_router

    app.include_router(auth_router)
    app.include_router(dashboard_router)
    from app.web.routes.newsroom import router as newsroom_router
    from app.web.routes.news_metrics import router as metrics_router
    from app.web.routes.digest_video import router as digest_router
    from app.web.routes.news_insights import router as insights_router
    from app.web.routes.editorial_flow import router as editorial_router
    app.include_router(digest_router)
    app.include_router(insights_router)
    app.include_router(editorial_router)
    app.include_router(newsroom_router)
    app.include_router(metrics_router)
    app.include_router(posts_router)
    app.include_router(sources_router)
    app.include_router(license_router)
    app.include_router(settings_router)
    app.include_router(api_router)
    app.include_router(voice_router)
    app.include_router(videos_router)
    app.include_router(lipsync_router)
    app.include_router(studio_router)
    app.include_router(one_click_router)
    app.include_router(image_studio_router)
    app.include_router(users_router)
    app.include_router(topics_router)
    app.include_router(audit_router)
    app.include_router(benchmark_router)
    app.include_router(setup_router)
    app.include_router(system_router)
    app.include_router(jobs_router)
    app.include_router(readiness_router)

try:
    _include_routes()
except Exception as e:
    logger.exception(f"CRITICAL: Failed to include application routers: {e}")
    raise
