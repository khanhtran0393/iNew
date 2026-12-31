"""Local, explainable editorial ranking. Never submits content to a provider."""

import asyncio
import html
import json
import logging
import re
import unicodedata
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
from statistics import median
from app.models import EditorialGroup, OutboxNotification
from app.models import (
    RawPost as P,
    AppSetting,
    PublishLog,
    SourceChannel,
    PublishTarget,
)


def utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def norm(text):
    s = unicodedata.normalize(
        "NFD", html.unescape(text or "").lower().replace("đ", "d")
    )
    return " ".join(
        re.findall("[a-z0-9]+", "".join(c for c in s if not unicodedata.combining(c)))
    )


def terms(text):
    return set(norm(text).split()) - set(
        "va la cua voi ve trong mot cac khi cho tai nhung da tu co duoc den sau nay se tren bi nguoi".split()
    )


def read(db, key):
    record = db.get(AppSetting, "newsroom." + key)
    return json.loads(record.value) if record else {}


def save(db, key, value):
    db.merge(
        AppSetting(key="newsroom." + key, value=json.dumps(value, ensure_ascii=False))
    )
    db.commit()


def profile(db, target):
    return read(db, f"channel.{target}")


def learn(db, target):
    rows = (
        db.query(P.edited_text)
        .join(PublishLog, PublishLog.raw_post_id == P.id)
        .filter(
            PublishLog.status == "success",
            PublishLog.publish_target_id == target,
            P.deleted_at.is_(None),
            P.edited_text != "",
        )
        .distinct()
        .limit(100)
        .all()
    )
    from app.models import RawPostEditHistory as H

    history = (
        db.query(H.old_text, H.new_text)
        .join(PublishLog, PublishLog.raw_post_id == H.raw_post_id)
        .filter(
            PublishLog.publish_target_id == target,
            PublishLog.status == "success",
            H.old_text != "",
            H.new_text != "",
        )
        .limit(100)
        .all()
    )
    deltas = [len(new.split()) - len(old.split()) for old, new in history]
    samples = [t.strip() for (t,) in rows if t.strip()]
    return dict(
        edits=len(deltas),
        delta=int(median(deltas)) if deltas else 0,
        samples=len(samples),
        words=int(median(len(t.split()) for t in samples)) if samples else 0,
        hashtags=round(sum("#" in t for t in samples) / len(samples), 2)
        if samples
        else 0,
    )


def numbers(s):
    return set(re.findall(r"\d+(?:[.,:/-]\d+)*%?", s or ""))


def evidence(draft, members):
    result = []
    for line in re.split(r"(?<=[.!?])\s+|\n+", draft.strip())[:80]:
        if not line.strip():
            continue
        tokens = terms(line)
        overlap, item = max(
            ((len(tokens & m["terms"]) / max(1, len(tokens)), m) for m in members),
            key=lambda pair: (line.casefold() in pair[1]["text"].casefold(), pair[0]),
        )
        missing = numbers(line) - numbers(item["text"])
        quotes = re.findall('[“"]([^”"]+)[”"]', line)
        exact = line.casefold() in item["text"].casefold()
        issues = []
        if missing:
            issues.append("Số chưa khớp: " + ", ".join(sorted(missing)))
        if any(q.casefold() not in item["text"].casefold() for q in quotes):
            issues.append("Chưa thấy trích dẫn")
        if not exact:
            issues.append(
                "Cần đọc lại ngữ cảnh" if overlap >= 0.6 else "Ít từ trùng với nguồn"
            )
        fragments = re.split(r"(?<=[.!?])\s+|\n+", item["text"])
        excerpt = next((x for x in fragments if line.casefold() in x.casefold()), None)
        if excerpt is None:
            excerpt = max(fragments, key=lambda x: len(terms(x) & tokens), default="")
        names = re.findall(r"\b[A-ZÀ-ỸĐ][a-zà-ỹđ]+(?:\s+[A-ZÀ-ỸĐ][a-zà-ỹđ]+)+",line)
        for name in names:
            if all(name.casefold() not in m["text"].casefold() for m in members):
                issues.append("Tên riêng chưa thấy trong nhóm: "+name)
        corroboration = {m["id"] for m in members if line.casefold() in m["text"].casefold()}
        result.append(
            dict(support=sorted(corroboration),line=line, source=item["id"], excerpt=excerpt[:600], issues=issues)
        )
    return result


def queue_alert(db, target, local, cfg):
    group = (
        db.query(EditorialGroup)
        .filter_by(id=cfg["alert_group"], is_active=True)
        .first()
    )
    if not group:
        return
    name = f"alert.{target}"
    previous = read(db, name)
    if previous.get("time") and local - datetime.fromisoformat(
        previous["time"]
    ) < timedelta(minutes=15):
        return
    hot = radar(db, 1, target, minimum=2, gap=True, mode="hot")
    found = [
        e
        for e in hot["events"]
        if e["score"] >= cfg["threshold"]
        and e["recent"] > e["before"]
        and (not cfg["topics"] or e["match"])
        and not any(i.id in previous.get("ids", []) for i in e["rows"])
    ]
    ids = previous.get("ids", [])
    if found:
        e = found[0]
        ids = ([i.id for i in e["rows"]] + ids)[:250]
        db.add(
            OutboxNotification(
                editorial_group_id=group.id,
                raw_post_id=e["id"],
                text=f"Radar iNew · #{e['id']} · {e['sources']} nguồn · {e['score']}/100\n"
                + html.escape(e["title"]),
            )
        )
    save(db, name, dict(time=local.isoformat(), ids=ids))


def parse(query, hours, minimum, media, gap):
    s = norm(query)

    def number(pattern, default):
        m = re.search(pattern, s)
        return int(m[1]) if m else default

    hours = min(2160, max(1, number(r"(\d+) gio", hours)))
    minimum = max(1, number(r"(\d+) nguon", minimum))
    media = media or "co hinh anh" in s or "co anh" in s
    gap = gap or "chua dang" in s
    limit = min(100, max(1, number(r"(\d+) tin", 30)))
    s = re.sub(
        r"tim (cho toi )?|\d+ tin\b|trong \d+ gio( qua)?|co (hinh )?anh|duoc (it nhat )?\d+ nguon( doc lap)?( dua tin)?|(va )?chua dang( len fanpage)?",
        " ",
        s,
    )
    return terms(s), hours, minimum, media, gap, limit


def radar(
    db,
    hours=24,
    target=0,
    query="",
    minimum=1,
    media=False,
    gap=False,
    window=15,
    focus=0,
    mode="top",
    watched=None,
    all_events=False,
):
    keys, hours, minimum, media, gap, limit = parse(query, hours, minimum, media, gap)
    now = utc()
    config = profile(db, target)
    topics = [norm(t) for t in config.get("topics", "").split(",") if norm(t)]
    feedback = read(db, "performance") if target else {}
    affinity = Counter()
    if feedback:
        ratings = {
            int(k.split(".")[1]): v
            for k, v in feedback.items()
            if k.startswith(str(target) + ".") and v["views"] > 0
        }
        for pid, title in db.query(P.id, P.title).filter(
            P.id.in_(list(ratings)[:500]), P.deleted_at.is_(None)
        ):
            stat = ratings[pid]
            weight = min(5, round(100 * stat["interactions"] / stat["views"]))
            affinity.update({word: weight for word in terms(title) if len(word) >= 3})
    published = db.query(PublishLog.raw_post_id).filter(PublishLog.status == "success")
    if target:
        published = published.filter(PublishLog.publish_target_id == target)
    posted = {p for (p,) in published}
    from sqlalchemy import func

    received = func.coalesce(P.fetched_at, P.received_at, P.created_at)
    rows = (
        db.query(
            P.id,
            P.title,
            P.source_id,
            received.label("fetched_at"),
            P.published_at_source,
            P.has_media.label("has_media"),
            P.duplicate_of_id,
            P.text_hash,
            SourceChannel.title.label("channel"),
        )
        .outerjoin(SourceChannel, SourceChannel.id == P.source_id)
        .filter(
            P.deleted_at.is_(None),
            received >= now - timedelta(hours=hours),
            P.status != "archived",
        )
        .order_by(received.desc(), P.id.desc())
        .limit(20000)
        .all()
    )
    groups, lookup, index, hashes = [], {}, defaultdict(list), {}
    for r in rows:
        tokens = terms(r.title)
        group = (
            lookup.get(r.duplicate_of_id) or lookup.get(r.id) or hashes.get(r.text_hash)
        )
        if group is None and len(tokens) >= 4:
            # Only compare to recent anchors. Require strong agreement to avoid transitive drift.
            candidates = Counter(i for word in tokens for i in index[word][-80:])
            for i, n in candidates.most_common(6):
                g = groups[i]
                if (
                    n >= 4
                    and n / len(tokens | g["tokens"]) >= 0.58
                    and g["rows"][0].fetched_at - r.fetched_at <= timedelta(days=3)
                ):
                    group = g
                    break
        if group is None:
            group = dict(tokens=tokens, rows=[])
            for word in tokens:
                index[word].append(len(groups))
            groups.append(group)
        group["rows"].append(r)
        lookup[r.id] = group
        if r.duplicate_of_id:
            lookup.setdefault(r.duplicate_of_id, group)
        if r.text_hash:
            hashes[r.text_hash] = group
    events = []
    for g in groups:
        items = g["rows"]
        r = items[0]
        if focus and not any(i.id == focus for i in items):
            continue
        sources = len({i.source_id for i in items if i.source_id})
        has_media = any(i.has_media for i in items)
        done = any(i.id in posted for i in items)
        if not focus and (
            sources < minimum
            or (media and not has_media)
            or (gap and done)
            or (keys and not any(keys <= terms(i.title) for i in items))
        ):
            continue
        ages = [(now - i.fetched_at).total_seconds() / 60 for i in items]
        recent = sum(a < window for a in ages)
        before = sum(window <= a < window * 2 for a in ages)
        match = any(t in norm(i.title) for i in items for t in topics)
        age = max(
            0, (now - (r.published_at_source or r.fetched_at)).total_seconds() / 3600
        )
        scores = {
            "Mới": max(0, 25 - int(age * 2)),
            "Nhịp tin": min(20, 5 * recent + 5 * max(0, recent - before)),
            "Nguồn": min(20, sources * 5),
            "Tư liệu": 10 * has_media,
            "Chưa đăng": 10 * int(not done),
            "Chủ đề": 15 * match,
        }
        if affinity:
            scores["Chủ đề"] = 10 * match
            scores["Tương tác trước đây"] = min(
                5, sum(affinity[t] for t in g["tokens"])
            )
        follow = next((str(i.id) for i in items if str(i.id) in (watched or {})), None)
        if mode == "watch" and not follow:
            continue
        if mode == "hot" and not recent:
            continue
        if mode == "video" and not has_media:
            continue
        if mode == "channel" and topics and not match:
            continue
        events.append(
            dict(
                follow=follow,
                updated=bool(follow and r.fetched_at.isoformat() > watched[follow]),
                id=r.id,
                title=html.unescape(r.title or "") or f"Tin #{r.id}",
                rows=items,
                sources=sources,
                media=has_media,
                posted=done,
                score=sum(scores.values()),
                scores=scores,
                recent=recent,
                before=before,
                match=match,
            )
        )
    events.sort(key=lambda e: e["score"], reverse=True)
    if mode=="forecast":
        from app.services.editorial_intelligence import score
        model=read(db,"forecast")
        if model:
            for e in events:
                e["forecast"]=score(model,e)
            events.sort(key=lambda e:e["forecast"],reverse=True)
    if mode == "hot":
        events.sort(
            key=lambda e: (e["recent"] - e["before"], e["recent"]), reverse=True
        )
    return dict(
        events=events if all_events else events[:limit],
        scanned=len(rows),
        total=len(events),
        hours=hours,
        limit=limit,
    )


def members(db, event):
    ids = [i.id for i in event["rows"][:30]]
    records = db.query(P).filter(P.id.in_(ids), P.deleted_at.is_(None)).all()
    records.sort(key=lambda p: ids.index(p.id))
    result = []
    for p in records:
        text = html.unescape(
            "\n".join(filter(None, [p.title, p.original_text, p.article_text]))
        )[:16000]
        result.append(
            dict(
                id=p.id,
                text=text,
                terms=terms(text),
                draft=p.edited_text or p.ai_video_script or "",
            )
        )
    return result


def digest(db, target, hours=24):
    config = profile(db, target)
    result = radar(db, hours, target, gap=True, query="100 tin", mode="channel")
    selected = [
        e
        for e in result["events"]
        if e["score"] >= config.get("threshold", 0)
        and (not config.get("topics") or e["match"])
    ][: config.get("count", 10)]
    lines = [config.get("intro") or "Bản tin tổng hợp"]
    for e in selected:
        lines.append(e["title"])
        for m in members(db, e)[:3]:
            body = next(
                (
                    s
                    for s in m["text"].splitlines()[1:]
                    if len(s) > 40 and s != e["title"]
                ),
                "",
            )
            if body:
                lines.append(" ".join(body.split()[: config.get("words", 60)]))
                break
        lines.append(
            "Nguồn nội bộ: " + ", ".join("#" + str(i.id) for i in e["rows"][:5])
        )
    return dict(
        text="\n\n".join(lines),
        ids=[e["id"] for e in selected],
        created=utc().isoformat(),
    )


def scheduled(db):
    local = utc() + timedelta(hours=7)
    for key, value in (
        db.query(AppSetting.key, AppSetting.value)
        .filter(AppSetting.key.like("newsroom.channel.%"))
        .all()
    ):
        config = json.loads(value)
        target = int(key.split(".")[-1])
        if (
            target
            and not db.query(PublishTarget.id)
            .filter_by(id=target, is_active=True)
            .first()
        ):
            continue
        if config.get("alert_group"):
            try:
                queue_alert(db, target, local, config)
            except Exception:
                db.rollback()
                logging.getLogger(__name__).exception("Không tạo được cảnh báo, tiếp tục xử lý lịch nháp")
        for slot in config.get("slots", []):
            if (
                not 0
                <= (
                    local
                    - local.replace(
                        hour=int(slot[:2]),
                        minute=int(slot[3:]),
                        second=0,
                        microsecond=0,
                    )
                ).total_seconds()
                < 120
            ):
                continue
            name = f"digest.{target}.{local:%Y%m%d}.{slot}"
            if not read(db, name):
                save(db, name, digest(db, target, config.get("hours", 24)))


async def worker():
    from app.database import SessionLocal

    def run():
        with SessionLocal() as db:
            scheduled(db)

    while True:
        try:
            await asyncio.to_thread(run)
        except Exception:
            logging.getLogger(__name__).exception("Không tạo được bản tin theo lịch")
        await asyncio.sleep(30)


def allows_publication(db, post, target, script):
    """Optional extra restrictions only. Existing approval and dispatch checks still apply."""
    hold = read(db, f"hold.{target}.{post.id}")
    if hold and (
        hold.get("paused")
        or datetime.fromisoformat(hold["due"]) > utc() + timedelta(hours=7)
    ):
        return False
    cfg = profile(db, target)
    if cfg.get("policy", "inherit") == "inherit":
        return True
    if cfg["policy"] != "filter":
        return False
    start = (utc() + timedelta(hours=7)).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(hours=7)
    used = (
        db.query(PublishLog.id)
        .filter(
            PublishLog.publish_target_id == target,
            PublishLog.created_at >= start,
            PublishLog.status.in_(
                ["success", "processing", "checking", "pending", "uploading"]
            ),
        )
        .count()
    )
    if used >= cfg["daily"]:
        return False
    events = radar(db, cfg["hours"], target, focus=post.id)["events"]
    if not events:
        return False
    e = events[0]
    if (
        e["posted"]
        or e["score"] < cfg["threshold"]
        or (cfg["topics"] and not e["match"])
    ):
        return False
    ms = members(db, e)
    text = script.get("voiceover")
    if (
        script.get("quality_warnings")
        or not ms
        or not isinstance(text, str)
        or not text.strip()
    ):
        return False
    lines = re.split(r"(?<=[.!?])\s+|\n+", text.strip())
    return len(lines) <= 80 and not any(c["issues"] for c in evidence(text, ms))


def local_summary(ms, word_limit=150):
    """Rank unique sentences by similarity to the event vocabulary, favor source diversity."""
    from math import log

    rows = []
    seen = set()
    usage = Counter()
    for m in ms:
        for line in re.split(r"(?<=[.!?])\s+|\n+", m["text"])[:24]:
            line = line.strip()
            tokens = terms(line)
            if not 6 <= len(tokens) <= 75 or norm(line) in seen:
                continue
            seen.add(norm(line))
            usage.update(tokens)
            rows.append((m["id"], line, tokens))
    if not rows:
        return ms[0]["text"][:600]
    chosen = []
    used = set()
    covered = set()
    for _ in range(min(10, len(rows))):

        def rank(row):
            pid, _, tokens = row
            weight = sum(log(1 + usage[w]) for w in tokens - covered)
            return weight / (len(tokens) ** 0.7) * (1 if pid not in used else 0.6)

        current = max(rows, key=rank)
        pid, line, tokens = current
        if not tokens - covered:
            break
        rows.remove(current)
        if chosen and len(line.split()) > word_limit:
            continue
        chosen.append(line)
        word_limit -= len(line.split())
        covered.update(tokens)
        used.add(pid)
        if word_limit < 6:
            break
    return "\n\n".join(chosen)
