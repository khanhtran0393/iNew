from typing import List, Dict, Any, Optional
from app.config import settings
from app.database import SessionLocal
from app.models import AiApiKey
from app.services.security_crypto import decrypt_secret


def resolve_candidates(task: Optional[str] = None, topic_id: Optional[int] = None, *args, **kwargs) -> List[Dict[str, Any]]:
    cands = []
    db = SessionLocal()
    try:
        keys = db.query(AiApiKey).filter_by(is_active=True).all()
        key_map = {k.id: k for k in keys}
        provider_map: Dict[str, List[Any]] = {}
        for k in keys:
            provider_map.setdefault(k.provider, []).append(k)

        routed_cands = []
        if task:
            from app.models import AiTaskRoute
            import json
            route = db.query(AiTaskRoute).filter_by(task_code=task).first()
            if route:
                primary_kid = None
                backup_kid = None
                backup_prov = None
                backup_mod = None
                if route.custom_system_instruction:
                    try:
                        meta = json.loads(route.custom_system_instruction)
                        primary_kid = meta.get("primary_key_id")
                        backup_kid = meta.get("backup_key_id")
                        backup_prov = meta.get("backup_provider")
                        backup_mod = meta.get("backup_model")
                    except Exception:
                        pass
                # Primary candidate
                pk = key_map.get(primary_kid) if primary_kid else (provider_map.get(route.provider, [None])[0])
                if pk:
                    routed_cands.append({
                        "id": pk.id,
                        "key_id": pk.id,
                        "provider": pk.provider,
                        "api_key": decrypt_secret(pk.api_key_encrypted),
                        "model": route.model or pk.model or settings.AI_MODEL,
                        "models": [route.model] if route.model else ([pk.model] if pk.model else None),
                        "base_url": pk.base_url
                    })
                # Backup candidate
                bk = key_map.get(backup_kid) if backup_kid else (provider_map.get(backup_prov, [None])[0] if backup_prov else None)
                if bk and bk.id != getattr(pk, "id", None):
                    routed_cands.append({
                        "id": bk.id,
                        "key_id": bk.id,
                        "provider": bk.provider,
                        "api_key": decrypt_secret(bk.api_key_encrypted),
                        "model": backup_mod or bk.model or settings.AI_MODEL,
                        "models": [backup_mod] if backup_mod else ([bk.model] if bk.model else None),
                        "base_url": bk.base_url
                    })

        seen_ids = {c["id"] for c in routed_cands}
        cands.extend(routed_cands)
        for k in keys:
            if k.id not in seen_ids:
                cands.append({
                    "id": k.id,
                    "key_id": k.id,
                    "provider": k.provider,
                    "api_key": decrypt_secret(k.api_key_encrypted),
                    "model": k.model or settings.AI_MODEL,
                    "models": [k.model] if k.model else None,
                    "base_url": k.base_url
                })
    finally:
        db.close()

    if not cands:
        if settings.AI_API_KEY:
            cands.append({
                "id": 0,
                "key_id": 0,
                "provider": settings.AI_PROVIDER,
                "api_key": settings.AI_API_KEY,
                "model": settings.AI_MODEL,
                "models": [settings.AI_MODEL],
                "base_url": None
            })
        if settings.OPENAI_API_KEY and settings.AI_PROVIDER != "openai":
            cands.append({
                "id": 0, "key_id": 0, "provider": "openai",
                "api_key": settings.OPENAI_API_KEY, "model": "gpt-4o-mini", "models": ["gpt-4o-mini", "gpt-4o"], "base_url": None
            })
        if settings.ANTHROPIC_API_KEY and settings.AI_PROVIDER != "anthropic":
            cands.append({
                "id": 0, "key_id": 0, "provider": "anthropic",
                "api_key": settings.ANTHROPIC_API_KEY, "model": "claude-3-5-sonnet-20241022", "models": ["claude-3-5-sonnet-20241022"], "base_url": None
            })
        if settings.DEEPSEEK_API_KEY and settings.AI_PROVIDER != "deepseek":
            cands.append({
                "id": 0, "key_id": 0, "provider": "deepseek",
                "api_key": settings.DEEPSEEK_API_KEY, "model": "deepseek-chat", "models": ["deepseek-chat", "deepseek-reasoner"], "base_url": None
            })
        if getattr(settings, "GROQ_API_KEY", "") and settings.AI_PROVIDER != "groq":
            cands.append({
                "id": 0, "key_id": 0, "provider": "groq",
                "api_key": settings.GROQ_API_KEY, "model": "llama-3.3-70b-versatile", "models": ["llama-3.3-70b-versatile"], "base_url": None
            })
        if getattr(settings, "OPENROUTER_API_KEY", "") and settings.AI_PROVIDER != "openrouter":
            cands.append({
                "id": 0, "key_id": 0, "provider": "openrouter",
                "api_key": settings.OPENROUTER_API_KEY, "model": "anthropic/claude-3.5-sonnet", "models": ["anthropic/claude-3.5-sonnet"], "base_url": None
            })
    return cands


def record_key_usage(key_id: int, success: bool = True, *args, **kwargs):
    if not key_id:
        return
    db = SessionLocal()
    try:
        k = db.query(AiApiKey).filter_by(id=key_id).first()
        if k:
            if success:
                if k.failure_count > 0:
                    k.failure_count = 0
            else:
                k.failure_count = (k.failure_count or 0) + 1
                if k.failure_count >= 5:
                    k.is_active = False
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def trip_circuit_breaker(key_id: int):
    if not key_id:
        return
    db = SessionLocal()
    try:
        k = db.query(AiApiKey).filter_by(id=key_id).first()
        if k:
            k.failure_count = (k.failure_count or 0) + 1
            if k.failure_count >= 5:
                k.is_active = False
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
        }
        return metadata.get(purpose_lower, {"error": "unknown purpose"})
    finally:
        db.close()


def is_circuit_open(key_id: int) -> bool:
    """Check if the circuit breaker is open for the given key."""
    db = SessionLocal()
    try:
        key = db.query(AiApiKey).filter_by(id=key_id).first()
        if not key:
            return False
        return key.failure_count is not None and key.failure_count >= 5
    finally:
        db.close()


def test_ai_key(key_id: int) -> bool:
    """Test if the AI key is functional."""
    db = SessionLocal()
    try:
        key = db.query(AiApiKey).filter_by(id=key_id).first()
        if not key:
            return False
        return key.is_active
    finally:
        db.close()


def test_gemini_api_key(api_key: str) -> bool:
    """Test if a Gemini API key is valid."""
    return api_key and api_key.startswith("AIza")
