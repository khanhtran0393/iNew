import os
import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any

from telethon import TelegramClient, events
from telethon.tl.types import MessageMediaPhoto, MessageMediaDocument
from sqlalchemy.orm import Session

from app.config import settings
from app.telegram_login import resolve_telegram_session_path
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
from app.services.telegram_sources import telegram_source_identifier, telegram_source_parts

logger = logging.getLogger("ak_news.telegram_ingestion")


class TelegramIngestionService:
    def __init__(self):
        self.client: Optional[TelegramClient] = None
        self._running: bool = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lifecycle_lock = asyncio.Lock()
        self._catch_up_task: Optional[asyncio.Task] = None
        self._catch_up_lock = asyncio.Lock()
        self.last_error: Optional[str] = None
        self.last_event_at: Optional[str] = None
        self.last_catchup_at: Optional[str] = None
        self.last_sync_summary: Optional[Dict[str, Any]] = None

    def is_connected(self) -> bool:
        return bool(self._running and self.client and self.client.is_connected())

    async def start(self, *, catch_up: bool = True) -> bool:
        async with self._lifecycle_lock:
            return await self._start(catch_up=catch_up)

    async def _start(self, *, catch_up: bool = True) -> bool:
        if self._running and self.is_connected():
            return True

        await self._stop()
        self.last_error = None
        from app.telegram_login import get_login_status
        if get_login_status()["active"]:
            logger.info("Telegram authorization is pending; not opening its session twice.")
            return False
        api_id = settings.TELEGRAM_API_ID
        api_hash = settings.TELEGRAM_API_HASH
        if not api_id or not api_hash:
            logger.info("Telegram API ID or Hash not configured; skipping MTProto ingestion service.")
            return False
        try:
            api_id = int(api_id)
            if api_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            self.last_error = "API ID Telegram phải là số nguyên dương"
            logger.warning(self.last_error)
            return False

        session_path = resolve_telegram_session_path()
        try:
            session_path.parent.mkdir(parents=True, exist_ok=True)
            self.client = TelegramClient(str(session_path), api_id, api_hash)
            await asyncio.wait_for(self.client.connect(), timeout=30)

            if not await asyncio.wait_for(self.client.is_user_authorized(), timeout=30):
                logger.info("Telegram client is not logged in; use /settings/telegram to authorize.")
                await self._stop()
                return False

            self._running = True
            logger.info("Telegram MTProto live ingestion service connected successfully!")

            # Register message handler
            @self.client.on(events.NewMessage())
            async def _message_handler(event):
                await self._process_incoming_event(event)

            # Run catch-up in background
            if catch_up:
                self._catch_up_task = asyncio.create_task(self.catch_up_missed_messages(
                    limit_per_channel=settings.TELEGRAM_CATCHUP_MAX_PER_CHANNEL,
                ))
                self._catch_up_task.add_done_callback(self._catch_up_done)
            return True
        except asyncio.CancelledError:
            await self._stop()
            raise
        except Exception as e:
            logger.error(f"Failed to start Telegram ingestion service: {e}")
            self.last_error = str(e) or "Hết thời gian kết nối Telegram"
            await self._stop()
            return False

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop()

    async def restart(self) -> bool:
        async with self._lifecycle_lock:
            await self._stop()
            return await self._start()

    def _catch_up_done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("Telegram catch-up failed: %s", task.exception())

    async def _persist_message_media(self, db: Session, source: SourceChannel, post: RawPost, message) -> int:
        """Download one Telegram message's media through the guarded storage path.

        Both live events and catch-up messages use this helper so reconnects do not
        silently drop attachments or bypass the source quota/deduplication checks.
        """
        media = getattr(message, "media", None)
        if not media or not source_quota_allows(db, source.id):
            return 0

        media_type = MediaType.PHOTO.value
        mime_type = None
        extension = ".jpg"
        if isinstance(media, MessageMediaDocument):
            document = getattr(media, "document", None)
            mime_type = getattr(document, "mime_type", None)
            mime = str(mime_type or "").lower()
            if mime.startswith("video/"):
                media_type = MediaType.VIDEO.value
                extension = "." + mime.split("/", 1)[1].split(";", 1)[0]
                if extension not in {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".ts", ".flv"}:
                    extension = ".mp4"
            elif mime.startswith("image/"):
                media_type = MediaType.PHOTO.value
                extension = "." + mime.split("/", 1)[1].split(";", 1)[0]
                if extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
                    extension = ".jpg"
            else:
                media_type = MediaType.DOCUMENT.value
                extension = ".bin"

        target_path = prepare_media_target_path(post.id, f"media_{getattr(message, 'id', 1)}{extension}")
        downloaded = await message.download_media(file=str(target_path))
        if not downloaded or not target_path.is_file() or target_path.stat().st_size <= 0:
            target_path.unlink(missing_ok=True)
            return 0

        if media_type == MediaType.PHOTO.value and not verify_image_integrity(target_path):
            target_path.unlink(missing_ok=True)
            return 0
        if dedupe_media_item(db, post.id, target_path):
            target_path.unlink(missing_ok=True)
            return 0

        item = MediaItem(
            post_id=post.id,
            telegram_message_id=getattr(message, "id", None),
            media_type=media_type,
            mime_type=mime_type,
            local_path=str(target_path),
            file_size=target_path.stat().st_size,
            file_sha256=file_sha256(target_path),
        )
        db.add(item)
        add_source_usage(db, source.id, target_path.stat().st_size)
        return 1

    async def _stop(self) -> None:
        self._running = False
        if self._catch_up_task and self._catch_up_task is not asyncio.current_task():
            if not self._catch_up_task.done():
                self._catch_up_task.cancel()
            await asyncio.gather(self._catch_up_task, return_exceptions=True)
        self._catch_up_task = None
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
        logger.info("Telegram MTProto ingestion service stopped.")

    async def _process_incoming_event(self, event) -> None:
        try:
            chat = await event.get_chat()
            chat_id = getattr(chat, "id", None)
            chat_username = getattr(chat, "username", None)
            if not chat_id:
                return

            db: Session = SessionLocal()
            try:
                # Find matching active source channel
                sources = db.query(SourceChannel).filter(
                    SourceChannel.source_type == "telegram", SourceChannel.is_active.is_(True),
                    SourceChannel.is_deleted.is_(False),
                ).all()
                matched_source = None
                uname = str(chat_username or "").lstrip("@").casefold()
                cid = int(chat_id)
                channel_ids = {cid}
                if cid > 0:
                    channel_ids.add(int(f"-100{cid}"))
                for source in sources:
                    source_username, source_id = telegram_source_parts(source)
                    if ((uname and source_username and source_username.casefold() == uname)
                            or (not source_username and source_id in channel_ids)):
                        matched_source = source
                        break

                if not matched_source:
                    return

                msg_id = event.message.id
                # Check duplicate message ID
                existing = (
                    db.query(RawPost)
                    .filter(RawPost.source_id == matched_source.id, RawPost.telegram_message_id == msg_id)
                    .first()
                )
                if existing:
                    return

                text = event.message.message or ""
                text_hash = compute_text_hash(text) if text else None
                received_at = datetime.now(timezone.utc)

                is_dup = False
                if text:
                    norm = normalize_post_text(text)
                    is_dup, _ = check_deduplication(db, norm)

                post = RawPost(
                    source_id=matched_source.id,
                    telegram_message_id=msg_id,
                    cleaned_text=text,
                    text_hash=text_hash,
                    source_url=f"https://t.me/{chat_username}/{msg_id}" if chat_username else "",
                    status=RawPostStatus.DUPLICATE.value if is_dup else RawPostStatus.NEW.value,
                    created_at=received_at,
                    received_at=received_at,
                    published_at_source=event.message.date,
                    ingest_method="live",
                )
                db.add(post)
                db.flush()

                # Live events and catch-up share the same guarded media path.
                if event.message.media:
                    try:
                        await self._persist_message_media(db, matched_source, post, event.message)
                    except Exception as me:
                        logger.warning(f"Failed to download media for post #{post.id}: {me}")

                db.commit()
                self.last_event_at = received_at.isoformat()

                if not is_dup:
                    queue_post_notifications(post)

            finally:
                db.close()
        except Exception as e:
            logger.error(f"Error handling Telegram event: {e}")

    async def catch_up_missed_messages(self, limit_per_channel: int = 20) -> Dict[str, Any]:
        async with self._catch_up_lock:
            return await self._catch_up_missed_messages(limit_per_channel)

    async def _catch_up_missed_messages(self, limit_per_channel: int = 20) -> Dict[str, Any]:
        if not self.is_connected():
            return {"ok": False, "channels": 0, "new_posts": 0, "failed": 0,
                    "errors": ["Chưa kết nối tài khoản Telegram"]}
        logger.info("Running catch-up for Telegram channels...")
        summary = {"ok": True, "channels": 0, "new_posts": 0, "failed": 0, "errors": []}
        db: Session = SessionLocal()
        try:
            channels = (
                db.query(SourceChannel)
                .filter(SourceChannel.source_type == "telegram", SourceChannel.is_active.is_(True),
                        SourceChannel.is_deleted.is_(False))
                .all()
            )
            for sc in channels:
                summary["channels"] += 1
                ident = telegram_source_identifier(sc)
                if not ident:
                    summary["failed"] += 1
                    summary["errors"].append(f"Nguồn #{sc.id} chưa có tên hoặc ID kênh")
                    continue
                try:
                    entity = await self.client.get_entity(ident)
                    messages = await self.client.get_messages(entity, limit=limit_per_channel)
                    for msg in messages:
                        # Process message silently if not stored
                        existing = (
                            db.query(RawPost.id)
                            .filter(RawPost.source_id == sc.id, RawPost.telegram_message_id == msg.id)
                            .first()
                        )
                        if not existing and (msg.message or msg.media):
                            text = msg.message or ""
                            received_at = datetime.now(timezone.utc)
                            post = RawPost(
                                source_id=sc.id,
                                telegram_message_id=msg.id,
                                cleaned_text=text,
                                text_hash=compute_text_hash(text) if text else None,
                                status=RawPostStatus.NEW.value,
                                created_at=received_at,
                                received_at=received_at,
                                published_at_source=msg.date,
                                ingest_method="catchup",
                                source_url=(f"https://t.me/{ident}/{msg.id}" if isinstance(ident, str) else
                                            f"https://t.me/c/{str(ident)[4:]}/{msg.id}" if str(ident).startswith("-100") else ""),
                            )
                            db.add(post)
                            db.flush()
                            if msg.media:
                                await self._persist_message_media(db, sc, post, msg)
                            db.commit()
                            summary["new_posts"] += 1
                except Exception as ce:
                    db.rollback()
                    summary["failed"] += 1
                    summary["errors"].append(f"{ident}: {ce}")
                    logger.warning(f"Catch-up failed for source {ident}: {ce}")
        finally:
            db.close()
        self.last_catchup_at = datetime.now(timezone.utc).isoformat()
        summary["ok"] = summary["failed"] == 0
        self.last_sync_summary = summary
        logger.info("Catch-up scan completed.")
        return summary


# Singleton service
ingestion_service = TelegramIngestionService()


def get_client() -> Optional[TelegramClient]:
    return ingestion_service.client
