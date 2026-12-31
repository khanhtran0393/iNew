"""Offline Vietnamese headline reels. One durable queue and one local renderer."""

import asyncio
import hashlib
import json
import logging
import re
import wave
from datetime import timedelta

import psutil

from app.config import settings
from app.models import AppSetting, PublishTarget
from app.services import newsroom as n
from app.services.one_click_recovery import (

    render_simple_video,
    _stamp,
)
from app.services.video_editor_service import FRAME_SIZES
from app.services.video_quality import inspect_video

PREFIX = "digest_video."
OPTIONS = "digest_reel."
LOG = logging.getLogger(__name__)


def folder(key):
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("Mã video không hợp lệ")
    return settings.outputs_dir / "digest_video" / key


def enqueue(db, target, digest, options):
    ids = digest["ids"][: options["count"]]
    if not ids:
        raise ValueError("Bản tin chưa có sự kiện phù hợp")
    blocks = re.split(r"\n\nNguồn nội bộ: [^\n]*(?:\n\n|$)", digest["text"])
    blocks[0] = blocks[0].split("\n\n", 1)[-1]
    lines = [b.split("\n\n")[0].strip() for b in blocks[: len(ids)]]
    if len(lines) != len(ids) or not all(lines):
        raise ValueError("Không tách được tiêu đề bản tin")
    # Keep headline and extra sentences separate so a resumed job can reuse every voice clip.
    parts = []
    for idx, line in enumerate(lines):
        lead = (
            "Mời quý vị theo dõi bản tin. "
            if idx == 0
            else ("Cuối cùng, " if idx == len(lines) - 1 else "Tiếp theo, ")
        )
        parts.append([idx, lead + line])
        if options.get("extended", True):
            body = blocks[idx].partition("\n\n")[2]
            for sentence in re.split(r"(?<=[.!?])\s+", body):
                sentence = " ".join(sentence.split())
                if (
                    45 <= len(sentence) <= 200
                    and sentence.endswith((".", "!", "?"))
                    and not sentence.startswith(("http", "<"))
                    and n.norm(sentence) != n.norm(line)
                ):
                    parts.append([idx, sentence])
                    break
    from app.models import RawPost,SourceChannel
    sources={str(pid):name for pid,name in db.query(RawPost.id,SourceChannel.title).join(SourceChannel,SourceChannel.id==RawPost.source_id).filter(RawPost.id.in_(ids)) if name}
    payload = dict(
        target=target,
        ids=ids,
        lines=lines,
        parts=parts,
        aspect=options["aspect"],
        voice=options["voice"],
        created=digest["created"],
    )
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
    payload["sources"]=sources
    if not n.read(db, PREFIX + key):
        n.save(
            db, PREFIX + key, dict(payload, key=key, state="queued", note="Đang chờ")
        )
    return key


def render(job, progress):
    from app.services.voice_studio import _synthesize_vieneu_blocking

    root = folder(job["key"])
    root.mkdir(parents=True, exist_ok=True)
    aspect = job["aspect"]
    scenes, cues = [], []
    audio = root / "voice.wav"
    samples = 0
    with wave.open(str(audio), "wb") as out:
        out.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        for i, (idx, title) in enumerate(
            job.get("parts", list(enumerate(job["lines"]))), 1
        ):
            progress(f"Tin {idx + 1}/{len(job['lines'])} · Đọc tiêu đề và tạo thẻ tin")
            clip = root / f"{i}.wav"
            if not clip.exists():
                tmp = root / f"{i}.part.wav"
                if not _synthesize_vieneu_blocking(title, job["voice"], None, tmp):
                    raise RuntimeError("VieNeu chưa tạo được âm thanh")
                tmp.replace(clip)
            try:
                with wave.open(str(clip), "rb") as part:
                    frames = part.readframes(part.getnframes())
                    if (
                        part.getparams()[:3] != (1, 2, 24000)
                        or not frames
                        or len(frames) != 2 * part.getnframes()
                    ):
                        raise ValueError("Tệp giọng đọc không hợp lệ")
            except (wave.Error, EOFError, ValueError):
                clip.unlink(missing_ok=True)
                raise
            start = samples / 24000
            out.writeframes(frames)
            samples += len(frames) // 2
            end = samples / 24000
            image = root / f"{i}.png"
            from app.services.bulletin_card import draw_card
            draw_card(job,idx,image)
            scenes.append(dict(start=start, end=end, path=str(image)))
            words = title.split()
            # Proportional cues keep long sentences readable without covering the full frame.
            for j in range(0, len(words), 12):
                a = start + (end - start) * j / len(words)
                b = start + (end - start) * min(len(words), j + 12) / len(words)
                cues.append(dict(start=a, end=b, text=" ".join(words[j : j + 12])))
    srt = "\n\n".join(
        f"{i}\n{_stamp(c['start'])} --> {_stamp(c['end'])}\n{c['text']}"
        for i, c in enumerate(cues, 1)
    )
    progress("Ghép hình, giọng đọc và phụ đề")
    video = root / "digest.mp4"
    if not video.exists():
        temp = root / "render.mp4"
        render_simple_video(
            dict(
                voice_audio_path=str(audio),
                voice_duration=samples / 24000,
                aspect_ratio=aspect,
                subtitle_cues=cues,
                timeline_images=scenes,
                subtitles_srt=srt,
            ),
            temp,
        )
        temp.with_suffix(".srt").replace(video.with_suffix(".srt"))
        temp.replace(video)
    progress("Kiểm tra video")
    try:
        return inspect_video(video, FRAME_SIZES[aspect], cues)
    except (RuntimeError, ValueError):
        video.unlink(missing_ok=True)
        raise


def schedule(db):
    # Only consume scheduled text digests created after explicit opt-in.
    local = n.utc() + timedelta(hours=7)
    for key, value in (
        db.query(AppSetting.key, AppSetting.value)
        .filter(AppSetting.key.like("newsroom." + OPTIONS + "%"))
        .all()
    ):
        options = json.loads(value)
        if not options.get("enabled"):
            continue
        target = int(key.rsplit(".", 1)[1])
        if (
            target
            and not db.query(PublishTarget.id)
            .filter_by(id=target, is_active=True)
            .first()
        ):
            continue
        for slot in n.profile(db, target).get("slots", []):
            for day in (local, local - timedelta(days=1)):
                digest = n.read(db, f"digest.{target}.{day:%Y%m%d}.{slot}")
                if (
                    digest.get("ids")
                    and digest["created"] >= options["since"]
                    and digest["created"] >= (n.utc() - timedelta(hours=24)).isoformat()
                ):
                    enqueue(db, target, digest, options)


def tick():
    from app.database import SessionLocal

    with SessionLocal() as db:
        try:
            schedule(db)
        except Exception:
            db.rollback()
            LOG.exception("Không lập được lịch bản tin, vẫn xử lý hàng đợi")
        rows = (
            db.query(AppSetting.key, AppSetting.value)
            .filter(AppSetting.key.like("newsroom." + PREFIX + "%"),
                     AppSetting.value.contains('"state": "queued"') | AppSetting.value.contains('"state": "running"'))
            .order_by(AppSetting.created_at)
            .all()
        )
        for name, raw in rows:
            job = json.loads(raw)
            if job["state"] == "running":
                try:
                    if psutil.Process(job["pid"]).create_time() == job["birth"]:
                        continue
                except psutil.NoSuchProcess:
                    pass
            elif job["state"] != "queued":
                continue
            proc = psutil.Process()
            job.update(state="running", pid=proc.pid, birth=proc.create_time())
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

            def progress(note):
                job["note"] = note
                n.save(db, PREFIX + job["key"], job)

            try:
                job["quality"] = render(job, progress)
                job.update(state="done", note="Bản nháp sẵn sàng duyệt")
            except Exception as exc:
                db.rollback()
                LOG.exception("Lỗi dựng bản tin %s", job["key"])
                job.update(state="failed", note=str(exc)[:300])
            n.save(db, PREFIX + job["key"], job)
            return True
    return False


async def worker():
    from app.services.tasks import run_blocking

    while True:
        try:
            if await run_blocking(tick):
                continue
        except Exception:
            LOG.exception("Lỗi hàng đợi video bản tin")
        await asyncio.sleep(15)
