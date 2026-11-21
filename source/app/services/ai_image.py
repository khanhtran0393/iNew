import os
import re
import json
import base64
import logging
import asyncio
from typing import Dict, List, Optional, Tuple, Any
from pathlib import Path
import httpx
import urllib.parse

from app.config import settings
from app.database import SessionLocal
from app.services.ai_key_router import resolve_candidates, record_key_usage
from app.services.llm_providers import GEMINI_ROOT, LLMError, http_client
from app.services.security_crypto import decrypt_secret
from app.services.flow_service import get_flow_config

logger = logging.getLogger("ak_news.ai_image")

TASK = "image_gen"
IMAGE_PROVIDERS = ("flow", "kira", "xkiro", "gemini", "openai", "pollinations")
DEFAULT_MODELS = {
    "flow": ["GEM_PIX_2", "NARWHAL"],
    "kira": ["hy-image-v3.5-free", "kira-3.0-image", "gemini-3-pro-image-preview"],
    "xkiro": ["sensenova/sensenova-u1.5-lite", "openai/gpt-image-2.5"],
    "gemini": ["gemini-nano-banana-2.1", "gemini-2.0-flash-exp", "gemini-1.5-flash"],
    "openai": ["gpt-image-2", "dall-e-3", "gpt-image-1.5"],
    "pollinations": ["black-forest-labs/FLUX.1-schnell", "black-forest-labs/FLUX.1-dev"]
}
GEMINI_API_REVISION = "2026-05-20"
ASPECTS = ("9:16", "16:9", "1:1", "4:5", "3:4", "4:3")
TIMEOUT_S = 60
PROMPT_SUFFIX = "\n\nYêu cầu: ảnh minh hoạ cho bản tin video, không chứa chữ, không logo, không watermark, không vẽ khuôn mặt nhận ra được của người thật."


class ImageAIError(Exception):
    pass


def is_image_model(name: str) -> bool:
    name_l = name.lower()
    return any(k in name_l for k in ("image", "imagen", "banana", "dall-e", "flux", "pix", "narwhal", "sensenova", "hy-image"))


def _refusal(text: str) -> bool:
    t = text.upper()
    return any(p in t for p in ("IMAGE_SAFETY", "PROHIBITED_CONTENT", "SAFETY", "BLOCKED", "CONTENT_POLICY"))


async def _kira(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str) -> bytes:
    """Tạo ảnh qua Kira AI (kiraai.vn) - Tương thích D:\\AI Video Studio."""
    clean_k = re.sub(r"^kira[_-]", "kira_", api_key.strip(), flags=re.I)
    url = "https://kiraai.vn/api/v1/images/generations"
    headers = {
        "Authorization": f"Bearer {clean_k}",
        "Content-Type": "application/json"
    }
    body = {
        "model": model or "hy-image-v3.5-free",
        "prompt": prompt + PROMPT_SUFFIX,
        "aspect_ratio": aspect
    }
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if resp.status_code in (401, 403):
            raise LLMError("Key Kira không hợp lệ hoặc đã hết hạn (tạo key mới tại kiraai.vn).")
        raise LLMError(f"Kira AI error {resp.status_code}: {resp.text[:150]}")
    data = resp.json()
    item = (data.get("data") or [{}])[0]
    b64 = item.get("b64_json")
    if b64:
        return base64.b64decode(b64)
    img_url = item.get("url")
    if img_url:
        dl_resp = await client.get(img_url, timeout=TIMEOUT_S)
        if dl_resp.status_code == 200 and dl_resp.content:
            return dl_resp.content
    raise LLMError("Kira AI không trả về dữ liệu ảnh hợp lệ.")


async def _xkiro(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str) -> bytes:
    """Tạo ảnh qua xKiro API (api.xkiro.com) - Tương thích D:\\AI Video Studio."""
    clean_k = api_key.strip()
    url = "https://api.xkiro.com/v1/images/generations"
    headers = {
        "Authorization": f"Bearer {clean_k}",
        "Content-Type": "application/json"
    }
    size_map = {
        "9:16": "1024x1792",
        "16:9": "1792x1024",
        "1:1": "1024x1024"
    }
    size = size_map.get(aspect, "1024x1792")
    body = {
        "model": model or "sensenova/sensenova-u1.5-lite",
        "prompt": prompt + PROMPT_SUFFIX,
        "size": size,
        "n": 1
    }
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code in (200, 201):
        data = resp.json()
        item = (data.get("data") or [{}])[0]
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        if item.get("url"):
            dl_resp = await client.get(item["url"], timeout=TIMEOUT_S)
            if dl_resp.status_code == 200 and dl_resp.content:
                return dl_resp.content
    elif resp.status_code == 202:
        # Async job polling
        job_id = resp.json().get("id")
        if job_id:
            poll_url = f"https://api.xkiro.com/v1/images/generations/{job_id}"
            for _ in range(15):
                await asyncio.sleep(2.5)
                p_resp = await client.get(poll_url, headers=headers)
                if p_resp.status_code == 200:
                    p_data = p_resp.json()
                    status = p_data.get("status")
                    if status == "succeeded":
                        item = (p_data.get("data") or [{}])[0]
                        if item.get("url"):
                            dl_resp = await client.get(item["url"], timeout=TIMEOUT_S)
                            return dl_resp.content
                        if item.get("b64_json"):
                            return base64.b64decode(item["b64_json"])
                    elif status in ("failed", "blocked"):
                        raise LLMError(f"xKiro job {status}: {p_data.get('error')}")
    raise LLMError(f"xKiro error {resp.status_code}: {resp.text[:150]}")


async def _flow(client: httpx.AsyncClient, token_or_cookie: str, model: str, prompt: str, aspect: str) -> bytes:
    """Tạo ảnh qua Google Flow (Nano Banana Pro / GEM_PIX_2 / NARWHAL)."""
    # Nếu là Google AI Studio Key (AIza...)
    if token_or_cookie.startswith("AIza"):
        return await _gemini(client, token_or_cookie, "gemini-2.0-flash-exp", prompt, aspect)
    
    aspect_map = {
        "9:16": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "16:9": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "1:1": "IMAGE_ASPECT_RATIO_SQUARE"
    }
    aspect_enum = aspect_map.get(aspect, "IMAGE_ASPECT_RATIO_PORTRAIT")
    model_name = "GEM_PIX_2" if "narwhal" not in (model or "").lower() else "NARWHAL"
    
    headers = {
        "authorization": f"Bearer {token_or_cookie}",
        "content-type": "application/json",
        "accept": "*/*"
    }
    url = "https://aisandbox-pa.googleapis.com/v1/projects/default/flowMedia:batchGenerateImages"
    body = {
        "clientContext": {"tool": "PINHOLE", "userPaygateTier": "PAYGATE_TIER_PRO"},
        "requests": [{
            "structuredPrompt": {"parts": [{"text": prompt + PROMPT_SUFFIX}]},
            "imageAspectRatio": aspect_enum,
            "imageModelName": model_name
        }]
    }
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code == 200:
        data = resp.json()
        entries = data.get("media_entries") or data.get("mediaEntries") or []
        for e in entries:
            img_url = e.get("url") or e.get("downloadUrl")
            if img_url:
                dl = await client.get(img_url, timeout=TIMEOUT_S)
                if dl.status_code == 200 and dl.content:
                    return dl.content
    raise LLMError(f"Flow API error {resp.status_code}: {resp.text[:150]}")


async def _gemini(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str) -> bytes:
    url = f"{GEMINI_ROOT}/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Api-Revision": GEMINI_API_REVISION
    }
    body = {
        "contents": [{"parts": [{"text": prompt + PROMPT_SUFFIX}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": aspect}
        }
    }
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if _refusal(resp.text):
            raise ImageAIError("AI từ chối vẽ ảnh này (bộ lọc an toàn của Google). Hãy đổi mô tả.")
        raise LLMError(f"Gemini error {resp.status_code}: {resp.text}")

    data = resp.json()
    candidates = data.get("candidates", [])
    for c in candidates:
        parts = c.get("content", {}).get("parts", [])
        for p in parts:
            inline = p.get("inlineData") or p.get("inline_data")
            if inline and inline.get("data"):
                return base64.b64decode(inline["data"])
    raise LLMError("Gemini không trả về ảnh.")


async def _openai(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str, base_url: str = "") -> bytes:
    root = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{root}/images/generations"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    size_map = {
        "9:16": "1024x1536",
        "16:9": "1536x1024",
        "1:1": "1024x1024"
    }
    size = size_map.get(aspect, "1024x1024")
    body = {
        "model": model,
        "prompt": prompt + PROMPT_SUFFIX,
        "size": size,
        "n": 1,
        "response_format": "b64_json"
    }
    resp = await client.post(url, headers=headers, json=body, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if _refusal(resp.text):
            raise ImageAIError("AI từ chối vẽ ảnh này (bộ lọc an toàn của OpenAI). Hãy đổi mô tả.")
        raise LLMError(f"OpenAI error {resp.status_code}: {resp.text}")

    data = resp.json()
    items = data.get("data", [])
    if items and items[0].get("b64_json"):
        return base64.b64decode(items[0]["b64_json"])
    if items and items[0].get("url"):
        dl_resp = await client.get(items[0]["url"], timeout=TIMEOUT_S)
        if dl_resp.status_code == 200 and dl_resp.content:
            return dl_resp.content
    raise LLMError("OpenAI không trả về ảnh.")


async def _pollinations(client: httpx.AsyncClient, api_key: str, model: str, prompt: str, aspect: str, base_url: str = "") -> bytes:
    url = f"{base_url or 'https://api.pollinations.ai/v1'}/images/generations"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}" if api_key else ""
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
        "model": model or "black-forest-labs/FLUX.1-schnell",
        "aspect_ratio": aspect_map.get(aspect, "9:16"),
        "width": 1024,
        "height": 1024,
        "n": 1,
        "response_format": "b64_json"
    }
    resp = await client.post(url, headers=headers, json=payload, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        if _refusal(resp.text):
            raise ImageAIError("AI từ chối vẽ ảnh này (bộ lọc an toàn của Pollinations). Hãy đổi mô tả.")
        raise LLMError(f"Pollinations error {resp.status_code}: {resp.text}")
    
    data = resp.json()
    items = data.get("data", [])
    if items and items[0].get("b64_json"):
        return base64.b64decode(items[0]["b64_json"])
    if items and items[0].get("url"):
        dl = await client.get(items[0]["url"], timeout=TIMEOUT_S)
        if dl.status_code == 200:
            return dl.content
    raise LLMError("Pollinations không trả về ảnh.")


async def generate(prompt: str, aspect: str = "9:16", topic_id: Optional[int] = None) -> bytes:
    prompt = prompt.strip()
    if not prompt:
        raise ImageAIError("Hãy mô tả ảnh cần tạo.")
    if aspect not in ASPECTS:
        aspect = "9:16"

    candidates = resolve_candidates(TASK, topic_id=topic_id)
    
    # Nạp cấu hình từ flow_service (Google Flow, Kira AI, xKiro API)
    db = SessionLocal()
    flow_cfg = {}
    try:
        flow_cfg = get_flow_config(db)
    except Exception as e:
        logger.warning(f"Error fetching flow_config: {e}")
    finally:
        db.close()

    # Nếu có cấu hình Kira AI trong flow_config, thêm vào candidates ưu tiên
    if flow_cfg.get("kira_api_key"):
        candidates.insert(0, {
            "key_id": 991,
            "provider": "kira",
            "api_key": flow_cfg["kira_api_key"],
            "models": [flow_cfg.get("kira_model") or "hy-image-v3.5-free"],
            "base_url": ""
        })

    # Nếu có cấu hình xKiro trong flow_config, thêm vào candidates
    if flow_cfg.get("xkiro_api_key"):
        candidates.insert(0, {
            "key_id": 992,
            "provider": "xkiro",
            "api_key": flow_cfg["xkiro_api_key"],
            "models": [flow_cfg.get("xkiro_model") or "sensenova/sensenova-u1.5-lite"],
            "base_url": ""
        })

    # Nếu có tài khoản Flow hoặc Flow API Key
    if flow_cfg.get("flow_api_key"):
        candidates.insert(0, {
            "key_id": 993,
            "provider": "flow",
            "api_key": flow_cfg["flow_api_key"],
            "models": [flow_cfg.get("flow_model") or "GEM_PIX_2"],
            "base_url": ""
        })
    elif flow_cfg.get("flow_token") or flow_cfg.get("flow_cookie"):
        token_or_cookie = flow_cfg.get("flow_token") or flow_cfg.get("flow_cookie")
        candidates.insert(0, {
            "key_id": 994,
            "provider": "flow",
            "api_key": token_or_cookie,
            "models": [flow_cfg.get("flow_model") or "GEM_PIX_2"],
            "base_url": ""
        })

    if not candidates:
        # Fallback to general AI keys
        if settings.GEMINI_API_KEY:
            candidates.append({
                "key_id": 0,
                "provider": "gemini",
                "api_key": settings.GEMINI_API_KEY,
                "models": DEFAULT_MODELS["gemini"],
                "base_url": ""
            })
        elif settings.OPENAI_API_KEY:
            candidates.append({
                "key_id": 0,
                "provider": "openai",
                "api_key": settings.OPENAI_API_KEY,
                "models": DEFAULT_MODELS["openai"],
                "base_url": ""
            })
        elif settings.POLLINATIONS_API_KEY:
            candidates.append({
                "key_id": 0,
                "provider": "pollinations",
                "api_key": settings.POLLINATIONS_API_KEY,
                "models": DEFAULT_MODELS["pollinations"],
                "base_url": "https://api.pollinations.ai/v1"
            })
        else:
            # Miễn phí qua Pollinations AI nếu chưa có key nào
            candidates.append({
                "key_id": 0,
                "provider": "pollinations",
                "api_key": "",
                "models": DEFAULT_MODELS["pollinations"],
                "base_url": "https://api.pollinations.ai/v1"
            })

    errors = []
    async with http_client() as client:
        for cand in candidates:
            provider = cand.get("provider", "gemini")
            api_key = cand.get("api_key", "")
            base_url = cand.get("base_url", "")
            key_id = cand.get("key_id", 0)
            models = cand.get("models") or DEFAULT_MODELS.get(provider, [])

            for m in models:
                try:
                    logger.info(f"Image model {m} on provider {provider} (key #{key_id})")
                    if provider == "kira":
                        data = await _kira(client, api_key, m, prompt, aspect)
                    elif provider == "xkiro":
                        data = await _xkiro(client, api_key, m, prompt, aspect)
                    elif provider == "flow":
                        data = await _flow(client, api_key, m, prompt, aspect)
                    elif provider == "gemini":
                        data = await _gemini(client, api_key, m, prompt, aspect)
                    elif provider == "openai":
                        data = await _openai(client, api_key, m, prompt, aspect, base_url)
                    elif provider == "pollinations":
                        data = await _pollinations(client, api_key, m, prompt, aspect, base_url)
                    else:
                        continue
                    
                    if key_id < 900:
                        record_key_usage(key_id, success=True)
                    return data
                except Exception as e:
                    errors.append(f"{provider}/{m}: {e}")
                    if key_id < 900:
                        record_key_usage(key_id, success=False)
                    continue

    raise ImageAIError(f"Không tạo được ảnh từ các nền tảng: {' | '.join(errors[-3:])}")


async def generate_image(prompt: str, output_path: Any, aspect: str = "9:16") -> bool:
    """Generate image and save to disk. Returns True on success."""
    try:
        data = await generate(prompt, aspect=aspect)
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(data)
        return True
    except Exception as e:
        logger.warning(f"generate_image failed: {e}")
        return False
