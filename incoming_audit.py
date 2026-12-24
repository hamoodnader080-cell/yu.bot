"""One inbound audit handler, including updates consumed by conversation handlers."""
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import config
import database as db
from security import redact

logger = logging.getLogger(__name__)
_LOGIN_PROMPT = re.compile(r"كلمة.{0,20}مرور|رمز.{0,20}تحقق|password|\bOTP\b", re.I | re.S)
_KEY = re.compile(r"\bYU-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}\b", re.I)


def audit_text(value):
    return _KEY.sub("[كود تفعيل مخفي]", redact(value or ""))


def sensitive_input(message, context):
    data = context.user_data or {}
    if data.get("active_flow") == "SIS_LOGIN" or data.get("sis_pending"):
        return True
    reply = getattr(message, "reply_to_message", None)
    sender = getattr(reply, "from_user", None)
    return bool(sender and sender.is_bot and _LOGIN_PROMPT.search(getattr(reply, "text", "") or ""))


async def audit_incoming_update(update, context):
    """Best effort: an unavailable audit destination must not block user actions."""
    try:
        destination = db.get_setting("log_channel_id", config.LOG_CHANNEL_ID)
        if not destination:
            return
        message = update.effective_message
        chat = update.effective_chat
        if chat and str(chat.id) == str(destination):
            return  # Never echo the log channel's own messages back into itself.
        user = update.effective_user
        query = update.callback_query
        if not query and user and user.is_bot:
            return
        target = int(destination) if str(destination).lstrip("-").isdigit() else destination
        uid = user.id if user else None
        name = audit_text(user.full_name)[:200] if user else "بدون مستخدم ظاهر"
        username = f" (@{user.username})" if user and user.username else ""
        header = f"📥 وارد للبوت\n👤 {name}{username}\n🆔 المستخدم: {uid or 'غير متاح'}"
        if chat:
            header += f"\n💬 المحادثة: {chat.id}"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("💬 فتح حساب المرسل", url=f"tg://user?id={uid}")]]) if uid and uid > 0 else None

        async def send(text):
            await context.bot.send_message(chat_id=target, text=text, reply_markup=keyboard,
                                           disable_web_page_preview=True)

        if query:
            await send(header + "\n🔘 ضغط زر:\n" + audit_text(query.data)[:1000])
            return
        if not message:
            fields = update.to_dict()
            kind = next((name for name in fields if name != "update_id"), "update")
            await send(header + "\n📌 تحديث: " + kind)
            return
        header += f"\n✉️ الرسالة: {message.message_id}"
        if update.edited_message or update.edited_channel_post:
            header += "\n✏️ رسالة معدلة"
        if sensitive_input(message, context):
            await send(header + "\n🔒 إدخال خاص بربط SIS؛ المحتوى محجوب لحماية كلمة المرور ورمز OTP.")
            return
        text = message.text
        if text is not None:
            clean = audit_text(text)
            # Plain text avoids HTML injection/entity splitting and supports long messages.
            for start in range(0, max(1, len(clean)), 2800):
                await send(header + "\n📝 النص:\n" + clean[start:start + 2800])
            return
        if message.has_protected_content:
            await send(header + "\n🔒 محتوى محمي من النسخ؛ تم تسجيل وصوله فقط.")
            return
        await send(header + "\n📎 محتوى وارد؛ النسخة في الرسالة التالية:")
        kwargs = {}
        if message.caption is not None:
            # Replace the original caption, including any embedded tokens/keys.
            kwargs["caption"] = audit_text(message.caption)
        try:
            await context.bot.copy_message(chat_id=target, from_chat_id=chat.id,
                                            message_id=message.message_id, **kwargs)
        except Exception as exc:
            # Certain service/protected/unsupported messages cannot be copied by Telegram.
            await send(header + "\nℹ️ وصل محتوى تعذّر نسخه عبر تيليجرام.")
            logger.warning("Incoming content cannot be copied (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("Incoming audit destination unavailable (%s)", type(exc).__name__)
