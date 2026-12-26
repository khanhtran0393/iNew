import os
import re
import json
import socket
import asyncio
import shutil
import ipaddress
import logging
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse

import httpx
from PIL import Image

from app.config import resolve_media_path, settings
from app.services.proc import FFPROBE_BIN, run_process_async

logger = logging.getLogger("ak_news.media_fetcher")

MAX_IMAGE_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_MEDIA_DOWNLOAD_SIZE_MB = getattr(settings, "MAX_MEDIA_DOWNLOAD_SIZE_MB", 2048)
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".ts", ".flv"}
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}
VIDEO_HEADERS = {
    "User-Agent": BROWSER_HEADERS["User-Agent"],
    "Accept": "video/*,*/*;q=0.8",
    "Accept-Language": BROWSER_HEADERS["Accept-Language"],
}


def _is_non_public_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def is_public_http_url(url: str) -> bool:
    """Validate that URL is public HTTP/HTTPS to prevent SSRF vulnerabilities."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        hostname = hostname.lower().rstrip(".")
        if not hostname:
            return False
        if (
            hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
            or hostname.endswith((".localhost", ".local", ".internal"))
        ):
            return False
        try:
            ip = ipaddress.ip_address(hostname)
            if _is_non_public_ip(ip):
                return False
            return True
        except ValueError:
            pass  # Hostname is a domain name, proceed

        # Check DNS resolution if available; ignore gaierror so offline/mocked hostnames still pass
        try:
            infos = socket.getaddrinfo(hostname, None)
            for info in infos:
                sockaddr = info[4]
                if not sockaddr:
                    continue
                addr_str = str(sockaddr[0]).split("%", 1)[0]
                try:
                    resolved_ip = ipaddress.ip_address(addr_str)
                except ValueError:
                    continue
                if _is_non_public_ip(resolved_ip):
                    return False
        except socket.gaierror:
            pass
        return True
    except Exception:
        return False


MAX_REDIRECTS = 5


async def download_image_to_disk(
    url: str,
    target_path: Path,
    client: Optional[httpx.AsyncClient] = None,
    max_bytes: int = MAX_IMAGE_BYTES
) -> bool:
    if not is_public_http_url(url):
        logger.warning(f"Blocked non-public media URL: {url}")
        return False

    target_path = Path(target_path)
    part_path = target_path.with_suffix(target_path.suffix + ".part")
    target_path.parent.mkdir(parents=True, exist_ok=True)

    owns_client = False
    if client is None:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=False, headers=BROWSER_HEADERS)
        owns_client = True

    try:
        current_url = url
        downloaded_ok = False
        for _ in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url, follow_redirects=False) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        logger.warning(f"Redirect without Location header from {current_url}")
                        return False
                    next_url = str(resp.url.join(loc))
                    if not is_public_http_url(next_url):
                        logger.warning(f"Blocked redirect to non-public media URL: {next_url}")
                        return False
                    current_url = next_url
                    continue
                if resp.status_code != 200:
                    logger.warning(f"Could not download image from {current_url}: HTTP {resp.status_code}")
                    return False

                total = 0
                with open(part_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=16384):
                        total += len(chunk)
                        if total > max_bytes:
                            logger.warning(f"Image too large (> {max_bytes} bytes): {current_url}")
                            part_path.unlink(missing_ok=True)
                            return False
                        f.write(chunk)
                downloaded_ok = True
                break

        if not downloaded_ok:
            logger.warning(f"Too many redirects downloading image: {url}")
            part_path.unlink(missing_ok=True)
            return False

        # Verify image integrity via PIL
        try:
            with Image.open(part_path) as img:
                img.verify()
        except Exception as e:
            logger.warning(f"Image integrity verification failed for {current_url}: {e}")
            part_path.unlink(missing_ok=True)
            return False

        if part_path.exists():
            part_path.replace(target_path)
            return True
        return False
    except Exception as e:
        logger.error(f"Download failed for {url}: {e}")
        part_path.unlink(missing_ok=True)
        return False
    finally:
        if owns_client:
            await client.aclose()


def download_video_yt_dlp(url: str, output_template: str) -> Optional[str]:
    """Extract standalone video using yt-dlp if installed/available."""
    if not is_public_http_url(url):
        return None
    try:
        import yt_dlp
        ydl_opts = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": MAX_MEDIA_DOWNLOAD_SIZE_MB * 1024 * 1024,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return ydl.prepare_filename(info)
    except Exception as e:
        logger.warning(f"yt-dlp could not extract standalone video from {url}: {e}")
        return None


def _looks_like_video_bytes(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 12:
            return False
        with open(path, "rb") as f:
            hdr = f.read(256)
        stripped = hdr.lstrip()[:16].lower()
        if stripped.startswith((b"<html", b"<!doc", b"<?xml", b"{")):
            return False
        # ISO BMFF (MP4 / MOV / M4V)
        if len(hdr) >= 8 and hdr[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
            return True
        # EBML (WebM / MKV)
        if hdr.startswith(b"\x1a\x45\xdf\xa3"):
            return True
        # AVI (RIFF....AVI )
        if hdr[:4] == b"RIFF" and len(hdr) >= 12 and hdr[8:12] == b"AVI ":
            return True
        # FLV
        if hdr.startswith(b"FLV\x01"):
            return True
        # MPEG-TS sync byte
        if len(hdr) >= 189 and hdr[0] == 0x47 and hdr[188] == 0x47:
            return True
        return False
    except Exception:
        return False


async def verify_video_integrity(path: Path) -> bool:
    if not _looks_like_video_bytes(path):
        # Allow ffprobe to validate non-standard containers only if not HTML/JSON
        try:
            with open(path, "rb") as f:
                head = f.read(64).lstrip().lower()
            if not path.is_file() or path.stat().st_size == 0 or head.startswith((b"<html", b"<!doc", b"{")):
                return False
        except Exception:
            return False

    try:
        rc, stdout, _ = await run_process_async(
            [
                FFPROBE_BIN,
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type",
                "-of", "json",
                str(path),
            ],
            timeout=20.0,
        )
        if rc == 0 and stdout.strip():
            data = json.loads(stdout)
            streams = data.get("streams") or []
            if any(s.get("codec_type") in ("video", "audio") for s in streams):
                return True
        return False
    except RuntimeError:
        # FFprobe binary not available: rely on container magic bytes
        return _looks_like_video_bytes(path)
    except Exception:
        return False


async def download_video_to_disk(
    url: str,
    target_path: Path,
    client: Optional[httpx.AsyncClient] = None,
    max_bytes: Optional[int] = None,
) -> bool:
    if not is_public_http_url(url):
        logger.warning(f"Blocked non-public video URL: {url}")
        return False

    target_path = Path(target_path)
    part_path = target_path.with_suffix(target_path.suffix + ".part")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    limit_bytes = max_bytes or (MAX_MEDIA_DOWNLOAD_SIZE_MB * 1024 * 1024)

    owns_client = False
    if client is None:
        client = httpx.AsyncClient(timeout=60.0, follow_redirects=False, headers=VIDEO_HEADERS)
        owns_client = True

    try:
        current_url = url
        need_ytdlp = False
        handled_response = False
        for _ in range(MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url, follow_redirects=False) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        logger.warning(f"Redirect without Location header from {current_url}")
                        return False
                    next_url = str(resp.url.join(loc))
                    if not is_public_http_url(next_url):
                        logger.warning(f"Blocked redirect to non-public video URL: {next_url}")
                        return False
                    current_url = next_url
                    continue
                handled_response = True
                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.status_code != 200:
                    logger.warning(f"Direct video HTTP {resp.status_code} for {current_url}; trying yt-dlp fallback")
                    need_ytdlp = True
                elif "text/html" in ctype or "application/xhtml" in ctype:
                    need_ytdlp = True
                else:
                    total = 0
                    with open(part_path, "wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            total += len(chunk)
                            if total > limit_bytes:
                                logger.warning(f"Video too large (> {limit_bytes} bytes): {current_url}")
                                part_path.unlink(missing_ok=True)
                                return False
                            f.write(chunk)
                break

        if not handled_response:
            logger.warning(f"Too many redirects downloading video: {url}")
            part_path.unlink(missing_ok=True)
            return False

        if not need_ytdlp and part_path.exists():
            if await verify_video_integrity(part_path):
                part_path.replace(target_path)
                return True
            part_path.unlink(missing_ok=True)
            need_ytdlp = True

        if need_ytdlp:
            out_tmpl = str(target_path.with_suffix(".%(ext)s"))
            yt_path_str = await asyncio.to_thread(download_video_yt_dlp, current_url, out_tmpl)
            if yt_path_str:
                yt_path = Path(yt_path_str)
                if yt_path.exists() and await verify_video_integrity(yt_path):
                    if yt_path.resolve() != target_path.resolve():
                        shutil.move(str(yt_path), str(target_path))
                    return True
                yt_path.unlink(missing_ok=True)

        return False
    except Exception as e:
        logger.error(f"Video download failed for {url}: {e}")
        part_path.unlink(missing_ok=True)
        return False
    finally:
        if owns_client:
            await client.aclose()


def _is_video_target(url: str, target_path: Path, media_type: Optional[str] = None) -> bool:
    if media_type and media_type.lower().strip() == "video":
        return True
    if target_path.suffix.lower() in VIDEO_EXTENSIONS:
        return True
    url_path = urlparse(url.strip()).path.lower()
    return any(url_path.endswith(ext) for ext in VIDEO_EXTENSIONS)


async def download_media_file(
    url: str,
    target_path: str,
    client: Optional[httpx.AsyncClient] = None,
    media_type: Optional[str] = None,
) -> bool:
    """Download a remote media URL directly to a specified local path."""
    tgt = Path(target_path)
    if _is_video_target(url, tgt, media_type=media_type):
        return await download_video_to_disk(url, tgt, client=client)
    return await download_image_to_disk(url, tgt, client=client)


async def download_media_for_post(post_id: int) -> bool:
    """Download all remote media items associated with a given post."""
    from app.database import SessionLocal
    from app.models import RawPost, MediaItem
    from app.services.media_storage import prepare_media_target_path, file_sha256

    db = SessionLocal()
    try:
        post = db.query(RawPost).filter_by(id=post_id).first()
        if not post:
            return False

        updated = False
        for idx, item in enumerate(post.media_items):
            fp = (item.file_path or "").strip()
            file_is_remote = fp.lower().startswith(("http://", "https://"))
            local_path = None if file_is_remote else resolve_media_path(fp, media_only=True)
            if local_path is not None and local_path.is_file():
                continue

            remote_url = fp if file_is_remote else (item.remote_url or "").strip()
            if remote_url.lower().startswith(("http://", "https://")):
                if not item.remote_url:
                    item.remote_url = remote_url
                ext = ".mp4" if item.media_type == "video" else ".jpg"
                tgt_path = prepare_media_target_path(post_id, f"media_{idx}{ext}")
                ok = await download_media_file(remote_url, str(tgt_path), media_type=item.media_type)
                if ok and tgt_path.exists():
                    item.file_path = str(tgt_path)
                    item.file_size_bytes = tgt_path.stat().st_size
                    item.file_sha256 = file_sha256(tgt_path)
                    updated = True

        if updated:
            db.commit()
        return updated
    except Exception as e:
        logger.error(f"download_media_for_post failed for #{post_id}: {e}")
        return False
    finally:
        db.close()
