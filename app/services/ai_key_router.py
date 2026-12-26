import time
import threading
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
import httpx
from app.config import settings
from app.database import SessionLocal
from app.models import AiApiKey
from app.services.security_crypto import decrypt_secret

_KEY_COOLDOWN: Dict[int, float] = {}
_COOLDOWN_LOCK = threading.Lock()


def is_key_cooling_off(key_id: int) -> bool:
    if not key_id:
        return False
    with _COOLDOWN_LOCK:
        expires = _KEY_COOLDOWN.get(key_id)
        if expires is None:
            return False
        if time.time() < expires:
            return True
        del _KEY_COOLDOWN[key_id]
        return False


IMAGE_CAPABLE_PROVIDERS = {"flow", "openai", "gemini", "pollinations", "kira", "xkiro", "openrouter", "custom"}
TEXT_CAPABLE_PROVIDERS = {"gemini", "openai", "anthropic", "deepseek", "openrouter", "groq", "ollama", "pollinations", "custom", "local"}
VISION_CAPABLE_PROVIDERS = {"gemini", "openai", "anthropic", "openrouter", "ollama", "custom"}

TASK_CAPABILITY_MAP = {
    "image_gen": IMAGE_CAPABLE_PROVIDERS,
    "media_describe": VISION_CAPABLE_PROVIDERS,
    "smart_crop": VISION_CAPABLE_PROVIDERS,
    "video_summary": TEXT_CAPABLE_PROVIDERS,
    "auto_video": TEXT_CAPABLE_PROVIDERS,
    "rewrite": TEXT_CAPABLE_PROVIDERS,
    "verify": TEXT_CAPABLE_PROVIDERS,
}


def resolve_candidates(task: Optional[str] = None, topic_id: Optional[int] = None, *args, **kwargs) -> List[Dict[str, Any]]:
    cands = []
    task_code = (task or "").strip().lower() if task else None
    if task_code in TASK_CAPABILITY_MAP:
        capable_providers = TASK_CAPABILITY_MAP[task_code]
    elif task_code:
        capable_providers = TEXT_CAPABLE_PROVIDERS
    else:
        capable_providers = TEXT_CAPABLE_PROVIDERS

    db = SessionLocal()
    try:
        raw_keys = db.query(AiApiKey).filter_by(is_active=True).all()
        def is_topic_eligible(key):
            return (key.provider or "").strip().lower() in capable_providers and key.topic_id in (None, topic_id)

        def in_scope(key):
            purpose = (key.purpose or "").strip().lower()
            return (is_topic_eligible(key)
                    and (not task_code or purpose in ("", "general", "all", "*", task_code)))

        eligible_keys = sorted((key for key in raw_keys if is_topic_eligible(key)), key=lambda key: (
            0 if topic_id is not None and key.topic_id == topic_id else 1,
            int(key.priority if key.priority is not None else 1),
            int(key.failure_count or 0), int(key.id or 0)))
        keys = [key for key in eligible_keys if in_scope(key)]
        # A deliberately selected route is authoritative over the key's
        # automatic purpose tag. Both still have to be active, task-capable,
        # and in the requested topic scope.
        key_map = {key.id: key for key in eligible_keys}
        provider_map = {}
        for key in eligible_keys:
            provider_map.setdefault((key.provider or "").strip().lower(), []).append(key)
        routed_cands = []
        seen_ids = set()
        import json
        control_keys = {"primary_key_id", "backup_key_id", "fallback_key_ids", "backup_provider", "backup_model"}
        def plain_instruction(value):
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict) and control_keys.intersection(parsed):
                    return None
            except (ValueError, TypeError):
                pass
            return value.strip()
        def append_candidate(key, model=None, route_priority=None, metadata=None):
            if key is None or key.id in seen_ids:
                return
            instruction = plain_instruction(key.custom_system_instruction)
            # Only this documented optional text field is prompt content. Routing
            # identifiers and the surrounding JSON are never sent as instructions.
            extra = plain_instruction((metadata or {}).get("system_instruction"))
            instruction = "\n\n".join(value for value in (instruction, extra) if value) or None
            chosen_model = model or key.model or settings.AI_MODEL
            routed_cands.append({"id": key.id, "key_id": key.id, "provider": key.provider,
                "api_key": decrypt_secret(key.api_key_encrypted), "model": chosen_model,
                "models": [chosen_model] if chosen_model else None, "base_url": key.base_url,
                "topic_id": key.topic_id, "purpose": key.purpose, "priority": key.priority,
                "route_priority": route_priority, "custom_system_instruction": instruction})
            seen_ids.add(key.id)
        if task_code:
            from app.models import AiTaskRoute
            routes = db.query(AiTaskRoute).filter_by(task_code=task_code).order_by(
                AiTaskRoute.priority.is_(None), AiTaskRoute.priority.asc(), AiTaskRoute.id.asc()).all()
            for route in routes:
                metadata = {}
                if route.custom_system_instruction:
                    try:
                        value = json.loads(route.custom_system_instruction)
                        if isinstance(value, dict):
                            metadata = value
                    except (ValueError, TypeError):
                        pass
                primary = route.ai_key_id or metadata.get("primary_key_id")
                try:
                    primary = int(primary) if primary is not None else None
                except (ValueError, TypeError):
                    primary = None
                key = key_map.get(primary) if primary is not None else next(iter(provider_map.get((route.provider or "").strip().lower(), [])), None)
                append_candidate(key, route.model, route.priority, metadata)
                backups = []
                if metadata.get("backup_key_id") is not None:
                    backups.append(metadata["backup_key_id"])
                if isinstance(metadata.get("fallback_key_ids"), list):
                    backups.extend(metadata["fallback_key_ids"])
                for key_id in backups:
                    try:
                        backup_key = key_map.get(int(key_id))
                    except (ValueError, TypeError):
                        backup_key = None
                    append_candidate(backup_key, metadata.get("backup_model"), route.priority, metadata)
                if not backups and metadata.get("backup_provider"):
                    append_candidate(next(iter(provider_map.get(str(metadata["backup_provider"]).strip().lower(), [])), None), metadata.get("backup_model"), route.priority, metadata)
        for key in keys:
            append_candidate(key)
        cands.extend(routed_cands)
    finally:
        db.close()

    if not cands:
        ai_prov = (settings.AI_PROVIDER or "gemini").strip().lower()
        if settings.AI_API_KEY and ai_prov in capable_providers:
            cands.append({
                "id": 0,
                "key_id": 0,
                "provider": settings.AI_PROVIDER,
                "api_key": settings.AI_API_KEY,
                "model": settings.AI_MODEL,
                "models": [settings.AI_MODEL],
                "base_url": None
            })
        if settings.OPENAI_API_KEY and "openai" in capable_providers and settings.AI_PROVIDER != "openai":
            cands.append({
                "id": 0, "key_id": 0, "provider": "openai",
                "api_key": settings.OPENAI_API_KEY, "model": "gpt-4o-mini", "models": ["gpt-4o-mini", "gpt-4o"], "base_url": None
            })
        if settings.ANTHROPIC_API_KEY and "anthropic" in capable_providers and settings.AI_PROVIDER != "anthropic":
            cands.append({
                "id": 0, "key_id": 0, "provider": "anthropic",
                "api_key": settings.ANTHROPIC_API_KEY, "model": "claude-3-5-sonnet-20241022", "models": ["claude-3-5-sonnet-20241022"], "base_url": None
            })
        if settings.DEEPSEEK_API_KEY and "deepseek" in capable_providers and settings.AI_PROVIDER != "deepseek":
            cands.append({
                "id": 0, "key_id": 0, "provider": "deepseek",
                "api_key": settings.DEEPSEEK_API_KEY, "model": "deepseek-chat", "models": ["deepseek-chat", "deepseek-reasoner"], "base_url": None
            })
        if getattr(settings, "GROQ_API_KEY", "") and "groq" in capable_providers and settings.AI_PROVIDER != "groq":
            cands.append({
                "id": 0, "key_id": 0, "provider": "groq",
                "api_key": settings.GROQ_API_KEY, "model": "llama-3.3-70b-versatile", "models": ["llama-3.3-70b-versatile"], "base_url": None
            })
        if getattr(settings, "OPENROUTER_API_KEY", "") and "openrouter" in capable_providers and settings.AI_PROVIDER != "openrouter":
            cands.append({
                "id": 0, "key_id": 0, "provider": "openrouter",
                "api_key": settings.OPENROUTER_API_KEY, "model": "anthropic/claude-3.5-sonnet", "models": ["anthropic/claude-3.5-sonnet"], "base_url": None
            })
        if getattr(settings, "POLLINATIONS_API_KEY", "") and "pollinations" in capable_providers and ai_prov != "pollinations":
            cands.append({
                "id": 0, "key_id": 0, "provider": "pollinations",
                "api_key": settings.POLLINATIONS_API_KEY, "model": "openai", "models": ["openai"], "base_url": "https://text.pollinations.ai/openai"
            })
        if not cands and task_code not in ("image_gen", "media_describe", "smart_crop") and "pollinations" in capable_providers:
            cands.append({
                "id": 0, "key_id": 0, "provider": "pollinations",
                "api_key": "", "model": "openai", "models": ["openai"], "base_url": "https://text.pollinations.ai/openai"
            })
    active_cands = [c for c in cands if not (c.get("key_id") and is_key_cooling_off(c["key_id"]))]
    if active_cands:
        return active_cands
    return cands


def record_key_usage(key_id: int, success: bool = True, *args, **kwargs):
    if not key_id:
        return
    if success:
        with _COOLDOWN_LOCK:
            _KEY_COOLDOWN.pop(key_id, None)
        db = SessionLocal()
        try:
            k = db.query(AiApiKey).filter_by(id=key_id).first()
            if k:
                if (k.failure_count or 0) > 0:
                    k.failure_count = 0
                k.usage_count = (k.usage_count or 0) + 1
                k.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()
    else:
        trip_circuit_breaker(key_id, cooldown_seconds=60.0)


def trip_circuit_breaker(key_id: int, cooldown_seconds: float = 60.0):
    if not key_id:
        return
    with _COOLDOWN_LOCK:
        _KEY_COOLDOWN[key_id] = time.time() + cooldown_seconds
    db = SessionLocal()
    try:
        k = db.query(AiApiKey).filter_by(id=key_id).first()
        if k:
            k.failure_count = (k.failure_count or 0) + 1
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
def dd(key_id: int) -> dict:
    """Get AI key details by ID."""
    db = SessionLocal()
    try:
        key = db.query(AiApiKey).filter(AiApiKey.id == key_id).first()
        if not key:
            raise ValueError(f"AI key with ID {key_id} not found")
        return {
            "id": key.id,
            "provider": key.provider,
            "label": key.label,
            "is_active": key.is_active,
            "created_at": key.created_at.isoformat() if key.created_at else None,
        }
    finally:
        db.close()


def find_best_ai_key(text_content: str) -> AiApiKey:
    """Find the best AI key for given text content."""
    db = SessionLocal()
    try:
        keywords = {
            "gpt": ["gpt", "openai", "chatgpt"],
            "gemini": ["gemini", "google", "gemini ai"],
            "claude": ["claude", "anthropic"],
            "llama": ["llama", "llama2", "llama3"],
        }
        text_lower = text_content.lower()
        best_key = None
        max_score = 0
        for key in db.query(AiApiKey).all():
            score = 0
            for keyword in keywords.get(key.provider.lower(), []):
                if keyword in text_lower:
                    score += 1
            if score > max_score:
                max_score = score
                best_key = key
        if not best_key:
            raise ValueError("No suitable AI key found for content")
        return best_key
    finally:
        db.close()


def get_purpose_meta(purpose: str) -> dict:
    """Get metadata for a given purpose."""
    db = SessionLocal()
    try:
        purpose_lower = purpose.lower()
        metadata = {
            "gpt": {
                "description": "OpenAI GPT models",
                "capabilities": ["text_completion", "summarization", "translation", "reasoning"],
                "limitations": ["rate_limited", "cost_based"],
            },
            "gemini": {
                "description": "Google Gemini models",
                "capabilities": ["multimodal", "reasoning", "code", "long_context"],
                "limitations": ["context_length", "safety_filters"],
            },
            "claude": {
                "description": "Anthropic Claude models",
                "capabilities": ["analysis", "summarization", "translation", "coding"],
                "limitations": ["token_window", "safety"],
            },
            "deepseek": {
                "description": "DeepSeek R1/V3 models",
                "capabilities": ["math", "reasoning", "coding", "low_cost"],
                "limitations": ["concurrency"],
            },
            "groq": {
                "description": "Groq Ultra-Fast LPU Inference",
                "capabilities": ["ultra_low_latency", "realtime_completion", "summarization"],
                "limitations": ["rate_limits"],
            },
            "openrouter": {
                "description": "OpenRouter Multi-Model Gateway",
                "capabilities": ["multi_provider_aggregation", "fallback", "high_availability"],
                "limitations": ["credits_based"],
            },
            "ollama": {
                "description": "Ollama Local Offline AI",
                "capabilities": ["offline", "zero_cost", "private_data", "airgapped"],
                "limitations": ["local_hardware_dependent"],
            },
            "pollinations": {
                "description": "Pollinations AI Free Text",
                "capabilities": ["text_completion", "summarization", "zero_key_fallback"],
                "limitations": ["rate_limited_45s_anonymous", "text_only"],
            },
        }
        return metadata.get(purpose_lower, {"error": "unknown purpose"})
    finally:
        db.close()


def is_circuit_open(key_id: int) -> bool:
    """Return whether this key is disabled by admin state or a live cooldown."""
    if is_key_cooling_off(key_id):
        return True
    db = SessionLocal()
    try:
        key = db.query(AiApiKey).filter_by(id=key_id).first()
        if not key:
            return False
        return not key.is_active
    finally:
        db.close()


def _probe_key_live(provider: str, raw_key: str, base_url: Optional[str] = None) -> tuple[bool, str]:
    prov = (provider or "gemini").strip().lower()
    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            if prov == "gemini":
                if not raw_key or not raw_key.startswith("AIza") or len(raw_key) < 20:
                    return False, "Định dạng Gemini API Key không hợp lệ"
                root = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
                if not root.startswith(("http://", "https://")):
                    root = "https://" + root
                if not root.endswith("/v1beta"):
                    root = f"{root}/v1beta"
                resp = client.get(f"{root}/models", params={"key": raw_key})
            elif prov == "pollinations":
                resp = client.get("https://text.pollinations.ai/models")
            elif prov == "ollama":
                root = (base_url or "http://localhost:11434").strip().rstrip("/")
                if not root.startswith(("http://", "https://")):
                    root = "http://" + root
                if root.endswith("/v1"):
                    root = root[:-3]
                resp = client.get(f"{root}/api/tags")
            elif prov == "anthropic":
                if not raw_key:
                    return False, "Thiếu Anthropic API Key"
                root = (base_url or "https://api.anthropic.com/v1").strip().rstrip("/")
                if not root.startswith(("http://", "https://")):
                    root = "https://" + root
                resp = client.get(
                    f"{root}/models",
                    headers={"x-api-key": raw_key, "anthropic-version": "2023-06-01"},
                )
            elif prov in ("openai", "deepseek", "openrouter", "groq", "custom", "local"):
                if not raw_key and prov != "local":
                    return False, f"Thiếu {prov.upper()} API Key"
                default_roots = {
                    "openai": "https://api.openai.com/v1",
                    "deepseek": "https://api.deepseek.com/v1",
                    "openrouter": "https://openrouter.ai/api/v1",
                    "groq": "https://api.groq.com/openai/v1",
                }
                root = (base_url or default_roots.get(prov, "https://api.openai.com/v1")).strip().rstrip("/")
                if not root.startswith(("http://", "https://")):
                    root = "http://" + root
                headers = {"Authorization": f"Bearer {raw_key}"} if raw_key else {}
                resp = client.get(f"{root}/models", headers=headers)
            else:
                return False, f"Nhà cung cấp không được hỗ trợ: {prov}"

        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            return True, f"Kết nối {prov.title()} OK ({ms}ms)"
        return False, f"HTTP {resp.status_code} ({ms}ms)"
    except httpx.TimeoutException:
        return False, "Hết thời gian kết nối (Timeout)"
    except Exception as e:
        return False, f"Lỗi kết nối: {str(e)[:120]}"


def test_ai_key(key_id: int) -> bool:
    """Test if the AI key is functional using a lightweight live HTTP probe and persist status."""
    db = SessionLocal()
    try:
        key = db.query(AiApiKey).filter_by(id=key_id).first()
        if not key or not key.is_active:
            return False
        raw_key = (decrypt_secret(key.api_key_encrypted) or "").strip()
        ok, msg = _probe_key_live(key.provider, raw_key, key.base_url)
        key.last_test_status = "success" if ok else "failed"
        key.last_test_message = msg
        db.commit()
        return ok
    except Exception:
        db.rollback()
        return False
    finally:
        db.close()


def test_gemini_api_key(api_key: str) -> bool:
    """Test if a Gemini API key is valid via fast-fail format check + lightweight live /models probe."""
    if not isinstance(api_key, str):
        return False
    cleaned = api_key.strip()
    if not cleaned.startswith("AIza") or len(cleaned) < 20:
        return False
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": cleaned},
            )
            return resp.status_code == 200
    except Exception:
        return False
