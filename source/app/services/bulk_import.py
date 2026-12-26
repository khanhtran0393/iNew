import re
import csv
import io
import logging
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urlparse
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import SourceChannel, Topic, TopicSource
from app.services.licensing import channels_remaining
from app.services.source_admin import restore_if_deleted
from app.services.telegram_sources import parse_telegram_channel_identifier, telegram_source_identifier

logger = logging.getLogger("ak_news.bulk_import")

STATUS_ADDED = "ADDED"
STATUS_DUPLICATE = "DUPLICATE"
STATUS_INVALID = "INVALID"
STATUS_REJECTED = "REJECTED"


class BulkImportResult:
    def __init__(self):
        self.total = 0
        self.added = 0
        self.duplicates = 0
        self.invalid = 0
        self.rejected = 0
        self.details: List[Dict[str, Any]] = []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "added": self.added,
            "duplicates": self.duplicates,
            "invalid": self.invalid,
            "rejected": self.rejected,
            "details": self.details,
        }


def looks_like_feed_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.lower()
    if re.search(r"\.(rss|xml|atom)$", path):
        return True
    target = (path + " " + parsed.query).lower()
    return bool(re.search(r"/rss(/|$|\s)|/feed(/|$|\s)|/feeds?/|rss\.", target))


def _import_rss_line(
    db: Session,
    feed_url: str,
    topic_id: Optional[int],
    priority: str,
    result: BulkImportResult,
    title: Optional[str] = None,
) -> None:
    result.total += 1
    parsed = urlparse(feed_url)
    host = parsed.netloc or "RSS"

    existing = db.query(SourceChannel).filter(SourceChannel.rss_url == feed_url).first()
    if existing:
        if not existing.is_active:
            restore_if_deleted(db, existing.id)
            result.added += 1
            result.details.append({"input": feed_url, "status": STATUS_ADDED, "title": f"{existing.title} (khôi phục)"})
            db.commit()
            return
        result.duplicates += 1
        result.details.append({
            "input": feed_url,
            "status": STATUS_DUPLICATE,
            "reason": f"Đã tồn tại trong hệ thống (ID: {existing.id})",
            "title": existing.title
        })
        return

    rem = channels_remaining(db)
    if rem <= 0:
        result.rejected += 1
        result.details.append({"input": feed_url, "status": STATUS_REJECTED, "reason": "Đạt giới hạn số kênh của bản quyền"})
        return

    title = (title or "").strip() or f"RSS {host}"
    new_source = SourceChannel(
        title=title,
        url=feed_url,
        rss_url=feed_url,
        source_type="rss",
        is_active=True,
        priority=priority.upper() if priority else "NORMAL"
    )
    db.add(new_source)
    db.flush()

    if topic_id:
        db.add(TopicSource(topic_id=topic_id, source_channel_id=new_source.id))

    db.commit()
    result.added += 1
    result.details.append({"input": feed_url, "status": STATUS_ADDED, "title": title})


def _import_page_line(
    db: Session,
    page_url: str,
    topic_id: Optional[int],
    priority: str,
    result: BulkImportResult,
    title: Optional[str] = None,
) -> None:
    result.total += 1
    parsed = urlparse(page_url)
    host = (parsed.netloc or "").removeprefix("www.") or "Web"

    existing = db.query(SourceChannel).filter(SourceChannel.url == page_url).first()
    if existing:
        if not existing.is_active:
            restore_if_deleted(db, existing.id)
            result.added += 1
            result.details.append({"input": page_url, "status": STATUS_ADDED, "title": f"{existing.title} (khôi phục)"})
            db.commit()
            return
        result.duplicates += 1
        result.details.append({
            "input": page_url,
            "status": STATUS_DUPLICATE,
            "reason": f"Đã tồn tại trong hệ thống (ID: {existing.id})",
            "title": existing.title
        })
        return

    rem = channels_remaining(db)
    if rem <= 0:
        result.rejected += 1
        result.details.append({"input": page_url, "status": STATUS_REJECTED, "reason": "Đạt giới hạn số kênh của bản quyền"})
        return

    title = (title or "").strip() or f"Trang báo {host}"
    new_source = SourceChannel(
        title=title,
        url=page_url,
        source_type="web",
        is_active=True,
        priority=priority.upper() if priority else "NORMAL"
    )
    db.add(new_source)
    db.flush()

    if topic_id:
        db.add(TopicSource(topic_id=topic_id, source_channel_id=new_source.id))

    db.commit()
    result.added += 1
    result.details.append({"input": page_url, "status": STATUS_ADDED, "title": title})


def bulk_import_channels(
    db: Session,
    raw_lines: List[str],
    topic_id: Optional[int] = None,
    default_priority: str = "NORMAL",
    default_title: Optional[str] = None,
) -> BulkImportResult:
    result = BulkImportResult()
    seen_in_batch = set()

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue

        if line in seen_in_batch:
            result.total += 1
            result.duplicates += 1
            result.details.append({"input": line, "status": STATUS_DUPLICATE, "reason": "Trùng lặp trong danh sách tải lên"})
            continue
        seen_in_batch.add(line)

        # Check if HTTP/HTTPS URL
        if re.match(r"^https?://", line, re.IGNORECASE):
            if re.search(r"(^|//)(www\.)?t\.me/", line, re.IGNORECASE):
                # Telegram link
                url, username, cid = parse_telegram_channel_identifier(line)
                if not url:
                    result.total += 1
                    result.invalid += 1
                    result.details.append({"input": line, "status": STATUS_INVALID, "reason": "Định dạng link Telegram không hợp lệ"})
                    continue
                _import_telegram_source(db, url, username, cid, topic_id, default_priority, result, default_title)
            elif looks_like_feed_url(line):
                _import_rss_line(db, line, topic_id, default_priority, result, default_title)
            else:
                _import_page_line(db, line, topic_id, default_priority, result, default_title)
        else:
            # Telegram handle or username
            url, username, cid = parse_telegram_channel_identifier(line)
            if url:
                _import_telegram_source(db, url, username, cid, topic_id, default_priority, result, default_title)
            else:
                result.total += 1
                result.invalid += 1
                result.details.append({"input": line, "status": STATUS_INVALID, "reason": "Định dạng link hoặc username không hợp lệ"})

    return result


def _import_telegram_source(
    db: Session,
    url: str,
    username: Optional[str],
    cid: Optional[str],
    topic_id: Optional[int],
    priority: str,
    result: BulkImportResult,
    title: Optional[str] = None,
) -> None:
    result.total += 1
    existing = None
    if username:
        existing = db.query(SourceChannel).filter(SourceChannel.username == username).first()
    if not existing and cid:
        existing = db.query(SourceChannel).filter(SourceChannel.telegram_channel_id == int(cid)).first()
    if not existing:
        existing = db.query(SourceChannel).filter(SourceChannel.url == url).first()
    if not existing:
        wanted = username.casefold() if username else int(cid) if cid else None
        if wanted is not None:
            for candidate in db.query(SourceChannel).filter(SourceChannel.source_type == "telegram").all():
                identifier = telegram_source_identifier(candidate)
                normalized = identifier.casefold() if isinstance(identifier, str) else identifier
                if normalized == wanted:
                    existing = candidate
                    break

    if existing:
        changed = False
        if username and not existing.username:
            existing.username = username
            changed = True
        if cid and not existing.telegram_channel_id:
            existing.telegram_channel_id = int(cid)
            changed = True
        if changed:
            db.commit()
        if not existing.is_active:
            restore_if_deleted(db, existing.id)
            result.added += 1
            result.details.append({"input": url, "status": STATUS_ADDED, "title": f"{existing.title} (khôi phục)"})
            db.commit()
            return
        result.duplicates += 1
        result.details.append({
            "input": url,
            "status": STATUS_DUPLICATE,
            "reason": f"Đã tồn tại trong hệ thống (ID: {existing.id})",
            "title": existing.title
        })
        return

    rem = channels_remaining(db)
    if rem <= 0:
        result.rejected += 1
        result.details.append({"input": url, "status": STATUS_REJECTED, "reason": "Đạt giới hạn số kênh của bản quyền"})
        return

    title = (title or "").strip() or (f"Kênh @{username}" if username else f"Kênh Telegram {url}")
    new_source = SourceChannel(
        title=title,
        url=url,
        username=username,
        telegram_channel_id=int(cid) if cid else None,
        source_type="telegram",
        is_active=True,
        priority=priority.upper() if priority else "NORMAL"
    )
    # SourceChannel's legacy constructor guesses a username from the URL tail;
    # private /c/<id> links must retain only their full numeric channel ID.
    new_source.username = username
    db.add(new_source)
    db.flush()

    if topic_id:
        db.add(TopicSource(topic_id=topic_id, source_channel_id=new_source.id))

    db.commit()
    result.added += 1
    result.details.append({"input": url, "status": STATUS_ADDED, "title": title})


def parse_import_file(filename: str, content: bytes) -> List[Dict[str, str]]:
    text = content.decode("utf-8-sig", errors="replace")
    rows: List[Dict[str, str]] = []

    if filename.lower().endswith(".csv"):
        reader = csv.DictReader(io.StringIO(text))
        for r in reader:
            norm = {}
            for k, v in (r or {}).items():
                if not k or not v:
                    continue
                k_clean = k.strip().lower()
                v_clean = v.strip()
                if k_clean in ("url", "link", "username", "kenh", "kênh"):
                    norm["url"] = v_clean
                elif k_clean in ("title", "ten", "tên"):
                    norm["title"] = v_clean
                elif k_clean in ("priority", "uu_tien", "ưu_tiên"):
                    norm["priority"] = v_clean.upper()
                elif k_clean in ("topic", "chu_de", "chủ_đề"):
                    norm["topic"] = v_clean
            if norm.get("url"):
                rows.append(norm)
    else:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                rows.append({"url": line})

    return rows


def import_rows(
    db: Session,
    rows: List[Dict[str, str]],
    default_topic_id: Optional[int] = None,
    default_priority: str = "NORMAL"
) -> BulkImportResult:
    result = BulkImportResult()
    topics = db.query(Topic).all()
    exact_slugs = {t.slug: t.id for t in topics}

    def normalized(value: str) -> str:
        return " ".join(value.split()).casefold()

    def unique_ids(attribute: str) -> Dict[str, Optional[int]]:
        lookup: Dict[str, Optional[int]] = {}
        for topic in topics:
            key = normalized(getattr(topic, attribute) or "")
            if key:
                lookup[key] = topic.id if key not in lookup else None
        return lookup

    slugs = unique_ids("slug")
    names = unique_ids("name")

    for row in rows:
        url = row.get("url")
        if not url:
            continue
        p = row.get("priority", default_priority)
        t_id = default_topic_id
        topic_value = (row.get("topic") or "").strip()
        topic_key = normalized(topic_value)
        # A slug is authoritative; ambiguous normalized names keep the default.
        matched_topic = exact_slugs.get(topic_value)
        if matched_topic is None:
            matched_topic = slugs.get(topic_key) if topic_key in slugs else names.get(topic_key)
        if matched_topic is not None:
            t_id = matched_topic

        batch_res = bulk_import_channels(db, [url], topic_id=t_id, default_priority=p,
                                         default_title=row.get("title"))
        result.total += batch_res.total
        result.added += batch_res.added
        result.duplicates += batch_res.duplicates
        result.invalid += batch_res.invalid
        result.rejected += batch_res.rejected
        result.details.extend(batch_res.details)

    return result
