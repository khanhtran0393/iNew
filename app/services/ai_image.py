import os
import asyncio
import hashlib
import re
import json
import base64
import logging
import tempfile
import threading
from typing import Dict, List, Optional, Tuple, Any
from pathlib import Path
import httpx
import urllib.parse

from app.config import settings
from app.services.news_budget import BudgetExceeded, charge_media
from app.services.ai_key_router import resolve_candidates, record_key_usage
from app.services.llm_providers import GEMINI_ROOT, LLMError, http_client
from app.services.security_crypto import decrypt_secret

logger = logging.getLogger("ak_news.ai_image")

TASK = "image_gen"
IMAGE_PROVIDERS = ("flow", "kira", "xkiro", "gemini", "openai", "pollinations", "openrouter", "custom")
DEFAULT_MODELS = {
    "flow": ["GEM_PIX_2", "NARWHAL"],
    "kira": ["hy-image-v3.5-free", "kira-3.0-image", "gemini-3-pro-image-preview"],
    "xkiro": ["sensenova/sensenova-u1.5-lite", "openai/gpt-image-2.5"],
    "gemini": ["gemini-nano-banana-2.1", "gemini-3.1-flash-lite-image", "gemini-3.1-flash-image"],
    "openai": ["dall-e-3", "gpt-image-2", "gpt-image-1.5", "gpt-image-1-mini"],
    "pollinations": ["black-forest-labs/FLUX.1-schnell", "black-forest-labs/FLUX.1-dev"],
    "openrouter": ["openai/dall-e-3", "black-forest-labs/flux-1-schnell"],
    "custom": ["dall-e-3", "default"]
}
GEMINI_API_REVISION = "2026-05-20"
ASPECTS = ("9:16", "16:9", "1:1", "4:5", "3:4", "4:3", "21:9", "9:16_4k", "16:9_4k", "1:1_2k")
TIMEOUT_S = 60
_IMAGE_SLOTS = threading.BoundedSemaphore(2)
PROMPT_SUFFIX = "\n\nYêu cầu: ảnh minh hoạ cho bản tin video, không chứa chữ, không logo, không watermark, không vẽ khuôn mặt nhận ra được của người thật."


class ImageAIError(Exception):
    pass


class ImageJobError(ImageAIError):
    """An accepted provider job must not trigger another provider or model."""


class ImageJobPendingError(ImageJobError):
    """Keep the receipt so retry can resume polling or image download."""


class ImageJobTerminalError(ImageJobError):
    """The provider finished with a failed or blocked result."""


def is_image_model(name: str) -> bool:
    name_l = name.lower()
    return any(k in name_l for k in ("image", "imagen", "banana", "dall-e", "flux"))


def _refusal(text: str) -> bool:
    t = text.upper()
    return any(p in t for p in ("IMAGE_SAFETY", "PROHIBITED_CONTENT", "SAFETY", "BLOCKED", "CONTENT_POLICY"))


def validate_image_bytes(data: bytes) -> bool:
    """Validate image magic bytes (PNG, JPEG, WebP) and reject HTML/JSON or truncated data."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 100:
        return False
    # Reject common HTML / JSON error signatures
    prefix = bytes(data[:64]).lstrip()
    if prefix.startswith(b"<!DOCTYPE") or prefix.startswith(b"<html") or prefix.startswith(b"<HTML"):
        return False
    if prefix.startswith(b'{"error"') or prefix.startswith(b'{"message"') or prefix.startswith(b'{"code"'):
        return False
    # PNG: \x89PNG\r\n\x1a\n
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    # JPEG: \xff\xd8\xff
    if data.startswith(b"\xff\xd8\xff"):
        return True
    # WebP: RIFF....WEBP
    if data.startswith(b"RIFF") and b"WEBP" in data[8:16]:
        return True
    return False


async def _gemini(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str) -> bytes:
    root = GEMINI_ROOT.rstrip("/")
    if not root.endswith("/v1beta"):
        root = f"{root}/v1beta"
    url = f"{root}/models/{model}:generateContent?key={api_key}"
    headers = {
        "x-goog-api-key": api_key,
        "Api-Revision": GEMINI_API_REVISION
    }
    g_aspect = aspect.replace("_4k", "").replace("_2k", "")
    if g_aspect not in ("9:16", "16:9", "1:1", "4:5", "3:4", "4:3"):
        g_aspect = "9:16"
    body = {
        "contents": [{"parts": [{"text": prompt + PROMPT_SUFFIX}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": g_aspect}
        }
    }
    await charge_media("image", url)
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if _refusal(resp.text):
            raise ImageAIError("AI từ chối vẽ ảnh này (bộ lọc an toàn của Google). Hãy đổi mô tả.")
        raise LLMError(f"Gemini error {resp.status_code}: {resp.text}")

    data = resp.json()
    # Find inline image data
    candidates = data.get("candidates", [])
    for c in candidates:
        parts = c.get("content", {}).get("parts", [])
        for p in parts:
            inline = p.get("inlineData") or p.get("inline_data")
            if inline and inline.get("data"):
                raw_bytes = base64.b64decode(inline["data"])
                if validate_image_bytes(raw_bytes):
                    return raw_bytes
                raise ImageAIError("Dữ liệu ảnh trả về từ Gemini không hợp lệ.")
    raise LLMError("Gemini không trả về ảnh.")


def _image_job_fingerprint(api_key: str, root: str, body: dict) -> str:
    request = {"base_url": root, "model": body["model"], "prompt": body["prompt"],
               "size": body["size"], "account": hashlib.sha256(api_key.encode("utf-8")).hexdigest()}
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _save_image_job(path: Optional[Path], fingerprint: str, job_id: str, status: str) -> None:
    if path is None:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Persist the accepted job before the first wait. Retrying must poll it,
    # including after a timeout, cancellation, download error or app restart.
    payload = {"version": 1, "request_fingerprint": fingerprint, "job_id": job_id, "status": status}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def _openai_image_bytes(client: httpx.AsyncClient, data: dict) -> bytes:
    items = data.get("data", [])
    if items:
        if items[0].get("b64_json"):
            return base64.b64decode(items[0]["b64_json"])
        if items[0].get("url"):
            img_resp = await client.get(items[0]["url"], timeout=TIMEOUT_S)
            if img_resp.status_code == 200:
                return img_resp.content
            raise LLMError(f"Không tải được ảnh đã tạo: HTTP {img_resp.status_code}")
    raise LLMError("OpenAI không trả về ảnh.")


async def _xkiro_image_job(client: httpx.AsyncClient, api_key: str, root: str,
                           headers: dict, body: dict, job_path: Optional[Path], context: dict) -> dict:
    fingerprint = _image_job_fingerprint(api_key, root, body)
    job_id = None
    if job_path is not None and Path(job_path).exists():
        try:
            cached = json.loads(Path(job_path).read_text(encoding="utf-8"))
            if not isinstance(cached, dict):
                raise ValueError("trạng thái không phải đối tượng")
            if cached.get("request_fingerprint") == fingerprint and cached.get("status") != "failed":
                job_id = cached.get("job_id")
                if not isinstance(job_id, str) or not job_id.strip():
                    raise ValueError("thiếu mã tác vụ")
        except (OSError, ValueError, TypeError) as exc:
            raise ImageAIError("Không đọc được trạng thái tác vụ ảnh XKiro đã lưu; giữ đầu ra để kiểm tra trước khi tạo lại") from exc
    if job_id:
        context["job_id"] = job_id
        logger.info("Resuming XKiro image job %s", job_id)
    else:
        await charge_media("image", root)
        response = await client.post(f"{root}/images/generations", headers=headers, json=body, timeout=TIMEOUT_S)
        if response.status_code not in (200, 202):
            if _refusal(response.text):
                raise ImageAIError("XKiro từ chối vẽ ảnh này theo bộ lọc nội dung; hãy kiểm tra mô tả.")
            raise LLMError(f"XKiro error {response.status_code}: {response.text}")
        data = response.json()
        # Some compatible deployments can still return a completed image inline.
        if data.get("data") and not data.get("id"):
            return data
        job_id = data.get("id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ImageAIError("XKiro nhận yêu cầu nhưng không trả mã tác vụ ảnh")
        context["job_id"] = job_id
        _save_image_job(job_path, fingerprint, job_id, str(data.get("status") or "processing"))
        logger.info("Accepted XKiro image job %s", job_id)

    job_url = f"{root}/images/generations/{urllib.parse.quote(job_id, safe='')}"
    wait_seconds = 2.0
    while True:
        await asyncio.sleep(wait_seconds)
        response = await client.get(job_url, headers=headers, timeout=TIMEOUT_S)
        if response.status_code != 200:
            raise ImageJobPendingError(f"XKiro job {job_id}: HTTP {response.status_code}; tác vụ đã được giữ để Thử lại")
        data = response.json()
        status = str(data.get("status") or "").lower()
        _save_image_job(job_path, fingerprint, job_id, status)
        if status == "succeeded":
            return data
        if status in ("failed", "blocked"):
            error = data.get("error") or {}
            message = str(error.get("message") or status) if isinstance(error, dict) else str(error)
            code = str(error.get("code") or status) if isinstance(error, dict) else status
            raise ImageJobTerminalError(f"XKiro job {job_id}: {status} ({code}): {message}")
        if status not in ("processing", "pending", "queued"):
            raise ImageJobPendingError(f"XKiro job {job_id}: trạng thái không hợp lệ {status!r}; giữ tác vụ để kiểm tra")
        wait_seconds = min(10.0, wait_seconds * 1.5)


async def _openai(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str,
                  base_url: str = "", response_format: str = "b64_json", *,
                  async_job: bool = False, job_path: Optional[Path] = None) -> bytes:
    root = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{root}/images/generations"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    size_map = {
        "9:16": "1024x1536",
        "16:9": "1536x1024",
        "1:1": "1024x1024",
        "4:5": "1024x1280",
        "3:4": "768x1024",
        "4:3": "1024x768",
        "21:9": "1792x768",
        "9:16_4k": "1024x1536",
        "16:9_4k": "1536x1024",
        "1:1_2k": "1024x1024"
    }
    size = size_map.get(aspect, "1024x1024")
    body = {
        "model": model,
        "prompt": prompt + PROMPT_SUFFIX,
        "size": size,
        "n": 1,
        "response_format": response_format
    }
    if async_job:
        context = {}
        try:
            # The budget includes submission, backoff, polling and image download.
            async with asyncio.timeout(300):
                data = await _xkiro_image_job(client, api_key, root, headers, body, job_path, context)
                return await _openai_image_bytes(client, data)
        except (ImageJobError, BudgetExceeded):
            raise
        except TimeoutError as exc:
            if context.get("job_id"):
                raise ImageJobPendingError(f"XKiro job {context['job_id']}: hết thời gian chờ ảnh sau 300 giây; mã tác vụ đã giữ để Thử lại mà không tạo lại") from exc
            raise
        except Exception as exc:
            if context.get("job_id"):
                raise ImageJobPendingError(f"XKiro job {context['job_id']}: kết nối hoặc tải ảnh gián đoạn ({type(exc).__name__}); tác vụ đã giữ để Thử lại mà không tạo lại") from exc
            raise
    await charge_media("image", url)
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if _refusal(resp.text):
            raise ImageAIError("AI từ chối vẽ ảnh này (bộ lọc an toàn của OpenAI). Hãy đổi mô tả.")
        raise LLMError(f"OpenAI error {resp.status_code}: {resp.text}")

    return await _openai_image_bytes(client, resp.json())


async def _pollinations(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str, base_url: str = "") -> bytes:
    dims = {
        "16:9": (1280, 720),
        "9:16": (720, 1280),
        "1:1": (1024, 1024),
        "4:5": (819, 1024),
        "3:4": (768, 1024),
        "4:3": (1024, 768),
        "21:9": (1792, 768),
        "9:16_4k": (1080, 1920),
        "16:9_4k": (1920, 1080),
        "1:1_2k": (1536, 1536)
    }
    w, h = dims.get(aspect, (1280, 720))
    w = min(w, 2048)
    h = min(h, 2048)

    if api_key and api_key != "free":
        url = f"{base_url or 'https://api.pollinations.ai/v1'}/images/generations"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}"
        }
        aspect_map = {
            "9:16": "9:16",
            "16:9": "16:9",
            "1:1": "1:1",
            "4:5": "4:5",
            "3:4": "3:4",
            "4:3": "4:3"
        }
        payload = {
            "prompt": prompt + PROMPT_SUFFIX,
            "model": model,
            "aspect_ratio": aspect_map.get(aspect, "9:16"),
            "width": w,
            "height": h,
            "n": 1,
            "response_format": "b64_json"
        }
        try:
            await charge_media("image", url)
            resp = await client.post(url, headers=headers, json=payload, timeout=TIMEOUT_S)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("data", [])
                if items and items[0].get("b64_json"):
                    raw_bytes = base64.b64decode(items[0]["b64_json"])
                    if validate_image_bytes(raw_bytes):
                        return raw_bytes
        except BudgetExceeded:
            raise
        except Exception as e:
            logger.debug(f"Pollinations REST API failed: {e}, trying direct free endpoint...")

    # Free direct image endpoint without key
    import urllib.parse
    encoded = urllib.parse.quote(prompt.strip()[:350])
    direct_url = f"https://image.pollinations.ai/prompt/{encoded}?width={w}&height={h}&nologo=true"
    await charge_media("image", direct_url)
    resp = await client.get(direct_url, timeout=TIMEOUT_S)
    if resp.status_code == 200 and validate_image_bytes(resp.content):
        return resp.content
    raise LLMError(f"Pollinations error {resp.status_code}: Không tải được ảnh hợp lệ.")


async def generate_standard(
    prompt: str,
    aspect: str = "9:16",
    topic_id: Optional[int] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    strict: bool = False,
    job_path: Optional[Path] = None,
) -> bytes:
    """Standard image generation across configured providers (Kira, xKiro, Gemini, OpenAI, Pollinations)."""
    target_engine = (engine or "").lower().strip()

    flow_cfg = {}
    try:
        from app.services.flow_service import get_flow_config
        flow_cfg = get_flow_config()
    except Exception:
        flow_cfg = {}

    candidates = []

    if target_engine == "kira":
        kira_key = (
            flow_cfg.get("kira_api_key")
            or os.environ.get("KIRA_API_KEY")
            or getattr(settings, "KIRA_API_KEY", "")
        )
        if not kira_key:
            db_cands = resolve_candidates(TASK, topic_id=topic_id)
            for c in db_cands:
                if c.get("provider") == "kira" and c.get("api_key"):
                    kira_key = c.get("api_key")
                    break
        if not kira_key:
            logger.warning("Chưa có API Key cho Kira AI (kiraai.vn). Tự động fallback sang các engine khả dụng khác.")
        else:
            candidates.append({
                "key_id": 0,
                "provider": "kira",
                "api_key": kira_key,
                "models": [model] if model else DEFAULT_MODELS["kira"],
                "base_url": "https://api.kiraai.vn/v1"
            })

    elif target_engine == "xkiro":
        xkiro_key = (
            flow_cfg.get("xkiro_api_key")
            or os.environ.get("XKIRO_API_KEY")
            or getattr(settings, "XKIRO_API_KEY", "")
        )
        # Preserve the connection's URL, model, priority and usage identity.
        # Copying only its secret silently sent custom connections to another host.
        if not xkiro_key:
            for candidate in resolve_candidates(TASK, topic_id=topic_id):
                provider_name = str(candidate.get("provider") or "").strip().lower()
                candidate_host = urllib.parse.urlsplit(str(candidate.get("base_url") or "")).hostname or ""
                is_xkiro_endpoint = (candidate_host == "xkiro.com" or candidate_host.endswith(".xkiro.com"))
                if candidate.get("api_key") and (provider_name == "xkiro" or
                                                      (provider_name == "custom" and is_xkiro_endpoint)):
                    configured = dict(candidate)
                    configured["provider"] = "xkiro"
                    if model:
                        configured["models"] = [model]
                    candidates.append(configured)
        if not xkiro_key and not candidates:
            logger.warning("Chưa có API Key cho xKiro (api.xkiro.com). Tự động fallback sang các engine khả dụng khác.")
        elif xkiro_key:
            candidates.append({
                "key_id": 0,
                "provider": "xkiro",
                "api_key": xkiro_key,
                "models": [model] if model else DEFAULT_MODELS["xkiro"],
                "base_url": flow_cfg.get("xkiro_base_url") or "https://api.xkiro.com/v1"
            })

    elif target_engine == "pollinations":
        candidates.append({
            "key_id": 0,
            "provider": "pollinations",
            "api_key": settings.POLLINATIONS_API_KEY or "free",
            "models": [model] if model else DEFAULT_MODELS["pollinations"],
            "base_url": "https://api.pollinations.ai/v1"
        })

    elif target_engine in ("gemini", "openai", "openrouter", "custom"):
        db_cands = resolve_candidates(TASK, topic_id=topic_id)
        matching = [c for c in db_cands if c.get("provider") == target_engine]
        if matching:
            for c in matching:
                cand_copy = dict(c)
                if model:
                    cand_copy["models"] = [model]
                candidates.append(cand_copy)
        else:
            if target_engine == "gemini" and settings.GEMINI_API_KEY:
                candidates.append({
                    "key_id": 0,
                    "provider": "gemini",
                    "api_key": settings.GEMINI_API_KEY,
                    "models": [model] if model else DEFAULT_MODELS["gemini"],
                    "base_url": ""
                })
            elif target_engine == "openai" and settings.OPENAI_API_KEY:
                candidates.append({
                    "key_id": 0,
                    "provider": "openai",
                    "api_key": settings.OPENAI_API_KEY,
                    "models": [model] if model else DEFAULT_MODELS["openai"],
                    "base_url": ""
                })
            elif target_engine in ("openrouter", "custom"):
                candidates.append({
                    "key_id": 0,
                    "provider": target_engine,
                    "api_key": settings.OPENAI_API_KEY or "default",
                    "models": [model] if model else DEFAULT_MODELS.get(target_engine, ["default"]),
                    "base_url": "https://openrouter.ai/api/v1" if target_engine == "openrouter" else ""
                })

    if not candidates and not target_engine:
        candidates = resolve_candidates(TASK, topic_id=topic_id)
        if not candidates:
            # Fallback to general AI keys
            if settings.GEMINI_API_KEY:
                candidates.append({
                    "key_id": 0,
                    "provider": "gemini",
                    "api_key": settings.GEMINI_API_KEY,
                    "models": [model] if model else DEFAULT_MODELS["gemini"],
                    "base_url": ""
                })
            elif settings.OPENAI_API_KEY:
                candidates.append({
                    "key_id": 0,
                    "provider": "openai",
                    "api_key": settings.OPENAI_API_KEY,
                    "models": [model] if model else DEFAULT_MODELS["openai"],
                    "base_url": ""
                })
            # Always include Pollinations as free resilient fallback
            candidates.append({
                "key_id": 0,
                "provider": "pollinations",
                "api_key": settings.POLLINATIONS_API_KEY or "free",
                "models": [model] if model else DEFAULT_MODELS["pollinations"],
                "base_url": "https://api.pollinations.ai/v1"
            })

    # Ensure resilient fallback chain: always include Pollinations as free resilient fallback
    if not strict and not any(c.get("provider") == "pollinations" for c in candidates):
        candidates.append({
            "key_id": 0,
            "provider": "pollinations",
            "api_key": settings.POLLINATIONS_API_KEY or "free",
            "models": [model] if model else DEFAULT_MODELS["pollinations"],
            "base_url": "https://api.pollinations.ai/v1"
        })

    if not candidates:
        raise ImageAIError("Chưa có tài khoản hoặc nhà cung cấp tạo ảnh khả dụng.")

    errors = []
    async with http_client() as client:
        for cand in candidates:
            provider = cand.get("provider", "gemini")
            api_key = cand.get("api_key", "")
            base_url = cand.get("base_url", "")
            key_id = cand.get("key_id", 0)
            models = cand.get("models") or DEFAULT_MODELS.get(provider, [])
            if model and not cand.get("models"):
                models = [model]

            for m in models:
                try:
                    logger.info(f"Image model {m} on key #{key_id} (provider={provider})")
                    if provider == "gemini":
                        data = await _gemini(client, api_key, m, prompt, aspect)
                    elif provider in ("openai", "openrouter", "custom", "kira", "xkiro"):
                        b_url = base_url
                        if provider == "kira" and not b_url:
                            b_url = "https://api.kiraai.vn/v1"
                        elif provider == "xkiro" and not b_url:
                            b_url = "https://api.xkiro.com/v1"
                        elif provider == "openrouter" and not b_url:
                            b_url = "https://openrouter.ai/api/v1"
                        if provider == "xkiro":
                            data = await _openai(client, api_key, m, prompt, aspect, b_url,
                                response_format="url", async_job=True,
                                **({"job_path": job_path} if job_path is not None else {}))
                        else:
                            data = await _openai(client, api_key, m, prompt, aspect, b_url)
                    elif provider == "pollinations":
                        data = await _pollinations(client, api_key, m, prompt, aspect, base_url)
                    else:
                        continue
                    if validate_image_bytes(data):
                        record_key_usage(key_id, success=True)
                        return data
                    if provider == "xkiro":
                        raise ImageJobPendingError("XKiro đã nhận tác vụ nhưng tệp tải về chưa phải ảnh hợp lệ; giữ mã tác vụ để tải lại")
                    errors.append(f"{provider}/{m}: invalid image bytes received")
                    record_key_usage(key_id, success=False)
                except (ImageJobError, BudgetExceeded):
                    # Poll/download retries must stay with this accepted job.
                    raise
                except Exception as e:
                    errors.append(f"{provider}/{m}: {e}")
                    record_key_usage(key_id, success=False)
                    continue

        # Fallback to other available providers if target engine failed
        if not strict and target_engine and target_engine != "pollinations":
            logger.warning(f"Initial image candidates for '{target_engine}' failed. Trying fallbacks...")
            fallback_cands = []
            if settings.GEMINI_API_KEY and target_engine != "gemini":
                fallback_cands.append({
                    "key_id": 0, "provider": "gemini", "api_key": settings.GEMINI_API_KEY,
                    "models": DEFAULT_MODELS.get("gemini", []), "base_url": ""
                })
            if settings.OPENAI_API_KEY and target_engine != "openai":
                fallback_cands.append({
                    "key_id": 0, "provider": "openai", "api_key": settings.OPENAI_API_KEY,
                    "models": DEFAULT_MODELS.get("openai", []), "base_url": ""
                })
            fallback_cands.append({
                "key_id": 0, "provider": "pollinations",
                "api_key": settings.POLLINATIONS_API_KEY or "free",
                "models": DEFAULT_MODELS.get("pollinations", []),
                "base_url": "https://api.pollinations.ai/v1"
            })
            for fc in fallback_cands:
                f_prov = fc.get("provider", "pollinations")
                f_key = fc.get("api_key", "")
                f_models = fc.get("models") or DEFAULT_MODELS.get(f_prov, [])
                for fm in f_models:
                    try:
                        logger.info(f"Fallback image attempt: {f_prov}/{fm}")
                        if f_prov == "gemini":
                            fdata = await _gemini(client, f_key, fm, prompt, aspect)
                        elif f_prov == "openai":
                            fdata = await _openai(client, f_key, fm, prompt, aspect, fc.get("base_url", ""))
                        elif f_prov == "pollinations":
                            fdata = await _pollinations(client, f_key, fm, prompt, aspect, fc.get("base_url", ""))
                        else:
                            continue
                        if validate_image_bytes(fdata):
                            return fdata
                    except BudgetExceeded:
                        raise
                    except Exception as fe:
                        errors.append(f"fallback/{f_prov}/{fm}: {fe}")
                        continue

    raise ImageAIError(f"Không tạo được ảnh: {' | '.join(errors[-3:])}")


async def _generate_selected(
    prompt: str,
    aspect: str = "9:16",
    topic_id: Optional[int] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    strict: bool = False,
    job_path: Optional[Path] = None,
) -> bytes:
    prompt = prompt.strip()
    if not prompt:
        raise ImageAIError("Hãy mô tả ảnh cần tạo.")
    if aspect not in ASPECTS:
        aspect = "9:16"

    # Ưu tiên tạo ảnh bằng Google Flow nếu được chỉ định hoặc đã bật trong cấu hình
    try:
        from app.services.flow_service import get_flow_config, get_flow_accounts, generate_flow_image
        fcfg = get_flow_config()
        target_engine = (engine or fcfg.get("engine") or "").lower()
        if target_engine == "flow":
            faccs = [a for a in get_flow_accounts() if a.get("enabled", True) and a.get("useImage", True)]
            if faccs:
                target_model = model or fcfg.get("model") or "GEM_PIX_2"
                try:
                    logger.info(f"Generating image via Google Flow pipeline (model={target_model})...")
                    return await generate_flow_image(prompt, aspect=aspect, model=target_model, **({"strict": True} if strict else {}))
                except BudgetExceeded:
                    raise
                except Exception as fe:
                    if strict:
                        raise ImageAIError(f"Google Flow: {fe}") from fe
                    logger.warning(f"Google Flow image generation error: {fe}, falling back to standard providers...")
            elif engine == "flow":
                raise ImageAIError("Chưa có tài khoản Google Flow nào được kích hoạt để tạo ảnh.")
    except (ImageAIError, BudgetExceeded):
        raise
    except Exception as e:
        if strict:
            raise ImageAIError(str(e)) from e
        logger.debug(f"Flow engine check: {e}")

    return await generate_standard(prompt, aspect=aspect, topic_id=topic_id, engine=engine, model=model, strict=strict,
                                   **({"job_path": job_path} if job_path is not None else {}))


async def generate(prompt: str, aspect: str = "9:16", topic_id: Optional[int] = None,
                   engine: Optional[str] = None, model: Optional[str] = None,
                   strict: bool = False, job_path: Optional[Path] = None) -> bytes:
    # Shared across request loops; waiting never blocks the event loop and a
    # cancelled waiter cannot consume a slot after it has gone away.
    while not _IMAGE_SLOTS.acquire(blocking=False):
        await asyncio.sleep(0.1)
    try:
        return await _generate_selected(prompt, aspect, topic_id, engine, model, strict, job_path)
    finally:
        _IMAGE_SLOTS.release()


async def generate_image(
    prompt: str,
    output_path: Any,
    aspect: str = "9:16",
    engine: Optional[str] = None,
    model: Optional[str] = None,
    strict: bool = False,
) -> bool:
    """Generate image and save to disk. Returns True on success."""
    try:
        job_options = {}
        if str(engine or "").strip().lower() == "xkiro":
            job_options["job_path"] = Path(str(output_path) + ".xkiro-job.json")
        data = await generate(prompt, aspect=aspect, engine=engine, model=model, strict=strict, **job_options)
        if not validate_image_bytes(data):
            logger.warning("generate_image: data failed magic bytes validation")
            return False
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(data)
        return True
    except Exception as e:
        if strict:
            raise
        logger.warning(f"generate_image failed: {e}")
        return False
