import asyncio
import logging
from datetime import datetime, timezone
from typing import List, Optional
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import OutboxNotification, RawPost, User
from app.services.telegram_bot import send_telegram_message

logger = logging.getLogger("ak_news.outbox_dispatcher")


def queue_post_notifications(
    post: RawPost,
    text: Optional[str] = None,
    target_chat_ids: Optional[List[int]] = None
) -> int:
    db: Session = SessionLocal()
    count = 0
    try:
        msg_text = text or f"🔔 [Tin Mới] {post.title or post.cleaned_text[:100]}"
        targets = target_chat_ids

        # If no explicit chat targets, notify all subscribed staff members
        if not targets:
            staff_users = db.query(User).filter(User.telegram_id.isnot(None), User.is_active == True).all()
            targets = [u.telegram_id for u in staff_users if u.telegram_id]

        for cid in targets:
            notif = OutboxNotification(
                target_chat_id=cid,
                raw_post_id=post.id,
                text=msg_text,
                status="pending",
                created_at=datetime.now(timezone.utc)
            )
            db.add(notif)
            count += 1
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to queue post notifications for post #{post.id}: {e}")
    finally:
        db.close()
    return count


MAX_RETRIES: int = 3
_RETRY_SCHEDULE: dict = {}  # notif_id -> float timestamp of next retry allowed


def get_retry_backoff(retry_count: int) -> float:
    return float(2.0 ** retry_count)


async def dispatch_pending_outbox(
    batch_size: int = 20,
    check_backoff: bool = False,
    max_retries: int = MAX_RETRIES
) -> int:
    import time
    now_ts = time.time()
    pending_items = []
    db: Session = SessionLocal()
    try:
        pending = (
            db.query(OutboxNotification)
            .filter(
                (OutboxNotification.status.in_(["pending", "retrying"])) |
                ((OutboxNotification.status == "failed") & (OutboxNotification.retry_count < max_retries))
            )
            .order_by(OutboxNotification.created_at.asc())
            .limit(batch_size * 2)
            .all()
        )
        for n in pending:
            if check_backoff:
                earliest = _RETRY_SCHEDULE.get(n.id, 0.0)
                if now_ts < earliest:
                    continue
            pending_items.append((n.id, n.target_chat_id, n.text, n.retry_count or 0))
            if len(pending_items) >= batch_size:
                break
    except Exception as e:
        db.rollback()
        logger.error(f"Error querying pending outbox: {e}")
        return 0
    finally:
        db.close()

    sent_count = 0
    for notif_id, chat_id, text, current_retries in pending_items:
        try:
            ok = await send_telegram_message(
                chat_id=chat_id,
                text=text
            )
        except Exception as e:
            ok = False
            logger.warning(f"Error sending outbox notification #{notif_id}: {e}")

        db = SessionLocal()
        try:
            notif = db.query(OutboxNotification).filter(OutboxNotification.id == notif_id).first()
            if notif:
                if ok:
                    notif.status = "sent"
                    _RETRY_SCHEDULE.pop(notif_id, None)
                    sent_count += 1
                else:
                    new_retries = (notif.retry_count or 0) + 1
                    notif.retry_count = new_retries
                    notif.status = "failed"
                    if new_retries < max_retries:
                        backoff = get_retry_backoff(new_retries)
                        _RETRY_SCHEDULE[notif_id] = time.time() + backoff
                        logger.warning(f"Outbox notification #{notif_id} delivery failed (retry #{new_retries}), scheduled backoff {backoff}s.")
                    else:
                        _RETRY_SCHEDULE.pop(notif_id, None)
                        logger.error(f"Outbox notification #{notif_id} exceeded max retries ({max_retries}), permanently marked failed.")
                db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Failed to update outbox notification #{notif_id}: {e}")
        finally:
            db.close()

    return sent_count


async def outbox_worker_loop(interval_seconds: int = 10):
    logger.info("Outbox notification worker loop started.")
    while True:
        try:
            await dispatch_pending_outbox(check_backoff=True)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Outbox worker error: {e}")
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            break
