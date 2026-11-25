import re
import logging
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
import httpx
from app.database import SessionLocal
from app.models import SourceChannel, RawPost, RawPostStatus, WorkflowStatus
from app.services.deduplication import check_deduplication, compute_text_hash

logger = logging.getLogger("inew.rss")


def clean_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    clean = re.sub(r"<[^>]+>", " ", raw_html)
    clean = re.sub(r"\s+", " ", clean)
    return clean.strip()


def parse_feed_items(xml_content: str):
    items = []
    try:
        root = ET.fromstring(xml_content)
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
        logger.error(f"Error parsing RSS XML: {e}")
    return items


def fetch_and_ingest_rss(source: SourceChannel) -> int:
    if not source.rss_url:
        return 0
    new_count = 0
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            resp = client.get(source.rss_url)
            if resp.status_code != 200:
                logger.warning(f"Failed to fetch RSS {source.title}: HTTP {resp.status_code}")
                return 0
            items = parse_feed_items(resp.text)
    except Exception as e:
        logger.error(f"Error fetching RSS {source.rss_url}: {e}")
        return 0

    db = SessionLocal()
    try:
        new_posts = []
        for it in items:
            title = it["title"]
            desc = it["description"]
            text_content = f"{title}\n\n{desc}".strip()
            if not text_content:
                continue

            # Check duplicate reusing active session
            is_dup, _ = check_deduplication(text_content, db=db)
            if is_dup:
                continue

            h = compute_text_hash(text_content)
            post = RawPost(
                source_channel_id=source.id,
                source_url=it["link"],
                title=title,
                original_text=text_content,
                text_hash=h,
                status=RawPostStatus.NEW.value,
                workflow_status=WorkflowStatus.CLAIMED.value,
                created_at=datetime.now(timezone.utc)
            )
            db.add(post)
            new_posts.append(post)
            new_count += 1
        db.commit()
        for p in new_posts:
            try:
                from app.services.outbox_dispatcher import queue_post_notifications
                queue_post_notifications(p)
            except Exception as e_notif:
                logger.debug(f"Could not queue outbox notification for post #{p.id}: {e_notif}")
    except Exception as e:
        db.rollback()
        logger.error(f"Error ingesting RSS items for {source.title}: {e}")
    finally:
        db.close()
    return new_count


def sync_all_rss_sources() -> int:
    sources = []
    db = SessionLocal()
    try:
        sources = db.query(SourceChannel).filter_by(source_type="rss", is_active=True).all()
        db.expunge_all()
    except Exception as e:
        db.rollback()
        logger.error(f"Error querying RSS sources: {e}")
        return 0
    finally:
        db.close()

    total_new = 0
    for s in sources:
        total_new += fetch_and_ingest_rss(s)
    return total_new


def stable_message_id(url: str, guid: str = "") -> int:
    import hashlib
    key = (guid or url or "").strip()
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return int(h[:8], 16) & 0x7FFFFFFF
