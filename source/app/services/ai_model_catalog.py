"""Live model discovery for saved AI account endpoints.

The supplied endpoint is authoritative: a failed request must never masquerade
as a successful list of unrelated, hardcoded model names.
"""
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.services.llm_providers import openai_models_url


DEFAULT_MODEL_BASES = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "ollama": "http://localhost:11434/v1",
    "pollinations": "https://gen.pollinations.ai/v1",
}


class ModelDiscoveryError(ValueError):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def normalized_model_base(base_url: str) -> str:
    value = str(base_url or "").strip()
    if "://" not in value:
        host = value.split("/", 1)[0].split(":", 1)[0].lower()
        local = host in {"localhost", "127.0.0.1", "[", "0.0.0.0"}
        value = ("http://" if local else "https://") + value
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ModelDiscoveryError("Địa chỉ API phải là URL HTTP hoặc HTTPS hợp lệ.")
    if parsed.username or parsed.password or parsed.fragment:
        raise ModelDiscoveryError("Địa chỉ API không được chứa mật khẩu hoặc fragment; nhập key trong ô API Key.")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, ""))


def model_listing_urls(provider: str, base_url: str) -> List[str]:
    root = normalized_model_base(base_url)
    parsed = urlsplit(root)
    path = parsed.path.rstrip("/")
    if provider == "gemini":
        if "/models/" in path:
            path = path.split("/models/", 1)[0]
        elif path.endswith("/models"):
            path = path[:-7]
        if not path:
            path = "/v1beta"
        return [urlunsplit((parsed.scheme, parsed.netloc, path + "/models", parsed.query, ""))]
    if provider == "anthropic":
        if path.endswith("/messages"):
            path = path[:-9]
        elif path.endswith("/models"):
            path = path[:-7]
        if not path:
            path = "/v1"
        return [urlunsplit((parsed.scheme, parsed.netloc, path + "/models", parsed.query, ""))]
    candidates = [openai_models_url(root)]
    if provider == "ollama":
        if path.endswith("/v1"):
            path = path[:-3]
        elif path.endswith("/api/tags"):
            path = path[:-9]
        candidates.append(urlunsplit((parsed.scheme, parsed.netloc, path + "/api/tags", parsed.query, "")))
    # Some compatible servers expose /models without the optional /v1 prefix.
    elif not parsed.path:
        candidates.append(urlunsplit((parsed.scheme, parsed.netloc, "/models", parsed.query, "")))
    return list(dict.fromkeys(candidates))


def model_ids(payload: Any, provider: str = "") -> List[str]:
    entries = payload
    if isinstance(payload, dict):
        entries = payload.get("data")
        if not isinstance(entries, list):
            entries = payload.get("models")
    if not isinstance(entries, list):
        raise ModelDiscoveryError("API không trả về danh sách model hợp lệ (data/models).")
    result = []
    seen = set()
    for item in entries:
        if isinstance(item, dict):
            if provider == "gemini":
                methods = item.get("supportedGenerationMethods")
                if isinstance(methods, list) and "generateContent" not in methods:
                    continue
            value = item.get("id") or item.get("name") or item.get("model")
        else:
            value = item
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if provider == "gemini":
            value = value.removeprefix("models/")
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


async def fetch_model_ids(provider: str, base_url: str, api_key: str = "") -> List[str]:
    """Fetch the real list, including native Gemini/Anthropic pagination."""
    headers: Dict[str, str] = {"Accept": "application/json"}
    if provider == "gemini" and api_key:
        headers["x-goog-api-key"] = api_key
    elif provider == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    candidates = model_listing_urls(provider, base_url)
    last_error = ModelDiscoveryError("Hãng AI chưa cung cấp danh sách model tại URL này; có thể nhập model ID trực tiếp.")
    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=False) as client:
        for url in candidates:
            result: List[str] = []
            seen_pages = set()
            for _ in range(20):
                try:
                    response = await client.get(url, headers=headers)
                except httpx.HTTPError as exc:
                    # Transport exceptions can embed a URL/key; expose only the class.
                    raise ModelDiscoveryError(f"Không kết nối được tới hãng AI ({type(exc).__name__}).") from exc
                if response.status_code != 200:
                    code = response.status_code
                    reason = {401: "API Key không hợp lệ hoặc đã hết hạn", 403: "Key không có quyền xem danh sách model", 429: "Hãng AI đang giới hạn tần suất, hãy thử lại sau"}.get(code, "Hãng AI chưa trả được danh sách model")
                    last_error = ModelDiscoveryError(f"{reason} (HTTP {code}).", code)
                    if code not in {404, 405}:
                        raise last_error
                    break
                try:
                    payload = response.json()
                    for name in model_ids(payload, provider):
                        if name not in result:
                            result.append(name)
                except (ValueError, TypeError) as exc:
                    raise ModelDiscoveryError("API không trả về JSON danh sách model hợp lệ.") from exc
                token = None
                param = None
                if isinstance(payload, dict) and provider == "gemini":
                    token, param = payload.get("nextPageToken"), "pageToken"
                elif isinstance(payload, dict) and provider == "anthropic" and payload.get("has_more"):
                    token, param = payload.get("last_id"), "after_id"
                if not token:
                    if not result:
                        raise ModelDiscoveryError("Key này không có model khả dụng; hãy kiểm tra quyền của key hoặc nhập model ID trực tiếp.")
                    return result
                if str(token) in seen_pages:
                    raise ModelDiscoveryError("API lặp trang danh sách model; hãy thử lại sau.")
                seen_pages.add(str(token))
                parts = urlsplit(url)
                query = dict(parse_qsl(parts.query, keep_blank_values=True))
                query[param] = str(token)
                url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
            else:
                raise ModelDiscoveryError("Danh sách model vượt giới hạn phân trang; hãy nhập model ID trực tiếp.")
    raise last_error
