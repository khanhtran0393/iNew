import os
import re
import json
import base64
import asyncio
import logging
import mimetypes
from typing import Optional, Dict, Any, List, Tuple
import httpx

from app.config import settings

logger = logging.getLogger("ak_news.llm")

GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_THINKING_LEVEL = 1
GEMINI_THINKING_HEADROOM = 1000

DEFAULT_PROVIDER_MODELS: Dict[str, str] = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-20241022",
    "deepseek": "deepseek-chat",
    "openrouter": "anthropic/claude-3.5-sonnet",
    "groq": "llama-3.3-70b-versatile",
    "ollama": "llama3.2",
    "pollinations": "openai",
    "custom": "gpt-4o-mini",
}

PROVIDERS: List[Dict[str, str]] = [
    {"id": "gemini", "name": "Google Gemini", "default_model": "gemini-2.5-flash"},
    {"id": "openai", "name": "OpenAI (ChatGPT)", "default_model": "gpt-4o-mini"},
    {"id": "anthropic", "name": "Anthropic Claude", "default_model": "claude-3-5-sonnet-20241022"},
    {"id": "deepseek", "name": "DeepSeek", "default_model": "deepseek-chat"},
    {"id": "openrouter", "name": "OpenRouter (Multi-Model Hub)", "default_model": "anthropic/claude-3.5-sonnet"},
    {"id": "groq", "name": "Groq (Ultra-Fast)", "default_model": "llama-3.3-70b-versatile"},
    {"id": "ollama", "name": "Ollama (Local Offline)", "default_model": "llama3.2"},
    {"id": "pollinations", "name": "Pollinations AI (Free Text)", "default_model": "openai"},
]

_TEXT_ONLY_PROVIDERS = {"pollinations", "deepseek", "groq"}


def provider_meta(provider: str) -> Dict[str, Any]:
    prov = (provider or "").lower().strip()
    is_text_only = prov in _TEXT_ONLY_PROVIDERS
    return {
        "id": prov,
        "kind": "text_only" if is_text_only else ("gemini" if prov == "gemini" else "multimodal"),
        "vision": not is_text_only and prov in {"gemini", "openai", "anthropic", "openrouter", "ollama", "custom", "local"},
        "video": prov == "gemini",
        "default_model": DEFAULT_PROVIDER_MODELS.get(prov, "gemini-2.5-flash"),
    }


class LLMError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code

    @property
    def not_found(self) -> bool:
        return self.status_code == 404 or "not found" in (self.message or "").lower()

    @property
    def quota(self) -> bool:
        msg = (self.message or "").lower()
        return self.status_code in (402, 429) or any(
            w in msg for w in ("quota", "rate limit", "resource_exhausted", "exceeded", "free_limit")
        )

    def __str__(self):
        if self.status_code:
            return f"[HTTP {self.status_code}] {self.message}"
        return self.message


def _extract_error_message(resp: httpx.Response) -> str:
    try:
        err_json = resp.json()
        if isinstance(err_json, dict):
            err_obj = err_json.get("error")
            if isinstance(err_obj, dict):
                return str(err_obj.get("message") or err_obj)
            if isinstance(err_obj, str):
                return err_obj
            return str(err_json.get("message") or err_json.get("detail") or resp.text)
        return resp.text
    except Exception:
        return resp.text


def _http_error(prefix: str, resp: httpx.Response) -> LLMError:
    err_msg = _extract_error_message(resp)
    return LLMError(f"{prefix} API returned error: {err_msg}", status_code=resp.status_code)


def gemini_generation_config(
    model: str,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    return cfg


def _gemini_root_url(base_url: Optional[str] = None) -> str:
    root = (base_url or GEMINI_ROOT).strip().rstrip("/")
    if not root.startswith(("http://", "https://")):
        root = "https://" + root
    if not root.endswith("/v1beta"):
        root = f"{root}/v1beta"
    return root


async def post_gemini(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    body: Dict[str, Any],
    base_url: Optional[str] = None,
) -> httpx.Response:
    root = _gemini_root_url(base_url)
    g_model = (model or "").strip().removeprefix("models/")
    url = f"{root}/models/{g_model}:generateContent"
    return await client.post(
        url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json=body,
    )


def http_client(timeout: float = 45.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


def _parse_pollinations_retry_seconds(resp: httpx.Response) -> Optional[float]:
    try:
        ra = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
        if ra is not None:
            val = float(str(ra).strip())
            if val > 0:
                return val
    except Exception:
        pass
    try:
        txt = _extract_error_message(resp)
        m = re.search(r"retry\s+after\s+(\d+(?:\.\d+)?)\s*s", txt, flags=re.IGNORECASE)
        if m:
            val = float(m.group(1))
            if val > 0:
                return val
    except Exception:
        pass
    return None


async def complete(
    *args,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    prompt: str = "",
    system: Optional[str] = None,
    images: Optional[List[Tuple[bytes, str]]] = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    base_url: Optional[str] = None,
    timeout: float = 45.0,
    retry_on_rate_limit: bool = True,
    **kwargs
) -> str:
    # Robust flexible positional arguments handling:
    # Supports both complete(prompt, provider=...) AND complete(provider, api_key, model, prompt)
    KNOWN_PROVIDERS = {"gemini", "openai", "anthropic", "deepseek", "openrouter", "groq", "pollinations", "ollama", "custom", "local"}
    if args:
        first_arg = str(args[0]).strip().lower()
        if first_arg in KNOWN_PROVIDERS:
            if not provider and len(args) >= 1:
                provider = str(args[0])
            if api_key is None and len(args) >= 2:
                api_key = str(args[1])
            if not model and len(args) >= 3:
                model = str(args[2])
            if not prompt and len(args) >= 4:
                prompt = str(args[3])
        else:
            if not prompt and len(args) >= 1:
                prompt = str(args[0])
            if not provider and len(args) >= 2:
                provider = str(args[1])
            if api_key is None and len(args) >= 3:
                api_key = str(args[2])
            if not model and len(args) >= 4:
                model = str(args[3])

    explicit_provider = bool(provider and str(provider).strip())
    if not explicit_provider:
        try:
            from app.services.ai_key_router import resolve_candidates
            cands = resolve_candidates()
            if cands:
                provider = provider or cands[0].get("provider")
                if api_key is None or not str(api_key).strip():
                    api_key = cands[0].get("api_key")
                model = model or cands[0].get("model")
                base_url = base_url or cands[0].get("base_url")
        except Exception:
            pass

    provider = provider or settings.AI_PROVIDER or "gemini"
    prov = (provider or "gemini").lower().strip()

    if not api_key or not str(api_key).strip():
        settings_prov = (settings.AI_PROVIDER or "gemini").lower().strip()
        if prov == settings_prov and settings.AI_API_KEY:
            api_key = settings.AI_API_KEY
        elif prov in ("gemini", "openai", "anthropic", "deepseek", "groq", "openrouter", "pollinations"):
            api_key = getattr(settings, f"{prov.upper()}_API_KEY", "") or ""
        else:
            api_key = ""
    api_key = str(api_key or "").strip()

    # Determine default model for this specific provider
    default_model = DEFAULT_PROVIDER_MODELS.get(prov, "gemini-2.5-flash")

    # If model is not specified or generic fallback, resolve correctly
    if not model or str(model).strip() in ("", "default", "custom-model"):
        if prov == "gemini":
            model = getattr(settings, "AI_MODEL", None) or default_model
        else:
            model = default_model
    elif prov != "gemini" and str(model).startswith("gemini-"):
        model = default_model
    else:
        model = str(model).strip()

    image_path = kwargs.get("image_path")

    if not api_key and prov not in ("ollama", "pollinations"):
        raise LLMError(f"Chưa cấu hình API Key AI cho nhà cung cấp {prov}. Vui lòng vào Cài đặt AI để thêm key.")

    if prov == "gemini":
        g_model = model.removeprefix("models/")
        root = _gemini_root_url(base_url)
        url = f"{root}/models/{g_model}:generateContent?key={api_key}"
        parts: List[Dict[str, Any]] = []
        if images:
            for img_bytes, mime in images:
                if img_bytes:
                    parts.append({
                        "inlineData": {
                            "mimeType": mime or "image/jpeg",
                            "data": base64.b64encode(img_bytes).decode("utf-8"),
                        }
                    })
        if image_path and os.path.isfile(image_path):
            mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
            try:
                with open(image_path, "rb") as f:
                    img_b64 = base64.b64encode(f.read()).decode("utf-8")
                parts.append({
                    "inlineData": {
                        "mimeType": mime,
                        "data": img_b64
                    }
                })
            except Exception as e:
                logger.warning(f"Failed to read image for Gemini vision: {e}")
        parts.append({"text": prompt})
        payload: Dict[str, Any] = {
            "contents": [{"parts": parts}],
            "generationConfig": gemini_generation_config(g_model, temperature=temperature, max_tokens=max_tokens),
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        async with http_client(timeout=timeout) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    raw_parts = data["candidates"][0]["content"]["parts"]
                    if not isinstance(raw_parts, list) or not raw_parts:
                        raise LLMError(f"Malformed Gemini response: {data}")
                    non_thought = [p.get("text", "") for p in raw_parts if not p.get("thought") and p.get("text") is not None]
                    if non_thought:
                        return "".join(non_thought)
                except (KeyError, IndexError, TypeError) as e:
                    raise LLMError(f"Malformed Gemini response: {data}") from e
                raise LLMError("Gemini không trả về nội dung văn bản hợp lệ (chỉ có thought parts).")
            raise _http_error("Gemini", resp)

    elif prov in ("openai", "deepseek", "openrouter", "groq", "ollama", "pollinations", "custom", "local"):
        default_roots = {
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
            "openrouter": "https://openrouter.ai/api/v1",
            "groq": "https://api.groq.com/openai/v1",
            "ollama": "http://localhost:11434/v1",
            "pollinations": "https://text.pollinations.ai/openai",
        }
        if prov == "pollinations" and ("flux" in model.lower() or model.lower().startswith("black-forest-labs/")):
            model = "openai"

        root = (base_url or default_roots.get(prov, "https://api.openai.com/v1")).strip().rstrip("/")
        if not root.startswith(("http://", "https://")):
            root = "http://" + root
        if root.endswith("/chat/completions"):
            url = root
        else:
            url = f"{root}/chat/completions"

        headers = {
            "Content-Type": "application/json"
        }
        has_real_key = bool(api_key) and not (prov == "pollinations" and api_key.lower() in ("free", "none", "anonymous"))
        if has_real_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif prov == "ollama":
            headers["Authorization"] = "Bearer ollama"

        if prov == "openrouter":
            headers["HTTP-Referer"] = "https://inew.vn"
            headers["X-Title"] = "iNew AI Studio"

        user_content: Any = prompt
        if prov not in _TEXT_ONLY_PROVIDERS:
            content_parts: List[Dict[str, Any]] = []
            if images:
                for img_bytes, mime in images:
                    if img_bytes:
                        img_b64 = base64.b64encode(img_bytes).decode("utf-8")
                        content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime or 'image/jpeg'};base64,{img_b64}"}})
            if image_path and os.path.isfile(image_path):
                mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
                try:
                    with open(image_path, "rb") as f:
                        img_b64 = base64.b64encode(f.read()).decode("utf-8")
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}})
                except Exception as e:
                    logger.warning(f"Failed to read image for vision: {e}")
            if content_parts:
                user_content = [{"type": "text", "text": prompt}] + content_parts

        messages: List[Dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user_content})

        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        async with http_client(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            for _attempt in range(2):
                if (
                    resp.status_code in (402, 503)
                    and prov == "pollinations"
                    and not has_real_key
                    and retry_on_rate_limit
                ):
                    wait_s = _parse_pollinations_retry_seconds(resp)
                    if wait_s is not None and 0 < wait_s <= 50:
                        await asyncio.sleep(min(wait_s + 1.5, 50.0))
                        resp = await client.post(url, headers=headers, json=payload)
                        continue
                break

            if resp.status_code == 200:
                data = resp.json()
                try:
                    content = data["choices"][0]["message"].get("content")
                except (KeyError, IndexError, TypeError, AttributeError) as e:
                    raise LLMError(f"Malformed {prov} response: {data}") from e
                if content is None:
                    raise LLMError(f"Empty/null content from {prov}: {data}")
                return content
            raise _http_error(prov.upper(), resp)

    elif prov == "anthropic":
        root = (base_url or "https://api.anthropic.com/v1").strip().rstrip("/")
        if not root.startswith(("http://", "https://")):
            root = "https://" + root
        if root.endswith("/messages"):
            url = root
        else:
            url = f"{root}/messages"

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"
        }
        user_content: Any = prompt
        anthropic_parts: List[Dict[str, Any]] = []
        if images:
            for img_bytes, mime in images:
                if img_bytes:
                    anthropic_parts.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime or "image/jpeg",
                            "data": base64.b64encode(img_bytes).decode("utf-8"),
                        }
                    })
        if image_path and os.path.isfile(image_path):
            mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
            try:
                with open(image_path, "rb") as f:
                    img_b64 = base64.b64encode(f.read()).decode("utf-8")
                anthropic_parts.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime,
                        "data": img_b64
                    }
                })
            except Exception as e:
                logger.warning(f"Failed to read image for Anthropic vision: {e}")
        if anthropic_parts:
            user_content = anthropic_parts + [{"type": "text", "text": prompt}]

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": user_content}],
            "max_tokens": max_tokens,
            "temperature": temperature
        }
        if system:
            payload["system"] = system
        async with http_client(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["content"][0]["text"]
                except (KeyError, IndexError, TypeError) as e:
                    raise LLMError(f"Malformed Anthropic response: {data}") from e
            raise _http_error("Anthropic", resp)

    raise LLMError(f"Unsupported LLM provider: {prov}")
