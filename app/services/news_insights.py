"""Compare existing feed coverage and optionally refresh confirmed video statistics."""
import asyncio
import hashlib
import logging
import re
from datetime import timedelta

import httpx

from app.database import SessionLocal
from app.models import PublishLog, PublishTarget
from app.services import newsroom as news
from app.services.platform_uploads import parse_access_token
from app.services.security_crypto import decrypt_secret

PLATFORMS = {"youtube", "facebook", "tiktok"}
INTERVAL = timedelta(hours=6)


def coverage(db, hours, target, source, minimum):
    result = news.radar(db, hours, target, minimum=minimum, all_events=True)
    counts = {}
    gaps = []
    for event in result["events"]:
        distinct = {row.source_id: row.channel for row in event["rows"] if row.source_id}
        for sid, title in distinct.items():
            row = counts.setdefault(sid, dict(id=sid, title=title or f"Nguồn #{sid}",
                                              total=0, covered=0, gap=0, unique=0))
            row["total"] += 1
            row["covered" if event["posted"] else "gap"] += 1
            row["unique"] += int(len(distinct) == 1)
        if not event["posted"] and distinct and (not source or source in distinct):
            gaps.append(event)
    return dict(sources=sorted(counts.values(), key=lambda s: -s["gap"]),
                gap_count=len(gaps), gaps=gaps[:40], scanned=result["scanned"],
                total=result["total"])


def identity(target):
    # Consent cannot migrate to a different account, platform or credential.
    raw = (target.platform, target.target_id, target.access_token_encrypted)
    return hashlib.sha256(repr(raw).encode("utf-8")).hexdigest()


def eligible(target):
    return bool(target and target.is_active and target.platform in PLATFORMS
                and target.access_token_encrypted)


def consent(db, target):
    if not eligible(target):
        return {}
    cfg = news.read(db, f"sync.{target.id}")
    return cfg if cfg.get("identity") == identity(target) else {}


def fetch(client, platform, video_id, token):
    """Only fixed provider endpoints. Never infer missing counts as zero."""
    headers = {"Authorization": f"Bearer {token}"}
    if platform == "youtube" and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        response = client.get("https://www.googleapis.com/youtube/v3/videos",
                              params={"part":"statistics","id":video_id}, headers=headers)
        response.raise_for_status()
        data = response.json()["items"][0]
        stats = data["statistics"]
        fields = stats["viewCount"], stats["likeCount"], stats["commentCount"]
    elif platform == "tiktok" and re.fullmatch(r"[0-9]{1,24}", video_id):
        # TikTok uses a read-only query with a JSON filter and requires video.list.
        response = client.post("https://open.tiktokapis.com/v2/video/query/",
                               params={"fields":"id,view_count,like_count,comment_count"},
                               headers=headers, json={"filters":{"video_ids":[video_id]}})
        response.raise_for_status()
        data = response.json()["data"]["videos"][0]
        fields = data["view_count"], data["like_count"], data["comment_count"]
    elif platform == "facebook" and re.fullmatch(r"[0-9]{1,24}", video_id):
        response = client.get(f"https://graph.facebook.com/v25.0/{video_id}",
                              params={"fields":"id,views,likes.limit(0).summary(true),comments.limit(0).summary(true)"},
                              headers=headers)
        response.raise_for_status()
        data = response.json()
        fields = (data["views"], data["likes"]["summary"]["total_count"],
                  data["comments"]["summary"]["total_count"])
    else:
        raise ValueError("Invalid video ID")
    if str(data["id"]) != video_id or any(not re.fullmatch(r"[0-9]{1,13}",str(x)) for x in fields):
        raise ValueError("Unexpected provider response")
    views, likes, comments = map(int,fields)
    return dict(views=views, interactions=likes+comments, source=platform,
                updated=news.utc().isoformat())


def refresh(db, tid):
    target = db.get(PublishTarget, tid)
    cfg = consent(db, target)
    if not cfg or cfg.get("next","") > news.utc().isoformat():
        return
    records = db.query(PublishLog.raw_post_id, PublishLog.external_post_id).filter(
        PublishLog.publish_target_id == tid, PublishLog.status == "success",
        PublishLog.external_post_id.is_not(None), PublishLog.external_post_id != "",
    ).order_by(PublishLog.created_at.desc(), PublishLog.id.desc()).limit(20).all()
    platform, encrypted = target.platform, target.access_token_encrypted
    key = f"sync.{tid}"
    # Release the DB transaction between requests and re-check opt-in each time.
    db.rollback()
    results, seen = {}, set()
    skipped = errors = 0
    if records:
        try:
            token, _ = parse_access_token(decrypt_secret(encrypted))
            if not token or (platform == "youtube" and token.startswith("AIza")):
                raise ValueError
        except Exception:
            token = ""
            errors = 1
        if token:
            with httpx.Client(timeout=12, follow_redirects=False) as client:
                for pid, video in records:
                    if pid in seen:
                        continue
                    seen.add(pid)
                    if consent(db, db.get(PublishTarget, tid)) != cfg:
                        return
                    pkey = f"{tid}.{pid}"
                    old = news.read(db, "performance").get(pkey)
                    db.rollback()
                    if old is not None and old.get("source") != platform:
                        skipped += 1
                        continue
                    try:
                        results[pkey] = fetch(client,platform,video,token)
                    except httpx.HTTPStatusError as exc:
                        errors += 1
                        if exc.response.status_code in (401,403,429) or exc.response.status_code>=500:
                            break
                    except httpx.HTTPError:
                        errors += 1
                        break
                    except (ValueError, KeyError, IndexError, TypeError):
                        errors += 1
    if consent(db, db.get(PublishTarget, tid)) != cfg:
        return
    entries = news.read(db,"performance")
    written = 0
    for k, data in results.items():
        if k not in entries or entries[k].get("source") == platform:
            entries[k] = data
            written += 1
    if written:
        news.save(db,"performance",entries)
    if consent(db, db.get(PublishTarget,tid)) == cfg:
        now = news.utc()
        cfg.update(last=now.isoformat(), next=(now+INTERVAL).isoformat(),
                   updated=written, errors=errors, skipped=skipped, logs=len(records))
        news.save(db,key,cfg)


def cycle():
    with SessionLocal() as db:
        ids = [i for (i,) in db.query(PublishTarget.id).filter(
            PublishTarget.is_active.is_(True), PublishTarget.platform.in_(PLATFORMS))]
        for tid in ids:
            try:
                refresh(db,tid)
            except Exception:
                db.rollback()
                logging.getLogger(__name__).warning("Không đọc được thống kê kênh #%d",tid)


async def worker():
    while True:
        try:
            await asyncio.to_thread(cycle)
        except Exception:
            logging.getLogger(__name__).warning("Không tải được cấu hình thống kê")
        await asyncio.sleep(300)
