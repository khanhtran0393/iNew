import os
import re
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

from app.config import settings
from app.database import SessionLocal
from app.models import AiUsageLog, RawPost, TopicSource
from app.services.ai_key_router import (
    resolve_candidates,
    record_key_usage,
    trip_circuit_breaker,
    TASK_CAPABILITY_MAP,
    TEXT_CAPABLE_PROVIDERS,
)
from app.services.llm_providers import complete, LLMError

logger = logging.getLogger("inew.ai_copilot")


def _topic_id_for_post(post: Optional[RawPost]) -> Optional[int]:
    if not post:
        return None
    try:
        tid = getattr(post, "topic_id", None)
        if tid:
            return int(tid)
    except Exception:
        pass
    sc_id = getattr(post, "source_channel_id", None)
    if not sc_id:
        return None
    db = SessionLocal()
    try:
        row = db.query(TopicSource).filter_by(source_channel_id=sc_id).first()
        return int(row.topic_id) if row else None
    except Exception:
        return None
    finally:
        db.close()


def _vn_day_start_utc() -> datetime:
    now_vn = datetime.now(timezone.utc) + timedelta(hours=7)
    start_vn = now_vn.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_vn - timedelta(hours=7)


def ai_usage_today(user_id: Optional[int] = None) -> Dict[str, int]:
    start = _vn_day_start_utc()
    db = SessionLocal()
    try:
        total = db.query(AiUsageLog).filter(AiUsageLog.created_at >= start).count()
        mine = 0
        if user_id:
            mine = (
                db.query(AiUsageLog)
                .filter(AiUsageLog.created_at >= start, AiUsageLog.user_id == user_id)
                .count()
            )
        return {"total": total, "mine": mine}
    finally:
        db.close()


def wrap_source(text: str, source_title: str) -> str:
    clean = re.sub(r"</?\s*nguon\s*>", "", text or "", flags=re.IGNORECASE)
    clean = clean[: settings.AI_MAX_INPUT_CHARS]
    header = f"<nguon>{source_title}</nguon>\n" if source_title else ""
    return f"{header}{clean}"


def _collect_ai_candidates(task: Optional[str] = None, topic_id: Optional[int] = None) -> List[Dict[str, Any]]:
    candidates = list(resolve_candidates(task=task, topic_id=topic_id) or [])
    task_code = (task or "").strip().lower() if task else None
    capable = TASK_CAPABILITY_MAP.get(task_code, TEXT_CAPABLE_PROVIDERS) if task_code else TEXT_CAPABLE_PROVIDERS

    seen = {((c.get("provider") or "").strip().lower(), c.get("api_key") or "") for c in candidates}
    env_specs = [
        ("gemini", getattr(settings, "GEMINI_API_KEY", ""), "gemini-2.5-flash", None),
        ("openai", getattr(settings, "OPENAI_API_KEY", ""), "gpt-4o-mini", None),
        ("anthropic", getattr(settings, "ANTHROPIC_API_KEY", ""), "claude-3-5-sonnet-20241022", None),
        ("deepseek", getattr(settings, "DEEPSEEK_API_KEY", ""), "deepseek-chat", None),
        ("groq", getattr(settings, "GROQ_API_KEY", ""), "llama-3.3-70b-versatile", None),
        ("openrouter", getattr(settings, "OPENROUTER_API_KEY", ""), "anthropic/claude-3.5-sonnet", None),
        ("pollinations", getattr(settings, "POLLINATIONS_API_KEY", ""), "openai", "https://text.pollinations.ai/openai"),
    ]
    for prov, key_val, model_name, base_url in env_specs:
        if key_val and prov in capable and (prov, key_val) not in seen:
            item = {"key_id": 0, "provider": prov, "api_key": key_val, "model": model_name}
            if base_url:
                item["base_url"] = base_url
            candidates.append(item)
            seen.add((prov, key_val))

    if task_code not in ("image_gen", "media_describe", "smart_crop") and "pollinations" in capable:
        if not any((c.get("provider") or "").strip().lower() == "pollinations" for c in candidates):
            candidates.append({
                "key_id": 0,
                "provider": "pollinations",
                "api_key": getattr(settings, "POLLINATIONS_API_KEY", "") or "",
                "model": "openai",
                "base_url": "https://text.pollinations.ai/openai",
            })
    return candidates


def _log_copilot_usage(
    user_id: Optional[int],
    provider: str,
    model: str,
    task: str,
    key_id: Optional[int],
    input_chars: int,
    output_chars: int,
) -> None:
    db = SessionLocal()
    try:
        log = AiUsageLog(
            user_id=user_id,
            provider=provider or "unknown",
            model=model or "default",
            task=task or "rewrite",
            action=task or "rewrite",
            ai_key_id=key_id or None,
            status="done",
            success=True,
            input_chars=input_chars,
            output_chars=output_chars,
        )
        db.add(log)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


async def _complete_with_fallback(
    candidates: List[Dict[str, Any]],
    prompt: str,
    max_tokens: int = 2048,
    image_path: Optional[str] = None,
    task: str = "rewrite",
    user_id: Optional[int] = None,
    **kwargs
) -> str:
    errors = []
    for cand in candidates:
        try:
            res = await complete(
                provider=cand["provider"],
                api_key=cand["api_key"],
                model=cand.get("model"),
                prompt=prompt,
                max_tokens=max_tokens,
                base_url=cand.get("base_url"),
                image_path=image_path,
                **kwargs
            )
            if cand.get("key_id"):
                record_key_usage(cand["key_id"], success=True)
            if res:
                _log_copilot_usage(
                    user_id=user_id,
                    provider=cand.get("provider") or "unknown",
                    model=cand.get("model") or "default",
                    task=task,
                    key_id=cand.get("key_id"),
                    input_chars=len(prompt or ""),
                    output_chars=len(res or ""),
                )
            return res
        except Exception as e:
            errors.append(f"{cand.get('provider')}: {e}")
            if cand.get("key_id"):
                trip_circuit_breaker(cand["key_id"], cooldown_seconds=60.0)
            continue
    if errors:
        logger.warning(f"All AI candidates failed: {' | '.join(errors)}")
    return ""


def _parse_json_markdown(res: str) -> Dict[str, str]:
    """
    Robust 7-stage parser for LLM title/summary JSON output:
    1. Case-insensitive markdown fence stripping (including unclosed/truncated fences).
    2. Outermost JSON {...} block extraction if wrapped in conversational text.
    3. Trailing comma cleanup before closing braces/brackets.
    4. Direct JSON parsing.
    5. Regex extraction of 'title' and 'summary' fields if JSON decode failed.
    6. Line-by-line fallback text extraction discarding braces and code fences.
    7. Length bound clipping (title: 100, summary: 300).
    """
    if not res:
        return {"title": "", "summary": ""}

    clean_res = res.strip()

    # 1. Strip markdown fences (case-insensitive, optional language tag, handle truncated/unclosed fence)
    m = re.search(r"```(?:json)?\s*([\s\S]*?)(?:```|$)", clean_res, flags=re.IGNORECASE)
    if m and m.group(1).strip():
        clean_res = m.group(1).strip()

    # 2. If conversational text surrounds JSON, try finding outermost {...}
    if not clean_res.startswith("{"):
        start = clean_res.find("{")
        end = clean_res.rfind("}")
        if start != -1 and end > start:
            clean_res = clean_res[start:end+1].strip()

    # 3. Clean trailing commas before closing braces/brackets
    clean_json_str = re.sub(r",\s*([}\]])", r"\1", clean_res)

    # 4. Attempt direct JSON parse
    try:
        parsed = json.loads(clean_json_str)
        if isinstance(parsed, dict):
            return {
                "title": str(parsed.get("title", "")).strip()[:100],
                "summary": str(parsed.get("summary", "")).strip()[:300]
            }
    except Exception:
        pass

    # 5. Regex extraction of 'title' and 'summary' fields if json.loads failed (e.g. truncated)
    title_m = re.search(r'["\']title["\']\s*:\s*["\']([^"\'\\]*(?:\\.[^"\'\\]*)*)', clean_res, flags=re.IGNORECASE)
    summary_m = re.search(r'["\']summary["\']\s*:\s*["\']([^"\'\\]*(?:\\.[^"\'\\]*)*)', clean_res, flags=re.IGNORECASE)
    if title_m or summary_m:
        t = title_m.group(1).strip() if title_m else ""
        s = summary_m.group(1).strip() if summary_m else ""
        return {"title": t[:100], "summary": s[:300]}

    # 6. Fallback line-by-line parsing
    lines = [
        ln.strip() for ln in clean_res.split("\n")
        if ln.strip() and not ln.strip().startswith("```") and ln.strip() not in ("{", "}", "[", "]")
    ]
    title = ""
    summary_parts = []
    for ln in lines:
        if re.match(r"^(?:TIÊU ĐỀ|Title)\s*:\s*", ln, flags=re.IGNORECASE):
            title = re.sub(r"^(?:TIÊU ĐỀ|Title)\s*:\s*", "", ln, flags=re.IGNORECASE).strip()
        elif re.match(r"^(?:TÓM TẮT|Summary)\s*:\s*", ln, flags=re.IGNORECASE):
            summary_parts.append(re.sub(r"^(?:TÓM TẮT|Summary)\s*:\s*", "", ln, flags=re.IGNORECASE).strip())
        elif not title:
            title = ln
        else:
            summary_parts.append(ln)

    summary = " ".join(summary_parts).strip()
    return {"title": title[:100], "summary": summary[:300]}


async def generate_title_summary(text: str, language: str = "vi") -> Dict[str, str]:
    """
    Generate a title and summary from source text using AI.
    Returns dict with 'title' and 'summary' keys.
    """
    lang_name_map = {
        "vi": "Tiếng Việt",
        "en": "English",
        "ko": "한국어 (Tiếng Hàn)",
        "ja": "日本語 (Tiếng Nhật)",
        "zh": "中文 (Tiếng Trung)",
        "th": "ไทย (Tiếng Thái)",
        "id": "Bahasa Indonesia",
        "fr": "Français (Tiếng Pháp)",
        "de": "Deutsch (Tiếng Đức)",
        "es": "Español (Tiếng Tây Ban Nha)"
    }
    lang_label = lang_name_map.get(language.lower(), "Tiếng Việt")

    system_prompt = f"""Bạn là chuyên gia biên tập báo chí. Hãy đọc nội dung tin tức sau và tạo:
1. TIÊU ĐỀ: Ngắn gọn, hấp dẫn, nắm bắt ý chính (tối đa 100 ký tự)
2. TÓM TẮT: 2-3 câu tóm gọn nội dung cốt lõi (tối đa 300 ký tự)

Ngôn ngữ đầu ra: {lang_label}
Định dạng JSON: {{"title": "...", "summary": "..."}}"""

    candidates = _collect_ai_candidates("rewrite")
    if not candidates:
        return {"title": "Chưa cấu hình API key AI", "summary": "Vui lòng vào mục Cài đặt AI để thêm key (Google Gemini, OpenAI, Claude hoặc DeepSeek)."}

    prompt_full = f"{system_prompt}\n\nNỘI DUNG NGUỒN:\n{text}"
    res = await _complete_with_fallback(candidates, prompt_full, max_tokens=512, task="rewrite")
    if not res:
        return {"title": "Lỗi kết nối AI", "summary": "Không thể kết nối tới các nhà cung cấp AI đã cấu hình."}

    return _parse_json_markdown(res)


async def post_text_for_ai(post_id: int) -> str:
    db = SessionLocal()
    try:
        post = db.query(RawPost).filter_by(id=post_id).first()
        if not post:
            return ""
        stitle = post.source_channel.title if post.source_channel else ""
        return wrap_source(post.article_text or post.edited_text or post.original_text or "", stitle)
    finally:
        db.close()


def get_length_instruction(script_length: str, custom_minutes: float = 1.0) -> str:
    if script_length == "shorts_60s":
        return (
            "- THỜI LƯỢNG MỤC TIÊU: Dưới 60 giây (tương đương 130 - 150 từ nói).\n"
            "- CẤU TRÚC BẮT BUỘC:\n"
            "  + HOOK (3 - 5 giây đầu): 1 câu mở đầu giật gân, trực diện, kích thích tò mò giữ chân người xem.\n"
            "  + THÂN BÀI (40 - 45 giây): Nhịp điệu dứt khoát, câu ngắn dưới 15 từ, tối ưu phát thanh, loại bỏ râu ria.\n"
            "  + KÊU GỌI HÀNH ĐỘNG (5 - 10 giây): Câu hỏi tranh luận hoặc kêu gọi đăng ký kênh."
        )
    elif script_length == "youtube_3_5m":
        return (
            "- THỜI LƯỢNG MỤC TIÊU: 3 đến 5 phút (khoảng 550 - 750 từ).\n"
            "- CẤU TRÚC BẮT BUỘC:\n"
            "  + Mở đầu hấp dẫn đặt vấn đề (30 giây).\n"
            "  + Thân bài chia thành 3 luận điểm sâu sắc có số liệu, dẫn chứng thực tế.\n"
            "  + Lời bình kết luận, dự báo xu hướng tương lai và câu hỏi mở cho khán giả."
        )
    elif script_length == "podcast_10_15m":
        return (
            "- THỜI LƯỢNG MỤC TIÊU: 10 đến 15 phút (khoảng 1500 - 2200 từ).\n"
            "- CẤU TRÚC BẮT BUỘC: Phong cách Podcast / Phát thanh trò chuyện chuyên sâu, mượt mà, sâu sắc, chia làm 5 phần:\n"
            "  1. Lời chào & Đặt vấn đề nóng hổi.\n"
            "  2. Bối cảnh nguồn cơn và dòng sự kiện.\n"
            "  3. Mổ xẻ bản chất đa chiều (Luận điểm 1, Luận điểm 2, Luận điểm 3).\n"
            "  4. Tác động kinh tế, xã hội và dự báo tương lai.\n"
            "  5. Thông điệp kết thúc và góc nhìn suy ngẫm."
        )
    else:
        mins = max(0.5, float(custom_minutes or 1.0))
        target_words = int(mins * 140)
        return (
            f"- THỜI LƯỢNG MỤC TIÊU: Khoảng {mins} phút (tương đương khoảng {target_words} từ nói, tốc độ ~140 từ/phút).\n"
            f"- CẤU TRÚC BẮT BUỘC: Phân bổ hợp lý tỷ lệ Mở bài (15%) - Thân bài chi tiết (70%) - Kết luận (15%), phù hợp phát thanh mượt mà."
        )


def get_headline_style_name(style_code: str) -> str:
    styles = {
        "sensational": "Giật gân thu hút, đánh mạnh vào cảm xúc và sự tò mò",
        "serious": "Thời sự nghiêm túc, chuẩn mực thông tấn chính thống",
        "curiosity": "Kích thích tò mò, mở ra bí mật hoặc câu hỏi chưa lời giải",
        "question": "Dạng câu hỏi trực diện thôi thúc người xem tìm câu trả lời",
        "seo": "Chuẩn SEO tối ưu tìm kiếm trên Google/YouTube, chứa từ khóa nóng"
    }
    return styles.get(style_code, "Hấp dẫn, thời sự và chuẩn xác")


async def generate_integrated_script(
    text: str,
    language: str = "vi",
    script_length: str = "shorts_60s",
    custom_minutes: float = 1.0,
    headline_style: str = "sensational",
    aspect_ratio: str = "9:16",
    user_id: Optional[int] = None
) -> str:
    """
    Sinh kịch bản phát thanh/video kết hợp 5W1H + Tháp Ngược + 4 Mức độ dài + 5 Kiểu Tít + Tỉ lệ khung hình.
    """
    lang_name_map = {
        "vi": "Tiếng Việt",
        "en": "English",
        "ko": "한국어 (Tiếng Hàn)",
        "ja": "日本語 (Tiếng Nhật)",
        "zh": "中文 (Tiếng Trung)",
        "th": "ไทย (Tiếng Thái)",
        "id": "Bahasa Indonesia",
        "fr": "Français (Tiếng Pháp)",
        "de": "Deutsch (Tiếng Đức)",
        "es": "Español (Tiếng Tây Ban Nha)"
    }
    lang_label = lang_name_map.get(language.lower(), "Tiếng Việt")
    length_instruction = get_length_instruction(script_length, custom_minutes)
    headline_instruction = get_headline_style_name(headline_style)

    system_prompt = f"""Bạn là Tổng biên tập và Chuyên gia biên kịch video/phát thanh hàng đầu.
Nhiệm vụ của bạn là chuyển hóa nội dung tin tức nguồn thành một KỊCH BẢN BIÊN TẬP HOÀN CHỈNH bằng ngôn ngữ: {lang_label}.

QUY TẮC CỐT LÕI BẮT BUỘC PHẢI KẾT HỢP:
1. 📑 BÓC TÁCH 5W1H:
   - Trích xuất nhanh 6 yếu tố cốt lõi: Who (Ai), What (Việc gì), Where (Ở đâu), When (Khi nào), Why (Tại sao), How (Thế nào).
2. ✍️ CẤU TRÚC MÔ HÌNH THÁP NGƯỢC (Inverted Pyramid):
   - Đưa ngay thông tin quan trọng nhất và diễn biến nóng hổi lên Sa-pô và đoạn mở đầu.
   - Các chi tiết bổ trợ, bối cảnh phụ nằm ở phía sau.
3. ⏱️ ĐỘ DÀI KỊCH BẢN:
{length_instruction}
4. 🏷️ TIÊU ĐỀ BÁO CHÍ:
   - Đề xuất 5 phương án tiêu đề khác nhau theo phong cách: {headline_instruction}.
5. 📐 ĐỊNH DẠNG KHUNG HÌNH MỤC TIÊU:
   - Khung hình: {aspect_ratio} (định hướng gợi ý bố cục trực quan phù hợp).

YÊU CẦU ĐỊNH DẠNG ĐẦU RA (Rõ ràng, chuyên nghiệp, dễ sử dụng):

# 🏷️ 5 GỢI Ý TIÊU ĐỀ ({headline_instruction})
1. [Tiêu đề 1]
2. [Tiêu đề 2]
3. [Tiêu đề 3]
4. [Tiêu đề 4]
5. [Tiêu đề 5]

---
# 📑 TỔNG HỢP 5W1H & SA-PÔ CỐT LÕI
- **Ai (Who):** ...
- **Việc gì (What):** ...
- **Ở đâu (Where):** ...
- **Khi nào (When):** ...
- **Tại sao (Why):** ...
- **Như thế nào (How):** ...
- **Sa-pô (Lead tháp ngược):** [Đoạn tóm tắt mở đầu gói gọn bản chất sự kiện]

---
# 🎙️ LỜI BÌNH KỊCH BẢN VOICE-OVER (SẴN SÀNG CHO PHÁT THANH / TTS)
[Toàn bộ lời bình đọc liên tục, câu ngắn gọn, không chứa ký tự lạ, viết rõ từ viết tắt như UBND thành Ủy ban nhân dân, TP.HCM thành Thành phố Hồ Chí Minh, viết rõ số thành chữ nếu cần để máy đọc mượt mà]

---
# 🔖 HASHTAGS ĐỀ XUẤT
#tintuc #thoisu ...
"""

    candidates = _collect_ai_candidates("auto_video")
    if not candidates:
        return "Chưa cấu hình API key AI. Vui lòng vào mục Cài đặt AI để thêm key (Google Gemini, OpenAI, Claude hoặc DeepSeek)."

    prompt_full = f"{system_prompt}\n\nNỘI DUNG NGUỒN CẦN XỬ LÝ:\n{text}"
    max_tokens = 4096 if script_length in ("podcast_10_15m", "custom") else 2048
    res = await _complete_with_fallback(candidates, prompt_full, max_tokens=max_tokens, task="auto_video", user_id=user_id)
    return res or "Lỗi kết nối tới nhà cung cấp AI."


def _parse_scenes_from_structured_script(text: str, aspect_ratio: str = "9:16") -> List[Dict[str, Any]]:
    """Trích xuất phân cảnh trực tiếp và chính xác từ kịch bản có sẵn cấu trúc LỜI BÌNH và HÌNH ẢNH GỢI Ý."""
    import re
    blocks = re.split(r'\n(?=\s*\*\*\[|\s*\*\s*\*\*Cảnh|\s*\*\*Cảnh)', text)
    scenes = []
    for idx, blk in enumerate(blocks):
        lb = re.search(r'LỜI BÌNH[\:\*]+\s*(.+?)(?=\n\s*\*|\Z)', blk, re.DOTALL | re.IGNORECASE)
        ha = re.search(r'HÌNH ẢNH GỢI Ý[\:\*]+\s*(.+?)(?=\n\s*\*|\Z)', blk, re.DOTALL | re.IGNORECASE)
        if lb or ha:
            speech = lb.group(1).strip() if lb else ''
            speech = re.sub(r'[\*_]+', '', speech).strip()
            visual = ha.group(1).strip() if ha else ''
            visual = re.sub(r'[\*_]+', '', visual).strip()
            time_m = re.search(r'\[([0-9\-]+s?)\]', blk)
            ts = time_m.group(1) if time_m else f"Scene {len(scenes) + 1}"
            scenes.append({
                "scene_id": len(scenes) + 1,
                "timestamp_estimate": ts,
                "spoken_text": speech,
                "scene_description": visual,
                "ai_prompt": f"Cinematic documentary editorial photojournalism: {visual}. 8k, aspect ratio {aspect_ratio}, ultra-realistic, natural lighting, no text, no watermark, no logo."
            })
    return scenes


async def analyze_script_scenes(
    script_text: str,
    aspect_ratio: str = "9:16",
    user_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """
    Phân tích kịch bản thành các phân cảnh trực quan (Scene Breakdown).
    Mỗi cảnh có prompt tiếng Anh để vẽ ảnh AI theo đúng tỷ lệ khung hình.
    ƯU TIÊN sử dụng trực tiếp các mục 'HÌNH ẢNH GỢI Ý' có sẵn trong kịch bản đề xuất.
    """
    # 1. Ưu tiên trích xuất trực tiếp nếu kịch bản đã có sẵn cấu trúc HÌNH ẢNH GỢI Ý / LỜI BÌNH
    if "HÌNH ẢNH GỢI Ý" in script_text or "LỜI BÌNH" in script_text:
        direct_scenes = _parse_scenes_from_structured_script(script_text, aspect_ratio)
        if direct_scenes:
            return direct_scenes
    system_prompt = f"""Bạn là Đạo diễn hình ảnh và Giám đốc nghệ thuật (Art Director) chuyên nghiệp.
Hãy đọc kỹ kịch bản sau và phân tách thành danh sách các phân cảnh hình ảnh minh họa trải dài theo mạch nội dung.

Tỉ lệ khung hình mục tiêu: {aspect_ratio}.

QUY TẮC CỐT LÕI VỀ HÌNH ẢNH GỢI Ý:
1. Nếu trong kịch bản đầu vào ĐÃ CÓ SẴN các mục "HÌNH ẢNH GỢI Ý" (hoặc Visual suggestions, mô tả hình ảnh), bạn BẮT BUỘC PHẢI ƯU TIÊN SỬ DỤNG TRỰC TIẾP các gợi ý hình ảnh đó làm "scene_description".
2. Từ "scene_description", bạn chuyển dịch và tối ưu hóa thành "ai_prompt" bằng tiếng Anh chi tiết, phong cách nhiếp ảnh phóng sự tài liệu chuẩn điện ảnh (cinematic editorial photojournalism) để tạo ảnh AI chất lượng cao.
3. Ghép nối chính xác 1-1 giữa "spoken_text" (lời đọc thoại của phân cảnh đó) và "scene_description" (hình ảnh gợi ý tương ứng).

YÊU CẦU BẮT BUỘC:
Trả về ĐÚNG VÀ DUY NHẤT một mảng JSON nằm trong khối ```json ... ``` theo cấu trúc:
[
  {{
    "scene_id": 1,
    "timestamp_estimate": "00:00 - 00:08",
    "spoken_text": "Câu văn hoặc lời bình thoại trong phân cảnh này",
    "scene_description": "Mô tả ngắn gọn bằng tiếng Việt cảnh quay trực quan (lấy trực tiếp từ HÌNH ẢNH GỢI Ý của kịch bản)",
    "ai_prompt": "Detailed cinematic editorial photojournalism prompt in English, ultra-realistic, natural lighting, professional photography, 8k, aspect ratio {aspect_ratio}, no text, no watermark, no logo"
  }}
]
"""
    candidates = _collect_ai_candidates("video_summary")
    if not candidates:
        return []

    prompt_full = f"{system_prompt}\n\nKỊCH BẢN ĐẦU VÀO:\n{script_text}"
    raw = await _complete_with_fallback(candidates, prompt_full, max_tokens=3000, task="video_summary", user_id=user_id)
    if not raw:
        return []

    # Extract JSON array
    try:
        json_candidate = None
        match = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", raw, re.IGNORECASE)
        if match:
            json_candidate = match.group(1)
        else:
            match2 = re.search(r"(\[[\s\S]*?\])", raw)
            if match2:
                json_candidate = match2.group(1)
        if json_candidate:
            cleaned_json = re.sub(r",\s*([}\]])", r"\1", json_candidate)
            parsed = json.loads(cleaned_json)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
    except Exception as e:
        logger.warning(f"Failed to parse scenes JSON: {e}. Raw: {raw[:200]}")
    return []


async def run_ai_action(action: str, text: str, user_id: Optional[int] = None, **kwargs) -> str:
    """Xử lý các thao tác AI truyền thống hoặc mở rộng."""
    if action == "integrated_script":
        return await generate_integrated_script(
            text=text,
            language=kwargs.get("language", "vi"),
            script_length=kwargs.get("script_length", "shorts_60s"),
            custom_minutes=kwargs.get("custom_minutes", 1.0),
            headline_style=kwargs.get("headline_style", "sensational"),
            aspect_ratio=kwargs.get("aspect_ratio", "9:16"),
            user_id=user_id
        )

    prompts = {
        "translate": "Bạn là biên tập viên quốc tế chuyên nghiệp. Hãy dịch toàn bộ nội dung sau sang tiếng Việt chuẩn văn phong báo chí hiện đại, mượt mà và chính xác thuật ngữ:\n\n",
        "summarize": "Hãy tóm tắt ngắn gọn bài báo sau theo mô hình 5W1H (Who - What - Where - When - Why - How) thành các ý rõ ràng, súc tích:\n\n",
        "rewrite": "Hãy viết lại bài báo sau theo mô hình Tháp Ngược chuẩn báo chí (thông tin quan trọng nhất đặt lên đầu, tiếp theo là diễn biến chi tiết và bối cảnh phụ):\n\n",
        "headlines": "Hãy tạo 5 gợi ý tiêu đề (Headline) thật hấp dẫn, giật tít thu hút người đọc nhưng đúng sự thật, chuẩn SEO và văn phong báo chí cho bài sau:\n\n",
        "video_script": "Bạn là biên kịch video ngắn chuyên nghiệp. Hãy viết kịch bản voice-over súc tích, hấp dẫn cho video (khoảng 100-150 từ) gồm Hook mở đầu, Lời bình cốt lõi và Kêu gọi theo dõi cho nội dung sau:\n\n",
        "script": "Bạn là biên kịch video ngắn TikTok/Shorts/Reels. Hãy viết kịch bản voice-over dưới 60 giây (khoảng 130-150 từ) gồm Hook, Thân bài và Kêu gọi hành động (CTA) kèm hashtag từ bài sau:\n\n",
        "script_long": "Bạn là biên kịch video phân tích YouTube chuyên sâu (3 - 5 phút). Hãy viết kịch bản chi tiết gồm Mở đầu, 3 Luận điểm lớn có dẫn chứng, Lời bình kết từ bài sau:\n\n",
        "deep_dive_15min": "Bạn là chuyên gia phân tích bình luận thời sự và biên kịch Podcast/Radio hàng đầu. Hãy chuyển hóa nội dung bài viết sau thành một KỊCH BẢN PHÁT THANH / BÌNH LUẬN CHUYÊN SÂU có thời lượng khoảng 10-15 PHÚT (tương đương khoảng 1500-2200 từ, tốc độ đọc ~150-160 từ/phút).\n\nYÊU CẦU CẤU TRÚC CHI TIẾT:\n1. PHẦN 1: LỜI CHÀO & ĐẶT VẤN ĐỀ (Khoảng 1-2 phút): Hook gây ấn tượng, nêu bật vì sao sự kiện này quan trọng và đáng chú ý ngay lúc này.\n2. PHẦN 2: BỐI CẢNH LỊCH SỬ & NGUỒN CƠN (Khoảng 2-3 phút): Xâu chuỗi dòng sự kiện, diễn biến từ đầu dẫn tới tình huống hiện tại.\n3. PHẦN 3: PHÂN TÍCH ĐA CHIỀU & MỔ XẺ BẢN CHẤT (Khoảng 4-6 phút cho 10-15 phút dài):\n   - Luận điểm 1: Diễn biến cốt lõi, số liệu cụ thể và các phát ngôn chính thức.\n   - Luận điểm 2: Tác động trực tiếp đến đời sống, kinh tế, xã hội hoặc các bên liên quan.\n   - Luận điểm 3: Góc nhìn đối lập, rủi ro tiềm ẩn và các tranh luận chưa giải quyết.\n4. PHẦN 4: TÁC ĐỘNG KINH TẾ - XÃ HỘI & DỰ BÁO (Khoảng 2-3 phút): Phân tích lan tỏa, xu hướng dài hạn, kịch bản tốt/xấu.\n5. PHẦN 5: LỜI KẾT & GÓC NHÌN SUY NGÃM (Khoảng 1 phút): Tóm gọn thông điệp cốt lõi, để lại câu hỏi mở hoặc suy tư cho người nghe.\n\nPHONG CÁCH NGÔN NGỮ:\n- Chuyên nghiệp, sâu sắc, khách quan, có chiều sâu phân tích (không suồng sã, không chủ quan).\n- Dùng ngôn ngữ phát thanh tự nhiên: câu văn trôi chảy, ngắt nghỉ hợp lý, từ nối mượt mà cho TTS đọc.\n- Viết HOÀN TOÀN các từ viết tắt (VD: UBND -> Ủy ban nhân dân, TP.HCM -> Thành phố Hồ Chí Minh, km/h -> kilômét mỗi giờ, tr -> triệu, tỉ -> tỷ...).\n- Tránh lặp từ, tránh câu quá dài, ưu tiên câu chủ động.\n\nĐỊNH DẠNG XUẤT RA: Văn bản thuần túy, không markdown, không bullet point, các đoạn cách nhau bằng dòng trống để TTS hiểu ngắt đoạn.\n\nNội dung bài viết:\n\n",
        "social": "Hãy viết lại bài báo sau thành bài đăng Facebook/Telegram ngắn gọn, hấp dẫn kèm hashtag:\n\n",
        "polish_broadcast": "Bạn là chuyên gia phát thanh. Hãy biên tập lại đoạn văn sau sao cho tối ưu tuyệt đối cho giọng đọc AI (TTS) phát âm mượt mà: viết rõ toàn bộ từ viết tắt (UBND, TP.HCM, km/h, tr, tỉ...), ngắt câu tự nhiên có dấu câu hợp lý:\n\n",
        "verify": "Bạn là chuyên gia kiểm chứng thông tin (Fact-Checking) và đối chiếu nguồn tin báo chí chuyên nghiệp. Hãy kiểm tra tính xác thực, độ tin cậy của các tuyên bố, số liệu, trích dẫn và nguồn tin trong bài viết sau. Đánh giá mức độ xác thực, phát hiện các chi tiết mâu thuẫn hoặc có nguy cơ sai lệch (misinformation), và đưa ra khuyến nghị kiểm chứng độc lập:\n\n",
        "smart_crop": "Bạn là chuyên gia thị giác máy tính và biên tập hình ảnh (Smart Crop & Visual Framing). Hãy phân tích tiêu điểm thị giác (focal point), các vùng đáng chú ý (salient regions), chủ thể chính và đề xuất tỷ lệ / tọa độ cắt ảnh tối ưu (16:9 ngang, 9:16 dọc, 1:1 vuông) để đảm bảo chủ thể luôn ở vị trí trung tâm, không bị cắt cụt và giữ bố cục nhiếp ảnh chuẩn báo chí cho nội dung sau:\n\n",
        "media_describe": "Bạn là biên tập viên ảnh và thị giác máy tính của tòa soạn báo. Hãy phân tích hình ảnh/media được cung cấp và trích xuất thông tin theo cấu trúc chuẩn:\n- MÔ TẢ HÌNH ẢNH: (Mô tả chi tiết bối cảnh, sự kiện, con người, hành động)\n- TRÍCH XUẤT CHỮ (OCR): (Liệt kê toàn bộ văn bản, số, biển hiệu, chữ viết trong ảnh; ghi 'Không phát hiện' nếu không có chữ)\n- CHI TIẾT BÁO CHÍ: (Trang phục, biểu tượng, địa danh nhận diện được)\n- CHÚ THÍCH ĐỀ XUẤT (CAPTION): (Một câu chú thích ngắn gọn, chuyên nghiệp chuẩn văn phong báo chí)\n\n",
        "image_describe": "Bạn là biên tập viên ảnh và thị giác máy tính của tòa soạn báo. Hãy phân tích hình ảnh/media được cung cấp và trích xuất thông tin theo cấu trúc chuẩn:\n- MÔ TẢ HÌNH ẢNH: (Mô tả chi tiết bối cảnh, sự kiện, con người, hành động)\n- TRÍCH XUẤT CHỮ (OCR): (Liệt kê toàn bộ văn bản, số, biển hiệu, chữ viết trong ảnh; ghi 'Không phát hiện' nếu không có chữ)\n- CHI TIẾT BÁO CHÍ: (Trang phục, biểu tượng, địa danh nhận diện được)\n- CHÚ THÍCH ĐỀ XUẤT (CAPTION): (Một câu chú thích ngắn gọn, chuyên nghiệp chuẩn văn phong báo chí)\n\n"
    }
    prompt_prefix = prompts.get(action, "Phân tích bài viết sau:\n\n")

    task_code = action if action in ("rewrite", "verify", "auto_video", "smart_crop", "image_gen", "media_describe", "video_summary") else "rewrite"
    candidates = _collect_ai_candidates(task_code)
    if not candidates:
        return "Chưa cấu hình API key AI. Vui lòng vào mục Cài đặt AI để thêm key."

    res = await _complete_with_fallback(candidates, f"{prompt_prefix}{text}", max_tokens=2048, task=task_code, user_id=user_id)
    return res or "Lỗi kết nối tới nhà cung cấp AI."


async def describe_media(
    media_path: Optional[str] = None,
    prompt: Optional[str] = None,
    action: str = "media_describe",
    user_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    Multimodal Vision/OCR analysis for media items (images, infographics, photos).
    Extracts visual descriptions, text via OCR, significant journalistic details,
    and recommended photo captions.
    """
    has_real_file = bool(media_path and os.path.isfile(media_path))
    candidates = _collect_ai_candidates("media_describe")
    if not candidates and not has_real_file:
        candidates = _collect_ai_candidates()
    if not candidates and has_real_file:
        msg = "Chưa có tài khoản AI hỗ trợ đọc ảnh (Vision/OCR). Vui lòng cấu hình Gemini, OpenAI, Anthropic hoặc OpenRouter trong Cài đặt AI."
        return {
            "ok": False,
            "success": False,
            "action": action,
            "media_path": media_path,
            "description": msg,
            "result": msg,
            "status": "failed"
        }

    default_instruction = (
        "Bạn là biên tập viên ảnh và chuyên gia thị giác máy tính (Vision/OCR) của tòa soạn báo. "
        "Hãy phân tích kỹ lưỡng hình ảnh sau và trả lời bằng tiếng Việt theo cấu trúc chuẩn:\n"
        "MÔ TẢ HÌNH ẢNH: (Mô tả chi tiết 2-3 câu về bối cảnh, sự kiện, con người, hành động chính)\n"
        "TRÍCH XUẤT CHỮ (OCR): (Liệt kê toàn bộ văn bản, số, biển hiệu, chữ viết trong ảnh; ghi 'Không phát hiện chữ' nếu không có)\n"
        "CHI TIẾT ĐÁNG CHÚ Ý: (Trang phục, địa danh, biểu tượng, logo, cờ, thời tiết...)\n"
        "CHÚ THÍCH ĐỀ XUẤT: (1 câu chú thích ảnh chuẩn văn phong báo chí hiện đại)"
    )
    full_prompt = (prompt or "").strip()
    if full_prompt:
        combined_prompt = f"{default_instruction}\n\nYêu cầu bổ sung của biên tập viên: {full_prompt}"
    else:
        combined_prompt = default_instruction

    res = await _complete_with_fallback(
        candidates=candidates,
        prompt=combined_prompt,
        max_tokens=2048,
        image_path=media_path,
        task="media_describe",
        user_id=user_id,
    )
    if not res:
        msg = "Không thể phân tích tệp media bằng AI. Vui lòng kiểm tra lại cấu hình API key cho nhiệm vụ 'media_describe'."
        return {
            "ok": False,
            "success": False,
            "action": action,
            "media_path": media_path,
            "description": msg,
            "result": msg,
            "status": "failed"
        }

    return {
        "ok": True,
        "success": True,
        "action": action,
        "media_path": media_path,
        "description": res,
        "result": res,
        "status": "completed"
    }
