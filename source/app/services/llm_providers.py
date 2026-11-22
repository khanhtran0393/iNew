import logging
from typing import Optional, Dict, Any, List
import httpx

from app.config import settings

logger = logging.getLogger("ak_news.llm")

GEMINI_ROOT = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_THINKING_LEVEL = 1
GEMINI_THINKING_HEADROOM = 1000

PROVIDERS: List[Dict[str, str]] = [
    {"id": "gemini", "name": "Google Gemini", "default_model": "gemini-2.5-flash"},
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
    api_key = api_key or settings.AI_API_KEY or ""
    model = model or settings.AI_MODEL or "gemini-2.5-flash"

    if not api_key and provider != "ollama":
        return "Chưa cấu hình API Key AI trong hệ thống. Vui lòng vào Cài đặt AI để thêm key."

    prov = (provider or "gemini").lower()

    if prov == "gemini":
        url = f"{GEMINI_ROOT}/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }
        async with http_client() as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed Gemini response: {data}") from e
            raise LLMError(f"Gemini API returned error: {resp.text}", status_code=resp.status_code)

    elif prov in ("openai", "deepseek", "openrouter", "groq", "ollama", "pollinations", "custom", "local"):
        default_roots = {
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
            "openrouter": "https://openrouter.ai/api/v1",
            "groq": "https://api.groq.com/openai/v1",
            "ollama": "http://localhost:11434/v1",
            "pollinations": "https://text.pollinations.ai/openai",
        }
        root = (base_url or default_roots.get(prov, "https://api.openai.com/v1")).rstrip("/")
        url = f"{root}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key or 'ollama'}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        async with http_client() as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["choices"][0]["message"]["content"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed {prov} response: {data}") from e
            raise LLMError(f"{prov.upper()} API returned error: {resp.text}", status_code=resp.status_code)

    elif prov == "anthropic":
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"
        }
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature
        }
        async with http_client() as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["content"][0]["text"]
                except (KeyError, IndexError) as e:
                    raise LLMError(f"Malformed Anthropic response: {data}") from e
            raise LLMError(f"Anthropic API returned error: {resp.text}", status_code=resp.status_code)

    raise LLMError(f"Unsupported LLM provider: {prov}")
