import os
import json
import base64
import logging
import mimetypes
from typing import Optional, Dict, Any, List
import httpx

from app.config import settings

logger = logging.getLogger("ak_news.llm")

GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_THINKING_LEVEL = 1
GEMINI_THINKING_HEADROOM = 1000

DEFAULT_PROVIDER_MODELS: Dict[str, str] = {
    "gemini": "gemini-1.5-flash",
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
    {"id": "gemini", "name": "Google Gemini", "default_model": "gemini-1.5-flash"},
    {"id": "openai", "name": "OpenAI (ChatGPT)", "default_model": "gpt-4o-mini"},
    {"id": "anthropic", "name": "Anthropic Claude", "default_model": "claude-3-5-sonnet-20241022"},
    {"id": "deepseek", "name": "DeepSeek", "default_model": "deepseek-chat"},
    {"id": "openrouter", "name": "OpenRouter (Multi-Model Hub)", "default_model": "anthropic/claude-3.5-sonnet"},
    {"id": "groq", "name": "Groq (Ultra-Fast)", "default_model": "llama-3.3-70b-versatile"},
    {"id": "ollama", "name": "Ollama (Local Offline)", "default_model": "llama3.2"},
]


class LLMError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code

    def __str__(self):
        if self.status_code:
            return f"[HTTP {self.status_code}] {self.message}"
        return self.message


def http_client(timeout: float = 45.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


async def complete(
    *args,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    prompt: str = "",
    temperature: float = 0.7,
    max_tokens: int = 4096,
    base_url: Optional[str] = None,
    **kwargs
) -> str:
    # Robust flexible positional arguments handling:
    # Supports both complete(prompt, provider=...) AND complete(provider, api_key, model, prompt)
    KNOWN_PROVIDERS = {"gemini", "openai", "anthropic", "deepseek", "openrouter", "groq", "pollinations", "ollama", "custom", "local"}
    if args:
        first_arg = str(args[0]).strip().lower()
        if first_arg in KNOWN_PROVIDERS:
            # Legacy signature: complete(provider, api_key, model, prompt)
            if not provider and len(args) >= 1:
                provider = str(args[0])
            if not api_key and len(args) >= 2:
                api_key = str(args[1])
            if not model and len(args) >= 3:
                model = str(args[2])
            if not prompt and len(args) >= 4:
                prompt = str(args[3])
        else:
            # Modern signature: complete(prompt, provider, api_key, model)
            if not prompt and len(args) >= 1:
                prompt = str(args[0])
            if not provider and len(args) >= 2:
                provider = str(args[1])
            if not api_key and len(args) >= 3:
                api_key = str(args[2])
            if not model and len(args) >= 4:
                model = str(args[3])
    if not provider or not api_key:
        try:
            from app.services.ai_key_router import resolve_candidates
            cands = resolve_candidates()
            if cands:
                provider = provider or cands[0].get("provider")
                api_key = api_key or cands[0].get("api_key")
                model = model or cands[0].get("model")
                base_url = base_url or cands[0].get("base_url")
        except Exception:
            pass

    provider = provider or settings.AI_PROVIDER or "gemini"
    api_key = (api_key or settings.AI_API_KEY or "").strip()
    prov = (provider or "gemini").lower().strip()

    # Determine default model for this specific provider
    default_model = DEFAULT_PROVIDER_MODELS.get(prov, "gemini-1.5-flash")

    # If model is not specified or generic fallback, resolve correctly
    if not model or str(model).strip() in ("", "default", "custom-model"):
        if prov == "gemini":
            model = getattr(settings, "AI_MODEL", None) or default_model
        else:
            model = default_model
    elif prov != "gemini" and str(model).startswith("gemini-"):
        # Model belongs to Gemini but user selected a non-Gemini provider! Fall back to provider default
        model = default_model
    else:
        model = str(model).strip()

    image_path = kwargs.get("image_path")

    if not api_key and prov != "ollama":
        raise LLMError(f"Chưa cấu hình API Key AI cho nhà cung cấp {prov}. Vui lòng vào Cài đặt AI để thêm key.")

    if prov == "gemini":
        g_model = model
        if g_model in ("gemini-2.5-flash", "gemini-2.5-pro"):
            g_model = "gemini-1.5-flash" if "flash" in g_model else "gemini-1.5-pro"
        root = (base_url or GEMINI_ROOT).strip().rstrip("/")
        if not root.startswith(("http://", "https://")):
            root = "https://" + root
        if not root.endswith("/v1beta"):
            root = f"{root}/v1beta"
        url = f"{root}/models/{g_model}:generateContent?key={api_key}"
        parts: List[Dict[str, Any]] = []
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
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }
        async with http_client(timeout=30.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed Gemini response: {data}") from e
            try:
                err_json = resp.json()
                err_msg = ""
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = err_obj.get("message") or str(err_obj)
                    elif isinstance(err_obj, str):
                        err_msg = err_obj
                    else:
                        err_msg = err_json.get("message") or resp.text
                else:
                    err_msg = resp.text
            except Exception:
                err_msg = resp.text
            raise LLMError(f"Gemini API returned error: {err_msg}", status_code=resp.status_code)

    elif prov in ("openai", "deepseek", "openrouter", "groq", "ollama", "pollinations", "custom", "local"):
        default_roots = {
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
            "openrouter": "https://openrouter.ai/api/v1",
            "groq": "https://api.groq.com/openai/v1",
            "ollama": "http://localhost:11434/v1",
            "pollinations": "https://text.pollinations.ai/openai",
        }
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
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif prov == "ollama":
            headers["Authorization"] = "Bearer ollama"

        if prov == "openrouter":
            headers["HTTP-Referer"] = "https://inew.vn"
            headers["X-Title"] = "iNew AI Studio"

        user_content: Any = prompt
        if image_path and os.path.isfile(image_path):
            mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
            try:
                with open(image_path, "rb") as f:
                    img_b64 = base64.b64encode(f.read()).decode("utf-8")
                user_content = [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}}
                ]
            except Exception as e:
                logger.warning(f"Failed to read image for vision: {e}")

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": user_content}],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        async with http_client(timeout=30.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["choices"][0]["message"]["content"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed {prov} response: {data}") from e
            try:
                err_json = resp.json()
                err_msg = ""
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = err_obj.get("message") or str(err_obj)
                    elif isinstance(err_obj, str):
                        err_msg = err_obj
                    else:
                        err_msg = err_json.get("message") or err_json.get("detail") or resp.text
                else:
                    err_msg = resp.text
            except Exception:
                err_msg = resp.text
            raise LLMError(f"{prov.upper()} API returned error: {err_msg}", status_code=resp.status_code)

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
        if image_path and os.path.isfile(image_path):
            mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
            try:
                with open(image_path, "rb") as f:
                    img_b64 = base64.b64encode(f.read()).decode("utf-8")
                user_content = [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime,
                            "data": img_b64
                        }
                    },
                    {"type": "text", "text": prompt}
                ]
            except Exception as e:
                logger.warning(f"Failed to read image for Anthropic vision: {e}")

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": user_content}],
            "max_tokens": max_tokens,
            "temperature": temperature
        }
        async with http_client(timeout=30.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["content"][0]["text"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed Anthropic response: {data}") from e
            try:
                err_json = resp.json()
                err_msg = ""
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = err_obj.get("message") or str(err_obj)
                    elif isinstance(err_obj, str):
                        err_msg = err_obj
                    else:
                        err_msg = err_json.get("message") or err_json.get("detail") or resp.text
                else:
                    err_msg = resp.text
            except Exception:
                err_msg = resp.text
            raise LLMError(f"Anthropic API returned error: {err_msg}", status_code=resp.status_code)

    raise LLMError(f"Unsupported LLM provider: {prov}")
