import logging
from typing import Optional
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from app.config import settings
from app.database import SessionLocal
from app.models import OutboxNotification, User

logger = logging.getLogger("ak_news.telegram_bot")


def setup_bot_handlers(dp: Dispatcher):
    @dp.message(Command("start"))
    @dp.message(Command("link"))
    async def cmd_start_or_link(message: types.Message):
        text = (message.text or "").strip()
        parts = text.split(maxsplit=1)
        token = parts[1].strip() if len(parts) > 1 else None

        if token:
            from app.services.staff_notify import consume_link_token, link_telegram_account
            uid = consume_link_token(token)
            if uid:
                ok = link_telegram_account(uid, message.from_user.id)
                if ok:
                    await message.answer(
                        f"✅ <b>Liên kết thành công!</b>\n"
                        f"Tài khoản biên tập viên iNew đã được kết nối với Telegram ID: <code>{message.from_user.id}</code>.\n"
                        f"Bạn sẽ nhận thông báo khi có tin tức mới hoặc bài viết được phân công.",
                        parse_mode="HTML"
                    )
                    return
            await message.answer(
                f"⚠️ Mã liên kết không hợp lệ hoặc đã hết hạn (30 phút).\n"
                f"Vui lòng tạo mã mới trong trang Tài Khoản trên giao diện iNew.",
                parse_mode="HTML"
            )
            return

        await message.answer(
            f"Chào bạn đến với iNew Editorial Bot!\n"
            f"Hệ thống tin tức và quản trị xuất bản tự động.\n"
            f"Telegram ID của bạn là: <code>{message.from_user.id}</code>",
            parse_mode="HTML"
        )

    @dp.my_chat_member()
    async def bot_group_membership_changed(update: types.ChatMemberUpdated):
        chat = update.chat
        if getattr(chat, "type", "") not in {"group", "supergroup"}:
            return
        old_status = getattr(update.old_chat_member, "status", "")
        new_status = getattr(update.new_chat_member, "status", "")
        if old_status not in {"left", "kicked"} or new_status not in {"member", "administrator", "creator", "restricted"}:
            return
        try:
            from app.services.telegram_groups import record_detected_group
            detected = record_detected_group(
                chat_id=chat.id,
                title=getattr(chat, "title", "") or "",
                username=getattr(chat, "username", None),
            )
            logger.info("Detected new Telegram editorial group #%s (%s)", detected["chat_id"], detected.get("title") or "untitled")
        except Exception:
            logger.exception("Could not persist newly detected Telegram group")


async def send_telegram_message(
    chat_id: int,
    text: str,
    parse_mode: Optional[str] = "HTML"
) -> bool:
    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        logger.debug("TELEGRAM_BOT_TOKEN not configured; skipping dispatch.")
        return False
    try:
        bot = Bot(token=token)
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode)
        except Exception as pe:
            if parse_mode:
                # Fallback to plain text if HTML parsing failed
                await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
            else:
                raise pe
        await bot.session.close()
        return True
    except Exception as e:
        logger.error(f"Failed to send Telegram message to {chat_id}: {e}")
        return False


async def dispatch_pending_outbox():
    from app.services.outbox_dispatcher import dispatch_pending_outbox as _dispatch
    return await _dispatch(check_backoff=True)
