import asyncio
import logging
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import OutboxNotification, RawPost, User, EditorialGroup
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
_RETRY_SCHEDULE: dict = {}  # Process-local cache; next_attempt_at is the durable schedule.
CLAIM_TIMEOUT_SECONDS = 300


def get_retry_backoff(retry_count: int) -> float:
    return float(2.0 ** retry_count)


async def dispatch_pending_outbox(
    batch_size: int = 20,
    check_backoff: bool = False,
    max_retries: int = MAX_RETRIES
) -> int:
    import time
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    now_ts = time.time()
    stale_before = now - timedelta(seconds=CLAIM_TIMEOUT_SECONDS)
    pending_items = []
    db: Session = SessionLocal()
    try:
        stale_lease = or_(OutboxNotification.claimed_at.is_(None),
                          OutboxNotification.claimed_at <= stale_before)
        exhausted_stale_ids = [row[0] for row in db.query(OutboxNotification.id).filter(
            OutboxNotification.status == "sending",
            OutboxNotification.retry_count >= max_retries,
            stale_lease,
        ).all()]
        if exhausted_stale_ids:
            db.query(OutboxNotification).filter(
                OutboxNotification.id.in_(exhausted_stale_ids),
                OutboxNotification.status == "sending",
                OutboxNotification.retry_count >= max_retries,
                stale_lease,
            ).update({
                OutboxNotification.status: "failed",
                OutboxNotification.claimed_at: None,
                OutboxNotification.next_attempt_at: None,
                OutboxNotification.last_error: "Notification lease expired after maximum attempts; dispatch stopped.",
            }, synchronize_session=False)
            for notif_id in exhausted_stale_ids:
                _RETRY_SCHEDULE.pop(notif_id, None)

        retryable = or_(
            OutboxNotification.status.in_(["pending", "retrying"]),
            and_(OutboxNotification.status == "failed", OutboxNotification.retry_count < max_retries),
            and_(
                OutboxNotification.status == "sending",
                OutboxNotification.retry_count < max_retries,
                or_(OutboxNotification.claimed_at.is_(None), OutboxNotification.claimed_at <= stale_before),
            ),
        )
        filters = [retryable]
        if check_backoff:
            filters.append(or_(OutboxNotification.next_attempt_at.is_(None),
                               OutboxNotification.next_attempt_at <= now))
        pending = (
            db.query(OutboxNotification)
            .filter(*filters)
            .order_by(OutboxNotification.created_at.asc())
            .limit(batch_size * 2)
            .all()
        )
        candidates = []
        for n in pending:
            if check_backoff:
                earliest = _RETRY_SCHEDULE.get(n.id, 0.0)
                if now_ts < earliest:
                    continue
            message = n.text
            if n.message_payload_json is not None:
                try:
                    payload = json.loads(n.message_payload_json)
                except (TypeError, ValueError):
                    payload = None
                if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
                    n.status = "failed"
                    n.retry_count = max_retries
                    n.claimed_at = None
                    n.next_attempt_at = None
                    _RETRY_SCHEDULE.pop(n.id, None)
                    n.last_error = "Legacy notification payload has no supported text field; dispatch blocked."
                    logger.error("Notification #%s has an unsupported retained payload; dispatch blocked.", n.id)
                    continue
                message = payload["text"]
            chat_id = n.target_chat_id
            if chat_id is None and n.editorial_group_id is not None:
                group = db.get(EditorialGroup, n.editorial_group_id)
                chat_id = group.telegram_chat_id if group is not None else None
            if chat_id is None or not isinstance(message, str) or not message.strip():
                n.status = "failed"
                n.retry_count = max_retries
                n.claimed_at = None
                n.next_attempt_at = None
                _RETRY_SCHEDULE.pop(n.id, None)
                n.last_error = "Notification target or text is unavailable; dispatch blocked."
                continue
            candidates.append((n.id, n.status, n.claimed_at, chat_id, message, n.retry_count or 0))
            if len(candidates) >= batch_size:
                break

        # Claim each row with a conditional update before releasing the DB
        # transaction. This prevents concurrent workers from sending the same
        # notification. A timed-out lease can be retried after a process crash.
        for notif_id, old_status, old_claimed_at, chat_id, message, retries in candidates:
            claim_filter = [OutboxNotification.id == notif_id,
                            OutboxNotification.status == old_status]
            if old_status == "failed":
                claim_filter.append(OutboxNotification.retry_count < max_retries)
            if old_status == "sending":
                claim_filter.append(OutboxNotification.claimed_at == old_claimed_at)
                claim_filter.append(stale_lease)
                claim_filter.append(OutboxNotification.retry_count == retries)
            if check_backoff:
                claim_filter.append(or_(OutboxNotification.next_attempt_at.is_(None),
                                        OutboxNotification.next_attempt_at <= now))
            claimed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            claim_values = {
                OutboxNotification.status: "sending",
                OutboxNotification.claimed_at: claimed_at,
                OutboxNotification.next_attempt_at: None,
                OutboxNotification.last_error: None,
            }
            if old_status == "sending":
                # A stale lease represents a send attempt that may have reached
                # Telegram before the worker exited; count it before retrying.
                claim_values[OutboxNotification.retry_count] = retries + 1
            claimed = (db.query(OutboxNotification).filter(*claim_filter).update(
                claim_values, synchronize_session=False))
            if claimed == 1:
                pending_items.append((notif_id, chat_id, message, retries, claimed_at,
                                      old_status == "sending"))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Error querying pending outbox: {e}")
        return 0
    finally:
        db.close()

    sent_count = 0
    for notif_id, chat_id, text, current_retries, claimed_at, retry_counted_on_claim in pending_items:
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
            notif = db.query(OutboxNotification).filter(
                OutboxNotification.id == notif_id,
                OutboxNotification.status == "sending",
                OutboxNotification.claimed_at == claimed_at,
            ).first()
            if notif:
                if ok:
                    notif.status = "sent"
                    notif.claimed_at = None
                    notif.next_attempt_at = None
                    notif.sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    _RETRY_SCHEDULE.pop(notif_id, None)
                    sent_count += 1
                else:
                    increment = 0 if retry_counted_on_claim else 1
                    new_retries = min((notif.retry_count or 0) + increment, max_retries)
                    notif.retry_count = new_retries
                    notif.status = "failed"
                    notif.claimed_at = None
                    if new_retries < max_retries:
                        backoff = get_retry_backoff(new_retries)
                        _RETRY_SCHEDULE[notif_id] = time.time() + backoff
                        notif.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                            seconds=backoff)
                        logger.warning(f"Outbox notification #{notif_id} delivery failed (retry #{new_retries}), scheduled backoff {backoff}s.")
                    else:
                        notif.next_attempt_at = None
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
