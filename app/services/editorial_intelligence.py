"""Local newsroom models. Only historical inputs, no provider calls."""

import math
import re
from collections import Counter, defaultdict
from datetime import timedelta
from statistics import median
from urllib.parse import urlsplit
from app.models import MediaItem, RawPost, PublishLog
from app.services import newsroom as n


def features(title, source, media):
    words = n.terms(title)
    return [
        f"source:{source}",
        f"media:{int(bool(media))}",
        f"words:{min(5, len(words) // 4)}",
        f"question:{'?' in title}",
        f"numbers:{bool(n.numbers(title))}",
    ] + sorted("w:" + w for w in words if len(w) > 2)[:32]


def estimate(model, keys):
    z = model["bias"] + sum(model["weights"].get(k, 0) for k in keys)
    return 1 / (1 + math.exp(-min(30, max(-30, z))))


def fit(samples):
    freq = Counter(k for _, keys, _ in samples for k in keys)
    pos = sum(y for _, _, y in samples)
    weights = {k: 0.0 for k, c in freq.items() if c >= 8}
    model = dict(weights=weights, bias=math.log((pos + 1) / (len(samples) - pos + 1)))
    for epoch in range(10):
        delta = Counter()
        for _, keys, y in samples:
            error = y - estimate(model, keys)
            for k in keys:
                if k in weights:
                    delta[k] += error
        for k in weights:
            weights[k] += 0.25 * (delta[k] - 4 * weights[k]) / (4 + 0.12 * freq[k])
    return model


def train(db):
    data = n.radar(db, 2160, all_events=True)
    cutoff = n.utc() - timedelta(hours=6)
    samples = []
    for event in data["events"]:
        first = event["rows"][-1]
        if first.fetched_at > cutoff or not first.source_id or not first.title:
            continue
        secondary = any(
            i.source_id
            and i.source_id != first.source_id
            and first.fetched_at < i.fetched_at <= first.fetched_at + timedelta(hours=6)
            for i in event["rows"]
        )
        samples.append(
            (
                first.fetched_at,
                features(first.title, first.source_id, first.has_media),
                int(secondary),
            )
        )
    samples.sort(key=lambda r: r[0])
    if len(samples) < 100:
        raise ValueError("Cần ít nhất 100 nhóm tin có đủ thời gian quan sát.")
    split = samples[int(0.8 * len(samples))][0]
    past = [r for r in samples if r[0] < split - timedelta(hours=6)]
    test = [r for r in samples if r[0] >= split]
    if len(past) < 50 or sum(y for _, _, y in past) < 5:
        raise ValueError("Chưa đủ nhóm tin từ nhiều nguồn để huấn luyện.")
    historical = fit(past)
    base = sum(y for _, _, y in past) / len(past)
    scores = [(estimate(historical, x), y) for _, x, y in test]
    best = sorted(scores, key=lambda v: -v[0])[: max(1, len(test) // 10)]
    model = fit(samples)
    model.update(
        total=len(samples),
        test=len(test),
        positive=sum(y for _, _, y in samples),
        top=round(sum(y for _, y in best) * 100 / len(best), 2),
        mean=round(sum(y for _, y in scores) * 100 / len(scores), 2),
        brier=round(sum((p - y) ** 2 for p, y in scores) / len(scores), 6),
        baseline=round(sum((base - y) ** 2 for _, y in scores) / len(scores), 6),
        trained=n.utc().isoformat(timespec="minutes"),
    )
    n.save(db, "forecast", model)
    return model


def score(model, event):
    if not model:
        return None
    first = event["rows"][-1]
    keys = features(first.title or "", first.source_id, first.has_media)
    return round(100 * estimate(model, keys), 2)


def style(db, target):
    records = (
        db.query(RawPost.edited_text)
        .join(PublishLog, PublishLog.raw_post_id == RawPost.id)
        .filter(
            RawPost.deleted_at.is_(None),
            PublishLog.status == "success",
            RawPost.edited_text != "",
        )
    )
    if target:
        records = records.filter(PublishLog.publish_target_id == target)
    texts = [
        s.strip() for (s,) in records.distinct().limit(100) if len(s.split()) >= 10
    ]
    saved = n.read(db, f"examples.{target}")
    extra = saved.get("ids", [])
    if extra:
        texts.extend(
            t
            for (t,) in db.query(RawPost.edited_text).filter(
                RawPost.id.in_(extra), RawPost.deleted_at.is_(None)
            )
            if t and len(t.split()) >= 10
        )
    texts = list(dict.fromkeys(texts))
    if not texts:
        return dict(count=0, instruction="", ids=extra, enabled=saved.get("enabled"))
    paragraphs = [p for t in texts for p in t.splitlines() if p.strip()]
    sentence_lengths = [
        len(s.split())
        for t in texts
        for s in re.split(r"(?<=[.!?])\s+", t)
        if len(s.split()) > 2
    ]
    lengths = [len(t.split()) for t in texts]
    opening = Counter(" ".join(t.lower().split()[:2]) for t in texts).most_common(1)[0]
    length = int(median(lengths))
    per = int(median(sentence_lengths or lengths))
    paragraph = int(median(len(p.split()) for p in paragraphs))
    lead = (
        "câu hỏi"
        if sum("?" in t[:100] for t in texts) > len(texts) / 2
        else "câu trần thuật"
    )
    instruction = (
        f"Mở bằng {lead}. Khoảng {length} từ, {per} từ/câu, {paragraph} từ/đoạn."
    )
    if sum("#" in t for t in texts) < len(texts) / 2:
        instruction += " Hạn chế hashtag."
    return dict(
        count=len(texts),
        words=length,
        per=per,
        paragraph=paragraph,
        instruction=instruction,
        opening=opening[0] if opening[1] >= 3 else "",
        ids=extra,
        enabled=saved.get("enabled"),
    )


def adapt(text, profile):
    if not profile.get("count"):
        return text
    paras = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if (
            not paras
            or len((paras[-1] + " " + sentence).split()) > profile["paragraph"] * 1.2
        ):
            paras.append(sentence)
        else:
            paras[-1] += " " + sentence
    return "\n\n".join(paras)


def host(url):
    try:
        name = (urlsplit(url or "").hostname or "").removeprefix("www.")
        return name
    except ValueError:
        return ""


def provenance(db, ms):
    ids = [m["id"] for m in ms]
    sources = {
        pid: host(url)
        for pid, url in db.query(RawPost.id, RawPost.source_url).filter(
            RawPost.id.in_(ids)
        )
    }
    duplicates = defaultdict(list)
    facts = defaultdict(lambda: defaultdict(list))
    for m in ms:
        body = n.norm(m["text"].partition("\n")[2])
        if len(body) > 80:
            duplicates[body[:240]].append(m["id"])
        for value, unit in re.findall(
            r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(người chết|người bị thương|người thiệt mạng|tỷ đồng|triệu đồng|km/h|ca bệnh|héc ta|phần trăm|%|độ c|căn nhà|hộ dân|nạn nhân)",
            m["text"].lower(),
        ):
            if m["id"] not in facts[unit][value]:
                facts[unit][value].append(m["id"])
    differences = {
        k: dict(v)
        for k, v in facts.items()
        if len(v) > 1 and len({p for group in v.values() for p in group}) > 1
    }
    media = []
    from app.config import resolve_media_path
    from PIL import Image

    for mid, pid, url, path, digest in (
        db.query(
            MediaItem.id,
            MediaItem.raw_post_id,
            MediaItem.remote_url,
            MediaItem.file_path,
            MediaItem.file_sha256,
        )
        .filter(MediaItem.raw_post_id.in_(ids), MediaItem.media_type == "photo")
        .limit(40)
    ):
        local = resolve_media_path(path) if path else None
        status = "Chưa có ảnh tại máy"
        if local and local.is_file():
            try:
                with Image.open(local) as im:
                    w, h = im.size
                    im.verify()
                status = f"{w} × {h} px"
            except (OSError, ValueError, Image.DecompressionBombError):
                status = "Không đọc được tệp ảnh"
        related = []
        if url or digest:
            same = (
                MediaItem.file_sha256 == digest
                if digest
                else MediaItem.remote_url == url
            )
            related = [
                p
                for (p,) in db.query(MediaItem.raw_post_id)
                .join(RawPost, RawPost.id == MediaItem.raw_post_id)
                .filter(
                    same, RawPost.deleted_at.is_(None), ~MediaItem.raw_post_id.in_(ids)
                )
                .distinct()
                .limit(4)
            ]
        media.append(
            dict(id=mid, pid=pid, host=host(url), status=status, related=related)
        )
    return dict(
        sources=sources,
        domains=len(set(filter(None, sources.values()))),
        copies=[v for v in duplicates.values() if len(v) > 1],
        differences=differences,
        media=media,
    )
