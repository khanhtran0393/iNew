import asyncio
import logging
from pathlib import Path
from typing import Dict, Any, Optional
from telethon import TelegramClient
from telethon.errors import PhoneCodeExpiredError, SessionPasswordNeededError
from app.config import PROJECT_ROOT, settings

logger = logging.getLogger("inew.telegram_login")

_login_client: Optional[TelegramClient] = None
_phone_code_hash: Optional[str] = None
_phone_number: Optional[str] = None
_need_password = False
_login_lock = asyncio.Lock()


def resolve_telegram_session_path() -> Path:
    """Share one session between login and ingestion, retaining legacy files."""
    name = Path(settings.TELEGRAM_SESSION_NAME or "ak_news_session")
    if not str(name).endswith(".session"):
        name = Path(str(name) + ".session")
    if name.is_absolute():
        return name
    canonical = settings.data_dir / name
    # Earlier login used the working directory; ingestion used a fixed name.
    # Reuse an existing session in place rather than replace an account's file.
    for candidate in (canonical, PROJECT_ROOT / name, Path.cwd() / name,
                      settings.data_dir / "telegram_session.session"):
        if candidate.is_file():
            return candidate.resolve()
    return canonical.resolve()


def get_login_status() -> Dict[str, Any]:
    return {
        "active": _login_client is not None,
        "code_sent": bool(_login_client and _phone_code_hash),
        "need_password": _need_password,
        "phone": _phone_number or "",
    }


async def _close_login_client() -> None:
    global _login_client, _phone_code_hash, _phone_number, _need_password
    client, _login_client = _login_client, None
    _phone_code_hash = _phone_number = None
    _need_password = False
    if client:
        try:
            await client.disconnect()
        except Exception:
            logger.warning("Could not disconnect the Telegram login client", exc_info=True)


async def cancel_login() -> None:
    async with _login_lock:
        await _close_login_client()


async def send_code_request(phone: str, api_id: int, api_hash: str) -> Dict[str, Any]:
    global _login_client, _phone_code_hash, _phone_number
    try:
        api_id = int(api_id)
    except (ValueError, TypeError):
        api_id = 0
    if api_id <= 0 or not (api_hash or "").strip():
        return {"ok": False, "error": "Chưa cấu hình API ID và Hash Telegram hợp lệ"}
    if not (phone or "").strip():
        return {"ok": False, "error": "Chưa nhập số điện thoại Telegram"}
    async with _login_lock:
        from app.services.telegram_ingestion import ingestion_service
        await _close_login_client()
        await ingestion_service.stop()
        try:
            session_path = resolve_telegram_session_path()
            session_path.parent.mkdir(parents=True, exist_ok=True)
            _phone_number = phone.strip()
            _login_client = TelegramClient(str(session_path), api_id, api_hash.strip())
            await asyncio.wait_for(_login_client.connect(), timeout=30)
            if await asyncio.wait_for(_login_client.is_user_authorized(), timeout=30):
                await _close_login_client()
                connected = await ingestion_service.restart()
                return {"ok": True, "already_authorized": True, "ingestion_started": connected}
            res = await asyncio.wait_for(_login_client.send_code_request(_phone_number), timeout=60)
            _phone_code_hash = res.phone_code_hash
            return {"ok": True, "code_sent": True}
        except asyncio.CancelledError:
            await _close_login_client()
            raise
        except Exception as exc:
            await _close_login_client()
            return {"ok": False, "error": str(exc) or "Hết thời gian kết nối Telegram"}


async def verify_login_code(code: str, password: Optional[str] = None) -> Dict[str, Any]:
    global _need_password
    async with _login_lock:
        if not _login_client or not _phone_code_hash:
            return {"ok": False, "error": "Chưa gửi mã xác nhận"}
        try:
            if _need_password:
                if not password:
                    return {"ok": False, "need_password": True, "error": "Hãy nhập mật khẩu xác minh hai bước Telegram"}
                await asyncio.wait_for(_login_client.sign_in(password=password), timeout=60)
            else:
                if not (code or "").strip():
                    return {"ok": False, "error": "Chưa nhập mã xác nhận Telegram"}
                try:
                    await asyncio.wait_for(_login_client.sign_in(
                        _phone_number, code.strip(), phone_code_hash=_phone_code_hash,
                    ), timeout=60)
                except SessionPasswordNeededError:
                    _need_password = True
                    if not password:
                        return {"ok": False, "need_password": True, "error": "Hãy nhập mật khẩu xác minh hai bước Telegram"}
                    await asyncio.wait_for(_login_client.sign_in(password=password), timeout=60)
            if not await asyncio.wait_for(_login_client.is_user_authorized(), timeout=30):
                return {"ok": False, "error": "Telegram chưa xác nhận phiên đăng nhập"}
        except PhoneCodeExpiredError:
            await _close_login_client()
            return {"ok": False, "error": "Mã xác nhận Telegram đã hết hạn; hãy gửi mã mới"}
        except Exception as exc:
            return {"ok": False, "need_password": _need_password,
                    "error": str(exc) or "Hết thời gian xác nhận Telegram"}

        await _close_login_client()
        from app.services.telegram_ingestion import ingestion_service
        connected = await ingestion_service.restart()
        return {"ok": True, "ingestion_started": connected}
