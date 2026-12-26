import re
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import httpx
from sqlalchemy import func, update
from app.database import SessionLocal
from app.models import SourceChannel, RawPost, RawPostStatus, WorkflowStatus
from app.services.deduplication import check_deduplication, compute_text_hash
from app.services.source_retry import source_scan_due
from app.services.source_scan_lock import try_acquire_source_scan

logger = logging.getLogger("inew.rss")
_RSS_HOST_WORKERS = 4
_ingest_lock = threading.Lock()


def clean_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    clean = re.sub(r"<[^>]+>", " ", raw_html)
    clean = re.sub(r"\s+", " ", clean)
    return clean.strip()


def _parse_feed_items(xml_content: str, *, strict: bool = False):
    items = []
    try:
        root = ET.fromstring(xml_content)
        if strict:
            kind = root.tag.rsplit("}", 1)[-1].lower()
            if kind not in ("rss", "feed", "rdf"):
                raise ValueError("Response is not an RSS or Atom feed")
            if kind == "rss" and root.find("channel") is None:
                raise ValueError("RSS response has no channel")
        # 1. Handle RSS 2.0 (<item>)
        for item in root.findall(".//item"):
            title = item.findtext("title") or ""
            link = item.findtext("link") or ""
            description = item.findtext("description") or item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            pub_date = item.findtext("pubDate") or ""
            items.append({
                "title": clean_html(title),
                "link": link.strip(),
                "description": clean_html(description),
                "pub_date": pub_date
            })

        # 2. Handle Atom feeds (<entry>)
        if not items:
            for entry in (root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall(".//entry")):
                title = entry.findtext("{http://www.w3.org/2005/Atom}title") or entry.findtext("title") or ""
                link = ""
                for l_el in (entry.findall("{http://www.w3.org/2005/Atom}link") or entry.findall("link")):
                    if l_el.get("rel", "alternate") == "alternate" and l_el.get("href"):
                        link = l_el.get("href", "")
                        break
                    elif l_el.get("href") and not link:
                        link = l_el.get("href", "")
                summary = (
                    entry.findtext("{http://www.w3.org/2005/Atom}summary")
                    or entry.findtext("{http://www.w3.org/2005/Atom}content")
                    or entry.findtext("summary")
                    or entry.findtext("content")
                    or ""
                )
                pub_date = (
                    entry.findtext("{http://www.w3.org/2005/Atom}published")
                    or entry.findtext("{http://www.w3.org/2005/Atom}updated")
                    or entry.findtext("published")
                    or entry.findtext("updated")
                    or ""
                )
                if title or link:
                    items.append({
                        "title": clean_html(title),
                        "link": link.strip(),
                        "description": clean_html(summary),
                        "pub_date": pub_date
                    })
    except Exception as e:
        if strict:
            raise
        logger.error(f"Error parsing RSS XML: {e}")
    return items


def parse_feed_items(xml_content: str):
    """Keep the public parser's empty-list failure contract for existing callers."""
    return _parse_feed_items(xml_content)


def _record_rss_scan(db, source_ids, attempted_at: datetime, succeeded: bool) -> None:
    db.execute(update(SourceChannel).where(SourceChannel.id.in_(source_ids)).values(
        last_fetched_at=attempted_at,
        error_count=0 if succeeded else func.coalesce(SourceChannel.error_count, 0) + 1,
    ))


def _record_rss_failure(source_ids, attempted_at: datetime) -> None:
    try:
        with SessionLocal() as db:
            _record_rss_scan(db, source_ids, attempted_at, False)
            db.commit()
    except Exception:
        # Never turn an unrecorded scan failure into an ingestion success.
        logger.exception("Could not persist RSS scan failure for sources %s", source_ids)


def fetch_and_ingest_rss(source: SourceChannel, *, alias_ids=()) -> int:
    source_ids = (source.id, *alias_ids)
    attempted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if not source.rss_url:
        _record_rss_failure(source_ids, attempted_at)
        return 0
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            resp = client.get(source.rss_url)
            if resp.status_code != 200:
                logger.warning(f"Failed to fetch RSS {source.title}: HTTP {resp.status_code}")
                _record_rss_failure(source_ids, attempted_at)
                return 0
            # A valid empty feed is a completed scan. Malformed XML or a plain
            # HTML article must be recorded as failure instead of empty success.
            items = _parse_feed_items(resp.text, strict=True)
    except Exception as e:
        logger.error("Error fetching RSS sources %s: %s", source_ids, e)
        _record_rss_failure(source_ids, attempted_at)
        return 0

    # The session has autoflush disabled. Collapse identical entries from the
    # same feed before looking up hashes already stored by earlier scans.
    entries = {}
    for item in items:
        content = f"{item['title']}\n\n{item['description']}".strip()
        if content:
            entries.setdefault(compute_text_hash(content), (item, content))

    try:
        # Network I/O runs concurrently. Serialize the duplicate check through
        # commit so two RSS workers cannot insert the same story.
        with _ingest_lock, SessionLocal(expire_on_commit=False) as db:
            active = db.query(SourceChannel.id).filter(
                SourceChannel.id.in_(source_ids), SourceChannel.is_active.is_(True),
                SourceChannel.is_deleted.is_(False), SourceChannel.source_type == "rss",
                SourceChannel.rss_url == source.rss_url,
            ).order_by(SourceChannel.id).all()
            if not active:
                return 0
            active_ids = [row.id for row in active]
            hashes = list(entries)
            for start in range(0, len(hashes), 500):
                known = db.query(RawPost.text_hash).filter(RawPost.text_hash.in_(hashes[start:start + 500]))
                for (digest,) in known:
                    entries.pop(digest, None)

            new_posts = []
            for digest, (item, content) in entries.items():
                if check_deduplication(content, db=db).is_duplicate:
                    continue
                new_posts.append(RawPost(
                    source_channel_id=active_ids[0],
                    source_url=item["link"],
                    title=item["title"],
                    original_text=content,
                    text_hash=digest,
                    status=RawPostStatus.NEW.value,
                    workflow_status=WorkflowStatus.NEW.value,
                    created_at=datetime.now(timezone.utc),
                ))
            db.add_all(new_posts)
            _record_rss_scan(db, active_ids, attempted_at, True)
            db.commit()
    except Exception:
        logger.exception("Error ingesting RSS items for sources %s", source_ids)
        _record_rss_failure(source_ids, attempted_at)
        return 0

    for post in new_posts:
        try:
            from app.services.outbox_dispatcher import queue_post_notifications
            queue_post_notifications(post)
        except Exception:
            logger.exception("Could not queue notification for post #%s", post.id)
    return len(new_posts)


def _scan_host(feeds) -> int:
    total = 0
    for group in feeds.values():
        with ExitStack() as locks:
            claimed = []
            for source in group:
                lock = try_acquire_source_scan("rss", source.id)
                if lock is not None:
                    locks.callback(lock.release)
                    claimed.append(source)
            if claimed:
                total += fetch_and_ingest_rss(claimed[0], alias_ids=[s.id for s in claimed[1:]])
    return total


def _scan_rss_sources(sources) -> int:
    # Keep requests to one publisher sequential. Identical subscriptions share
    # a response but retain their individual scan state and article history.
    hosts = {}
    for source in sources:
        url = source.rss_url or ""
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        hosts.setdefault(host, {}).setdefault(url, []).append(source)
    if len(hosts) <= 1:
        return sum(_scan_host(group) for group in hosts.values())
    with ThreadPoolExecutor(max_workers=_RSS_HOST_WORKERS, thread_name_prefix="rss") as pool:
        return sum(pool.map(_scan_host, hosts.values()))


def sync_all_rss_sources(source_id: int | None = None, *, due_only: bool = False,
                         interval_seconds: int = 300) -> int:
    sources = []
    db = SessionLocal()
    try:
        query = db.query(SourceChannel).filter_by(source_type="rss", is_active=True, is_deleted=False)
        if source_id is not None:
            query = query.filter(SourceChannel.id == source_id)
        sources = query.order_by(SourceChannel.id).all()
        if due_only:
            sources = [source for source in sources if source_scan_due(
                last_fetched_at=source.last_fetched_at,
                error_count=source.error_count,
                interval_seconds=interval_seconds,
            )]
        db.expunge_all()
    except Exception as e:
        db.rollback()
        logger.error(f"Error querying RSS sources: {e}")
        return 0
    finally:
        db.close()

    return _scan_rss_sources(sources)


def stable_message_id(url: str, guid: str = "") -> int:
    import hashlib
    key = (guid or url or "").strip()
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return int(h[:8], 16) & 0x7FFFFFFF
