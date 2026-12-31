"""Persisted, local-only editorial jobs. Branches never dispatch posts or invoke remote providers."""

import asyncio
import json
import logging
import re
import uuid
from datetime import timedelta
import psutil
from app.models import AppSetting, User
from app.services import newsroom as n, editorial_intelligence as ei
from app.database import SessionLocal
from sqlalchemy.exc import OperationalError

ACTIONS = {
    "summary": "Tóm tắt",
    "style": "Theo văn phong",
    "check": "Đối chiếu nguồn",
    "facebook": "Bài Facebook",
    "telegram": "Tin Telegram",
    "script": "Lời dẫn",
    "video": "Video tiêu đề",
    "watch": "Theo dõi",
    "review": "Chờ duyệt nội bộ",
    "skip": "Bỏ qua",
}
CONDITIONS = {
    "media": "Có tư liệu",
    "sources": "Đạt số nguồn",
    "score": "Đạt điểm",
    "gap": "Chưa đăng",
    "verified": "Trích nguyên văn, nhiều miền và không có cảnh báo số liệu",
}
DEFAULT = dict(
    hours=24,
    count=5,
    query="",
    minimum=2,
    score=50,
    condition="sources",
    common=["summary", "check"],
    yes=["facebook", "script", "review"],
    no=["review"],
    media=False,
    gap=True,
    aspect="9:16",
    voice="",
    target=0,
)
PREFIX = "editorjob."
LOG = logging.getLogger(__name__)


def validate(plan):
    if not isinstance(plan, dict):
        raise ValueError("Cấu hình không hợp lệ")
    cfg = {k: plan.get(k, v) for k, v in DEFAULT.items()}
    for key, low, high in [
        ("hours", 1, 2160),
        ("count", 1, 10),
        ("score", 0, 100),
        ("minimum", 1, 50),
        ("target", 0, 2**31 - 1),
    ]:
        if type(cfg[key]) != int or not low <= cfg[key] <= high:
            raise ValueError("Thông số không hợp lệ: " + key)
    if cfg["condition"] not in tuple(CONDITIONS) or cfg["aspect"] not in (
        "9:16",
        "16:9",
        "1:1",
    ):
        raise ValueError("Chọn điều kiện hoặc tỷ lệ hợp lệ")
    if any(type(cfg[k]) != bool for k in ["media", "gap"]) or any(
        not isinstance(cfg[k], str) or len(cfg[k]) > 180 for k in ["query", "voice"]
    ):
        raise ValueError("Kiểm tra bộ lọc và giọng đọc")
    for key in ("common", "yes", "no"):
        steps = cfg[key]
        if (
            not isinstance(steps, list)
            or len(steps) > 12
            or any(s not in tuple(ACTIONS) for s in steps)
            or len(set(steps)) != len(steps)
        ):
            raise ValueError("Mỗi thao tác chỉ được dùng một lần trong cùng nhánh")
        if "skip" in steps and (len(steps) > 1 or key == "common"):
            raise ValueError("Bỏ qua phải đứng riêng trong một nhánh")
    if not cfg["yes"] or not cfg["no"]:
        raise ValueError("Chọn thao tác cho cả hai nhánh")
    if "video" in cfg["common"] + cfg["yes"] + cfg["no"]:
        from app.services.voice_studio import _load_vieneu_presets_meta

        if cfg["voice"] not in _load_vieneu_presets_meta():
            raise ValueError("Chọn giọng VieNeu có sẵn trước khi dựng")
    return cfg


def interpret(command, base):
    s = " " + n.norm(command) + " "
    cfg = base.copy()

    def find(pattern, default):
        match = re.search(pattern, s)
        return int(match[1]) if match else default

    cfg["hours"] = find(r"(\d+) gio", find(r"(\d+) ngay", 1) * 24)
    cfg["count"] = find(r"(\d+) (?:tin|su kien|bai)", 5)
    cfg["minimum"] = find(r"(\d+) nguon", 1)
    cfg["score"] = find(r"(\d+) diem", 0)
    cfg["media"] = any(w in s for w in ("co anh", "co hinh", "co tu lieu"))
    cfg["gap"] = "chua dang" in s
    cfg["condition"] = "sources" if cfg["minimum"] > 1 else "score"
    topic = re.search(
        r"(?:chu de|tin ve|su kien ve|tin tuc ve|tin)\s+(.+?)(?=\s+(?:trong|hom nay|co anh|co hinh|chua dang|duoc|tu \d|it nhat|tren \d|viet|tao|lam|va |xuat|tom tat|kiem tra)|$)",
        s.strip(),
    )
    cfg["query"] = (
        topic[1]
        if topic
        and not re.match(
            r"(trong|co |chua |hom nay|nong|tu |it |duoc |\d+|va )", topic[1]
        )
        else ""
    )
    if not s.strip():
        raise ValueError("Hãy nhập yêu cầu trước khi lập quy trình.")
    for ratio in ("9:16","16:9","1:1"):
        if ratio in command:
            cfg["aspect"]=ratio
    if 'doi chieu' in s or 'kiem chung' in s:
        cfg["condition"]="verified"
    cfg["common"] = ["style" if "phong cach" in s else "summary", "check"]
    cfg["yes"] = [
        name
        for word, name in [
            ("facebook", "facebook"),
            ("telegram", "telegram"),
            ("kich ban", "script"),
            ("video", "video"),
            ("theo doi", "watch"),
        ]
        if word in s and not re.search(r"(?:khong|bo qua|dung) (?:tao |viet |lam )?"+word+r"\b",s)
    ] + ["review"]
    cfg["no"] = ["skip"]
    return cfg


def selection(db, cfg):
    r = n.radar(
        db,
        cfg["hours"],
        cfg["target"],
        cfg["query"],
        media=cfg["media"],
        gap=cfg["gap"],
        all_events=True,
    )
    return r["events"][: cfg["count"]]


def submit(db, uid, cfg):
    cfg = validate(cfg)
    events = selection(db, cfg)
    if not events:
        raise ValueError("Không tìm thấy sự kiện. Hãy nới bộ lọc hoặc tăng số giờ.")
    key = uuid.uuid4().hex
    job = dict(
        id=key,
        user=uid,
        plan=cfg,
        created=n.utc().isoformat(),
        state="queued",
        tries=0,
        items=[
            dict(
                id=e["id"],
                title=e["title"],
                score=e["score"],
                sources=e["sources"],
                media=e["media"],
                posted=e["posted"],
                ids=[r.id for r in e["rows"][:30]],
                outputs={},
                done=[],
            )
            for e in events
        ],
    )
    n.save(db, PREFIX + key, job)
    return key


def handle(db, job):
    cfg = job["plan"]
    key = PREFIX + job["id"]
    learned = ei.style(db, cfg["target"])
    for item in job["items"]:
        if item.get("complete"):
            continue
        rows = (
            db.query(n.P)
            .filter(n.P.id.in_(item["ids"]), n.P.deleted_at.is_(None))
            .all()
        )
        rows.sort(key=lambda p: item["ids"].index(p.id))
        if not rows or rows[0].id != item["id"]:
            item.update(complete=True, skipped=True)
            n.save(db, key, job)
            continue
        ms = n.members(db, dict(rows=rows))
        out = item["outputs"]

        def apply(stage, steps):
            for name in steps:
                tag = stage + "." + name
                if tag in item["done"]:
                    continue
                text = out.get("summary", item["title"])
                if name == "skip":
                    item["skipped"] = True
                elif name == "summary":
                    out["summary"] = n.local_summary(ms, 150)
                    item.pop("verified",None)
                elif name == "style":
                    item.pop("verified",None)
                    out["summary"] = ei.adapt(
                        n.local_summary(ms, learned.get("words", 150)), learned
                    )
                elif name == "check":
                    audit = ei.provenance(db, ms)
                    warnings = [
                        msg for row in n.evidence(text, ms) for msg in row["issues"]
                    ]
                    if audit["differences"]:
                        warnings.append("Khác số liệu giữa các tin")
                    if audit["domains"] < 2 or audit["copies"]:
                        warnings.append("Chưa đủ căn cứ từ nhiều nguồn riêng biệt")
                    out["check"] = (
                        " · ".join(dict.fromkeys(warnings))
                        or "Khớp trích đoạn, cần duyệt ngữ cảnh"
                    )
                    item["verified"] = not warnings
                elif name in ("facebook", "telegram", "script"):
                    limit = {"facebook": 900, "telegram": 550, "script": 1200}[name]
                    body = (
                        text
                        if text.startswith(item["title"])
                        else item["title"] + "\n\n" + text
                    )
                    out[name] = (
                        body
                        if len(body) <= limit
                        else body[:limit].rsplit(" ", 1)[0] + "…"
                    )
                elif name == "watch":
                    watch = n.read(db, f"watch.{job['user']}")
                    watch.setdefault(str(item["id"]), job["created"])
                    n.save(db, f"watch.{job['user']}", watch)
                elif name == "review":
                    item["review"] = True
                elif name == "video":
                    item["video"] = True
                item["done"].append(tag)
                n.save(db, key, job)

        apply("common", cfg["common"])
        if cfg["condition"] == "verified" and "verified" not in item:
            apply("gate", ["check"])
        passed = {
            "media": item["media"],
            "sources": item["sources"] >= cfg["minimum"],
            "gap": not item["posted"],
            "score": item["score"] >= cfg["score"],
            "verified": item.get("verified", False),
        }[cfg["condition"]]
        item["branch"] = "yes" if passed else "no"
        apply(item["branch"], cfg[item["branch"]])
        item["complete"] = True
        n.save(db, key, job)
    videos = [i for i in job["items"] if i.get("video") and not i.get("skipped")]
    if videos and not job.get("video"):
        from app.services import digest_video as dv

        digest = dict(
            created=job["created"],
            ids=[i["id"] for i in videos],
            text="Bản tin\n\n"
            + "\n\n".join(
                " ".join(i["title"].split())
                + "\n\n"
                + " ".join(i["outputs"].get("summary", "").split())
                + f"\n\nNguồn nội bộ: #{i['id']}"
                for i in videos
            ),
        )
        job["video"] = dv.enqueue(db, cfg["target"], digest, cfg)
    job.update(state="done", error="")
    n.save(db, key, job)


def tick():
    with SessionLocal() as db:
        records = (
            db.query(AppSetting.key, AppSetting.value)
            .filter(AppSetting.key.like("newsroom." + PREFIX + "%"),
                     AppSetting.value.contains('"state": "queued"') | AppSetting.value.contains('"state": "running"'))
            .order_by(AppSetting.created_at)
        )
        for name, raw in records.all():
            job = json.loads(raw)
            if job["state"] == "running":
                try:
                    if psutil.Process(job["pid"]).create_time() == job["birth"]:
                        continue
                except psutil.NoSuchProcess:
                    pass
            elif job["state"] != "queued" or job.get("after", "") > n.utc().isoformat():
                continue
            user = db.get(User, job["user"])
            if not user or not user.is_active or not user.is_editor:
                job.update(state="failed", error="Tài khoản không còn quyền biên tập")
                n.save(db, PREFIX + job["id"], job)
                continue
            proc = psutil.Process()
            job.update(
                state="running",
                pid=proc.pid,
                birth=proc.create_time(),
                tries=job["tries"] + 1,
            )
            claimed = (
                db.query(AppSetting)
                .filter_by(key=name, value=raw)
                .update(
                    {"value": json.dumps(job, ensure_ascii=False)},
                    synchronize_session=False,
                )
            )
            db.commit()
            if not claimed:
                continue
            try:
                handle(db, job)
            except Exception as exc:
                db.rollback()
                retry = (
                    isinstance(exc, (OSError, OperationalError)) and job["tries"] < 3
                )
                job.update(
                    state="queued" if retry else "failed",
                    after=(n.utc() + timedelta(seconds=15 * job["tries"])).isoformat(),
                    error="Có lỗi khi xử lý. Các bước hoàn tất được giữ lại.",
                )
                n.save(db, PREFIX + job["id"], job)
                LOG.exception("Editorial flow %s failed", job["id"])
            return True
    return False


async def worker():
    while True:
        try:
            if await asyncio.to_thread(tick):
                continue
        except Exception:
            LOG.exception("Không xử lý được hàng đợi biên tập")
        await asyncio.sleep(5)
