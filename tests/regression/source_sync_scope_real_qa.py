"""Selected-source regression using original code and a real SQLite snapshot.

Default run stops at the original RSS fetch boundary before any network call.
--live-rss completes the saved feed request. No worker, bot, or publisher starts.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-rss", action="store_true")
    parser.add_argument("--live-telegram", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    primary = root / "data/ak_news.db"
    data = Path(tempfile.mkdtemp(prefix="inew-source-sync-qa-"))
    with sqlite3.connect("file:" + primary.as_posix() + "?mode=ro", uri=True) as original, sqlite3.connect(data / "ak_news.db") as copied:
        original.backup(copied)
    os.environ.update(DATABASE_URL="sqlite:///" + (data / "ak_news.db").as_posix(), DATA_ROOT_PATH=str(data))
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True
    from fastapi import HTTPException
    from app.database import SessionLocal
    from app.models import SourceChannel, User
    from app.web.routes.sources import sync_single_source_endpoint
    from app.services.rss_collector import sync_all_rss_sources
    from app.services.telegram_web_collector import sync_public_channels

    with SessionLocal() as db:
        saved = db.query(SourceChannel).filter_by(source_type="rss", is_active=True, is_deleted=False).order_by(SourceChannel.id).all()
        assert len(saved) >= 2, "Requires two actual saved RSS sources"
        selected_id = saved[-1].id
        admin = next(row for row in db.query(User).all() if row.role_slug == "admin")
        before = {row.id: (row.last_fetched_at, row.error_count) for row in db.query(SourceChannel).all()}
        fetched = []

        class BoundaryReached(BaseException):
            pass

        def trace(frame, event, arg):
            if event == "call" and frame.f_globals.get("__name__") == "app.services.rss_collector" and frame.f_code.co_name == "fetch_and_ingest_rss":
                fetched.append(frame.f_locals["source"].id)
                if not args.live_rss:
                    raise BoundaryReached()

        threading.setprofile(trace)
        try:
            try:
                response = asyncio.run(sync_single_source_endpoint(selected_id, admin, db))
            except BoundaryReached:
                response = None
        finally:
            threading.setprofile(None)
        print(json.dumps({"check": "only_selected_rss_fetch", "selected_id": selected_id, "actual_fetched_ids": fetched, "live_network": args.live_rss}, ensure_ascii=False), flush=True)
        assert fetched == [selected_id], "Selected sync fetched unrelated source IDs"
        scheduled = []

        def trace_scheduler(frame, event, arg):
            if event == "call" and frame.f_globals.get("__name__") == "app.services.rss_collector" and frame.f_code.co_name == "fetch_and_ingest_rss":
                scheduled.extend(row.id for row in frame.f_back.f_locals["sources"])
                raise BoundaryReached()

        sys.setprofile(trace_scheduler)
        try:
            try:
                sync_all_rss_sources()
            except BoundaryReached:
                pass
        finally:
            sys.setprofile(None)
        assert sorted(scheduled) == sorted(row.id for row in saved)
        print(json.dumps({"check": "scheduler_preserves_all_active_rss_sources", "scheduled_ids": scheduled}), flush=True)
        empty = asyncio.run(sync_public_channels(source_id=selected_id))
        assert empty["total_channels"] == 0 and empty["new_posts"] == 0
        print("PASS: Telegram selector excludes unrelated RSS source without any network request", flush=True)
        if args.live_telegram:
            telegram = db.query(SourceChannel).filter_by(source_type="telegram", is_active=True, is_deleted=False).first()
            assert telegram is not None, "Requires an actual saved Telegram source"
            telegram_before = telegram.last_fetched_at
            telegram_response = asyncio.run(sync_single_source_endpoint(telegram.id, admin, db))
            db.refresh(telegram)
            feedback = parse_qs(urlsplit(telegram_response.headers["location"]).query)
            expected_feedback = "error" if telegram.error_count else "notice"
            assert telegram_response.status_code == 303 and expected_feedback in feedback
            assert telegram.last_fetched_at != telegram_before
            before[telegram.id] = (telegram.last_fetched_at, telegram.error_count)
            print(json.dumps({"check": "real_saved_telegram_outcome", "source_id": telegram.id, "feedback": expected_feedback, "error_count": telegram.error_count}), flush=True)
        if not args.live_rss:
            inactive = db.query(SourceChannel).filter_by(is_active=False).first()
            if inactive:
                try:
                    asyncio.run(sync_single_source_endpoint(inactive.id, admin, db))
                except HTTPException as exc:
                    assert exc.status_code == 409
                else:
                    raise AssertionError("Inactive source must not report a successful scan")
                assert len(fetched) == 1
                print("PASS: inactive source returns 409 without scanning", flush=True)
            missing = max(before) + 1
            try:
                asyncio.run(sync_single_source_endpoint(missing, admin, db))
            except HTTPException as exc:
                assert exc.status_code == 404
            else:
                raise AssertionError("Missing source must return 404")
            assert len(fetched) == 1
            print("PASS: missing source returns 404 without scanning", flush=True)
            print("PASS: original selected endpoint reaches only the requested RSS fetch boundary", flush=True)
            return

        db.expire_all()
        selected = db.query(SourceChannel).filter_by(id=selected_id).one()
        unchanged = all((row.last_fetched_at, row.error_count) == before[row.id] for row in db.query(SourceChannel).all() if row.id != selected_id)
        notice = parse_qs(urlsplit(response.headers["location"]).query)
        assert response.status_code == 303 and unchanged
        assert selected.last_fetched_at != before[selected_id][0]
        expected = "error" if selected.error_count else "notice"
        assert expected in notice, (selected.error_count, notice)
        print(json.dumps({"check": "real_feed_outcome_and_feedback", "unrelated_scan_states_unchanged": unchanged, "rss_error_count": selected.error_count, "feedback": expected, "redirect_status": response.status_code}, ensure_ascii=False), flush=True)

    print(json.dumps({"passed": True, "snapshot": str(data), "source_application_mutations": 0, "external_messages_sent": 0}), flush=True)


if __name__ == "__main__":
    main()
