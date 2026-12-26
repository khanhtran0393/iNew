import re
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session
from sqlalchemy import func, update

from app.config import settings
from app.database import SessionLocal
from app.models import SourceChannel, RawPost, RawPostStatus, MediaItem, MediaType
from app.services.deduplication import compute_text_hash, check_deduplication, normalize_post_text
from app.services.media_storage import (
    prepare_media_target_path,
    dedupe_media_item,
    file_sha256,
    verify_image_integrity,
    source_quota_allows,
    add_source_usage
)
from app.services.outbox_dispatcher import queue_post_notifications
from app.services.media_fetcher import download_image_to_disk, download_video_to_disk
from app.services.telegram_sources import telegram_source_parts
from app.services.source_retry import source_scan_due
from app.services.source_scan_lock import try_acquire_source_scan

logger = logging.getLogger("ak_news.telegram_web")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
CHECK_INTERVAL = 120
FIRST_RUN_LIMIT = 50


def parse_preview_page(html: str, channel_username: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    items = []

    for msg in soup.find_all("div", class_=lambda c: c and "tgme_widget_message" in c):
        data_post = msg.get("data-post", "")
        if not data_post:
            continue

        parts = data_post.split("/")
        msg_id = int(parts[-1]) if len(parts) > 1 and parts[-1].isdigit() else 0

        # Message Text
        text_el = msg.find("div", class_="tgme_widget_message_text")
        raw_text = text_el.get_text(separator="\n").strip() if text_el else ""

        # Date & Time
        time_el = msg.find("time")
        dt_val = None
        if time_el and time_el.get("datetime"):
            try:
                dt_val = datetime.fromisoformat(time_el["datetime"].replace("Z", "+00:00"))
            except Exception:
                pass
        if not dt_val:
            dt_val = datetime.now(timezone.utc)

        # Photos
        photos = []
        for photo_wrap in msg.find_all("a", class_=lambda c: c and "tgme_widget_message_photo_wrap" in c):
            style = photo_wrap.get("style", "")
            match = re.search(r"background-image:url\('([^']+)'\)", style)
            if match:
                photos.append(match.group(1))

        # Videos. Public previews sometimes expose only metadata, in which case
        # the caller records an explicit blocker instead of claiming a download.
        video_node = msg.find("video")
        video_source = video_node.find("source") if video_node else None
        video_url = None
        if video_node:
            video_url = video_node.get("src") or (video_source.get("src") if video_source else None)
        has_video = bool(msg.find("i", class_="message_video_duration") or video_node)

        if raw_text or photos or has_video:
            items.append({
                "message_id": msg_id,
                "data_post": data_post,
                "text": raw_text,
                "date": dt_val,
                "photos": photos,
                "has_video": has_video,
                "video_url": video_url,
                "source_url": f"https://t.me/{data_post}",
            })

    return items


def _record_channel_scan(source_id: int, succeeded: bool) -> None:
    with SessionLocal() as db:
        db.execute(update(SourceChannel).where(SourceChannel.id == source_id).values(
            last_fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),
            error_count=0 if succeeded else func.coalesce(SourceChannel.error_count, 0) + 1,
        ))
        db.commit()


async def sync_public_channels(client: Optional[httpx.AsyncClient] = None, *, source_id: Optional[int] = None,
                               due_only: bool = False) -> Dict[str, Any]:
    total_new = 0
    total_dups = 0
    total_channels = 0
    failed_channels = 0
    errors: List[Dict[str, Any]] = []

    channels_info = []
    db: Session = SessionLocal()
    try:
        query = (
            db.query(SourceChannel)
            .filter(
                SourceChannel.source_type == "telegram",
                SourceChannel.is_active == True,
                SourceChannel.is_deleted.is_(False),
            )
        )
        if source_id is not None:
            query = query.filter(SourceChannel.id == source_id)
        channels = query.all()
        for sc in channels:
            u, _ = telegram_source_parts(sc)
            due = not due_only or source_scan_due(
                last_fetched_at=sc.last_fetched_at,
                error_count=sc.error_count,
                interval_seconds=CHECK_INTERVAL,
            )
            if u and due:
                channels_info.append((sc.id, u))
        total_channels = len(channels_info)
    except Exception as e:
        db.rollback()
        logger.error(f"Error querying active telegram channels: {e}")
        return {"total_channels": 0, "new_posts": 0, "duplicates": 0, "failed_channels": 1}
    finally:
        db.close()

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers={"User-Agent": UA})
    try:
        for sc_id, username in channels_info:
            scan_lock = try_acquire_source_scan("telegram", sc_id)
            if scan_lock is None:
                continue
            preview_url = f"https://t.me/s/{username}"
            try:
                channel_failed = False
                resp = await client.get(preview_url)
                if resp.status_code != 200:
                    logger.warning(f"Failed to fetch Telegram preview for @{username}: HTTP {resp.status_code}")
                    failed_channels += 1
                    errors.append({"source_id": sc_id, "username": username, "message": f"Telegram preview returned HTTP {resp.status_code}"})
                    _record_channel_scan(sc_id, False)
                    continue

                parsed_items = parse_preview_page(resp.text, username)
                if not parsed_items and BeautifulSoup(resp.text, "html.parser").find(class_="tgme_channel_info") is None:
                    raise ValueError("Telegram did not return a public channel preview")
                for item in parsed_items[-FIRST_RUN_LIMIT:]:
                    msg_id = item["message_id"]
                    if not msg_id:
                        continue

                    # Check if already saved
                    is_existing = False
                    db = SessionLocal()
                    try:
                        existing = (
                            db.query(RawPost)
                            .filter(RawPost.source_id == sc_id, RawPost.telegram_message_id == msg_id)
                            .first()
                        )
                        if existing:
                            is_existing = True
                    except Exception as e:
                        db.rollback()
                        logger.error(f"Error checking existing post for @{username}: {e}")
                    finally:
                        db.close()

                    if is_existing:
                        total_dups += 1
                        continue

                    text = item["text"]
                    text_hash = compute_text_hash(text) if text else None

                    is_dup = False
                    post_id = None
                    saved_post = None

                    db = SessionLocal()
                    try:
                        if text:
                            norm = normalize_post_text(text)
                            is_dup, _ = check_deduplication(norm, db=db)

                        post = RawPost(
                            source_id=sc_id,
                            telegram_message_id=msg_id,
                            cleaned_text=text,
                            text_hash=text_hash,
                            source_url=item["source_url"],
                            status=RawPostStatus.DUPLICATE.value if is_dup else RawPostStatus.NEW.value,
                            created_at=item["date"],
                        )
                        db.add(post)
                        db.commit()
                        db.refresh(post)
                        post_id = post.id
                        saved_post = post
                    except Exception as e:
                        db.rollback()
                        logger.error(f"Failed to save telegram post {msg_id}: {e}")
                        channel_failed = True
                        continue
                    finally:
                        db.close()

                    # Download photos outside long DB lock
                    photos_to_attach = []
                    for idx, photo_url in enumerate(item.get("photos", [])[:5]):
                        tgt_path = prepare_media_target_path(post_id, f"photo_{idx}.jpg")
                        ok = await download_image_to_disk(photo_url, tgt_path, client=client)
                        if ok and tgt_path.exists():
                            photos_to_attach.append((str(tgt_path), tgt_path.stat().st_size))

                    video_to_attach = None
                    if item.get("has_video"):
                        video_url = item.get("video_url")
                        if not video_url:
                            channel_failed = True
                            errors.append({"source_id": sc_id, "username": username, "message": f"Telegram post {msg_id}: no direct downloadable video URL in public preview"})
                        else:
                            target_video = prepare_media_target_path(post_id, f"video_{msg_id}.mp4")
                            video_ok = await download_video_to_disk(video_url, target_video, client=client)
                            if video_ok and target_video.is_file() and target_video.stat().st_size:
                                video_to_attach = (str(target_video), target_video.stat().st_size, video_url)
                            else:
                                target_video.unlink(missing_ok=True)
                                channel_failed = True
                                errors.append({"source_id": sc_id, "username": username, "message": f"Telegram post {msg_id}: video could not be safely downloaded or validated"})

                    if photos_to_attach or video_to_attach:
                        db = SessionLocal()
                        try:
                            if video_to_attach:
                                v_path, v_size, v_url = video_to_attach
                                if source_quota_allows(db, sc_id, v_size):
                                    video_path = Path(v_path)
                                    if dedupe_media_item(db, post_id, video_path):
                                        video_path.unlink(missing_ok=True)
                                    else:
                                        db.add(MediaItem(
                                            post_id=post_id,
                                            media_type=MediaType.VIDEO.value,
                                            file_path=v_path,
                                            file_size=v_size,
                                            file_sha256=file_sha256(video_path),
                                            remote_url=v_url,
                                        ))
                                        add_source_usage(db, sc_id, v_size)
                                else:
                                    Path(v_path).unlink(missing_ok=True)
                                    channel_failed = True
                                    errors.append({"source_id": sc_id, "username": username, "message": f"Telegram post {msg_id}: source storage quota blocks video attachment"})
                            for p_path, p_size in photos_to_attach:
                                if source_quota_allows(db, sc_id, p_size):
                                    photo_path = Path(p_path)
                                    if dedupe_media_item(db, post_id, photo_path):
                                        photo_path.unlink(missing_ok=True)
                                    else:
                                        m_item = MediaItem(
                                            post_id=post_id,
                                            media_type=MediaType.PHOTO.value,
                                            local_path=p_path,
                                            file_size=p_size,
                                            file_sha256=file_sha256(photo_path),
                                        )
                                        db.add(m_item)
                                        add_source_usage(db, sc_id, p_size)
                                else:
                                    Path(p_path).unlink(missing_ok=True)
                                    channel_failed = True
                                    errors.append({"source_id": sc_id, "username": username, "message": f"Telegram post {msg_id}: source storage quota blocks photo attachment"})
                            db.commit()
                        except Exception as e_photo:
                            db.rollback()
                            logger.error(f"Error attaching media to post #{post_id}: {e_photo}")
                            channel_failed = True
                            errors.append({"source_id": sc_id, "username": username, "message": f"Telegram post {msg_id}: media metadata could not be saved: {e_photo}"})
                        finally:
                            db.close()

                    total_new += 1
                    if not is_dup and saved_post:
                        queue_post_notifications(saved_post)

                _record_channel_scan(sc_id, not channel_failed)
                failed_channels += int(channel_failed)

            except Exception as e:
                logger.error(f"Error scraping @{username}: {e}")
                failed_channels += 1
                errors.append({"source_id": sc_id, "username": username, "message": str(e)})
                _record_channel_scan(sc_id, False)
            finally:
                scan_lock.release()

        summary = {
            "total_channels": total_channels,
            "new_posts": total_new,
            "duplicates": total_dups,
            "failed_channels": failed_channels,
            "errors": errors,
        }
        logger.info(f"Telegram public sync: {total_new} posts from {total_channels} channels ({failed_channels} failed)")
        return summary
    finally:
        if owns_client:
            await client.aclose()


async def telegram_web_worker_loop(interval_seconds: int = CHECK_INTERVAL):
    logger.info("Public-channel Telegram collector ready (used while the Telegram account is not logged in).")
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers={"User-Agent": UA}) as client:
        while True:
            try:
                await sync_public_channels(client=client, due_only=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Telegram public sync error: {e}")
            try:
                await asyncio.sleep(interval_seconds)
            except asyncio.CancelledError:
                break
