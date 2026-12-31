"""Daily internal reservations for remote generation attempts, in VND (UTC+7)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy.exc import IntegrityError
from app.models import AppSetting

LABELS = {"text": "văn bản", "image": "ảnh", "voice": "giọng đọc", "video": "video"}


class BudgetExceeded(RuntimeError):
    """A shared limit refusal must not trigger additional provider attempts."""


def usage_key():
    return "newsroom.spent." + datetime.now(timezone(timedelta(hours=7))).strftime("%Y%m%d")


def limits(db, key=None):
    key = key or usage_key()
    row = db.get(AppSetting, "newsroom.budget")
    spent = db.get(AppSetting, key)
    cfg = json.loads(row.value) if row else {"maximum": 0, "unit": 0}
    # Configurations saved before the shared limit used a single per-call amount.
    for category in ("image", "voice", "video"):
        cfg.setdefault(category, cfg["unit"])
    return dict(**cfg, spent=int(spent.value) if spent else 0)


def breakdown(db):
    key = usage_key()
    return [
        (LABELS[name], json.loads(row.value))
        for name in LABELS
        if (row := db.get(AppSetting, f"{key}.{name}"))
    ]


def reserve(category="text"):
    from app.database import SessionLocal

    if category not in LABELS:
        raise ValueError("Loại tác vụ không hợp lệ")
    for _ in range(16):
        key = usage_key()
        with SessionLocal() as db:
            cfg = limits(db, key)
            if not cfg["maximum"]:
                return True
            old = cfg["spent"]
            amount = cfg["unit" if category == "text" else category]
            new = old + amount
            if amount <= 0 or new > cfg["maximum"]:
                return False
            # The total's conditional update serializes category counters in the
            # same transaction, including concurrent calls from other workers.
            try:
                if old or db.get(AppSetting, key):
                    updated = (
                        db.query(AppSetting)
                        .filter_by(key=key, value=str(old))
                        .update({"value": str(new)}, synchronize_session=False)
                    )
                    if not updated:
                        continue
                else:
                    db.add(AppSetting(key=key, value=str(new)))
                    db.flush()
                subkey = f"{key}.{category}"
                counter = db.get(AppSetting, subkey)
                if not counter:
                    counter = AppSetting(key=subkey, value='{"calls":0,"amount":0}')
                    db.add(counter)
                counts = json.loads(counter.value)
                counts["calls"] += 1
                counts["amount"] += amount
                counter.value = json.dumps(counts)
                db.commit()
                return True
            except IntegrityError:
                db.rollback()
    return False


def require_media(category):
    if not reserve(category):
        raise BudgetExceeded(
            f"Không đủ ngân sách quy ước cho yêu cầu {LABELS[category]} hôm nay. "
            "Kiểm tra Tòa soạn → Lịch và chi phí."
        )


async def charge_media(category, endpoint=None):
    # Only direct local generation is excluded. A local Flow bridge invokes a
    # remote provider and therefore must not pass its loopback endpoint here.
    if endpoint and urlsplit(endpoint).hostname in ("localhost", "127.0.0.1", "::1"):
        return
    await asyncio.to_thread(require_media, category)
