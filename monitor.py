"""Seat polling with per-context request sharing and durable notification state."""
import asyncio
import html
import logging
from collections import defaultdict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

import config
from scraper import parse_course_symbol_and_num

logger = logging.getLogger(__name__)
SUCCESS_STATES = {"OPEN", "CLOSED", "DEMO_OPEN", "DEMO_CLOSED"}


def session_context(account):
    if account is None:
        return ("central",)
    return (account.get("user_id"), account.get("student_id"), account.get("session_id"))


def seat_details(result):
    counts = f" (المسجلين: {result.registered}/{result.capacity})" if result.capacity > 0 else ""
    return f"{result.available_seats} مقعد{counts}"


def alert_text(result, opened):
    prefix = "🧪 <b>تنبيه تجريبي — بيانات محاكاة</b>\n" if result.raw_status.startswith("DEMO_") else ""
    title = "🚨 <b>توفر مقعد شاغر!</b>" if opened else "🔒 <b>امتلأت الشعبة حسب آخر فحص ناجح.</b>"
    text = (
        f"{prefix}{title}\n\n"
        f"📚 <b>المادة:</b> {html.escape(result.course_name)} (<code>{html.escape(result.course_no)}</code>)\n"
        f"🔢 <b>الشعبة:</b> {html.escape(result.section_no)}\n"
        f"🪑 <b>الشواغر:</b> {seat_details(result)}\n"
    )
    if opened:
        text += (
            f"👨‍🏫 <b>المدرس:</b> {html.escape(result.instructor)}\n"
            f"⏰ <b>الموعد:</b> {html.escape(result.schedule_time)}\n"
            f"🏛️ <b>القاعة:</b> {html.escape(result.hall)}\n\n"
            "⚡ افتح SIS لتسجيل المادة. توفر مقعد لا يؤكد استيفاء شروط التسجيل."
        )
    else:
        text += "\n🔄 المراقبة مستمرة، وسيصلك تنبيه عند فتح مقعد جديد."
    return text


async def scan_courses(context, db, scraper, check_access, send_log):
    groups = defaultdict(list)
    sessions = {}
    access = {}
    for course in db.get_all_active_courses():
        uid = course["user_id"]
        if uid not in access:
            access[uid] = check_access(uid)[0]
        if not access[uid]:
            continue  # Preserve courses belonging to expired subscribers for later renewal.
        if uid not in sessions:
            sessions[uid] = db.get_user_sis_account(uid)
        account = sessions[uid]
        symbol, number = parse_course_symbol_and_num(course["course_no"])
        key = (session_context(account), symbol, number, str(course["section_no"]).lstrip("0") or "0")
        groups[key].append(course)

    semaphore = asyncio.Semaphore(config.SCAN_CONCURRENCY)

    async def check_group(courses):
        first = courses[0]
        async with semaphore:
            try:
                result = await scraper.check_course(first["course_no"], first["section_no"], first["course_name"],
                                                    user_session_data=sessions[first["user_id"]])
            except Exception as exc:
                logger.warning("Seat check failed (%s)", type(exc).__name__)
                for course in courses:
                    db.record_course_error(course["id"], "ERROR")
                return
            for original in courses:
                try:
                    await apply_result(original, result)
                except Exception as exc:
                    # Failure to deliver to one subscriber must not block other subscribers.
                    logger.warning("Seat notification failed for course %s (%s)", original["id"], type(exc).__name__)

    async def apply_result(original, result):
        course = db.get_course_by_id(original["id"], original["user_id"])
        if not course or not course["is_active"] or not check_access(course["user_id"])[0]:
            return
        current_account = db.get_user_sis_account(course["user_id"])
        # A login renewal may change the session token; switching student accounts invalidates this result.
        old = sessions[course["user_id"]]
        if (current_account or {}).get("student_id") != (old or {}).get("student_id"):
            return
        if result.raw_status not in SUCCESS_STATES or result.error_message:
            if result.raw_status in ("NOT_FOUND", "SECTION_NOT_FOUND"):
                db.pause_missing_course(course["id"], course["user_id"], result.raw_status)
            else:
                db.record_course_error(course["id"], result.raw_status)
            return

        opened = result.is_available
        notified = bool(course["notified"])
        changed = result.available_seats != course["available_seats"]
        message_id = course.get("last_alert_msg_id")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🌐 فتح SIS", url=config.YU_PORTAL_URL)],
            [InlineKeyboardButton("⏸️ إيقاف المراقبة", callback_data=f"toggle_{course['id']}")],
        ])
        text = alert_text(result, opened)
        if opened and not notified:
            sent = await context.bot.send_message(chat_id=course["chat_id"], text=text,
                                                  reply_markup=keyboard, parse_mode=ParseMode.HTML)
            message_id = sent.message_id
            notified = True
        elif opened and notified and changed and message_id:
            try:
                await context.bot.edit_message_text(chat_id=course["chat_id"], message_id=message_id,
                                                    text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
            except Exception:
                # An old/deleted alert should not prevent storing the successful check.
                logger.debug("Old seat alert cannot be edited for course %s", course["id"])
        elif not opened and notified:
            if message_id:
                try:
                    await context.bot.edit_message_text(chat_id=course["chat_id"], message_id=message_id,
                                                        text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            await context.bot.send_message(chat_id=course["chat_id"], text=text,
                                            reply_markup=keyboard, parse_mode=ParseMode.HTML)
            notified = False
            message_id = None

        # Commit delivery state before best-effort logging to prevent duplicate alerts.
        db.update_course_status(course["id"], result.capacity, result.registered, result.available_seats,
                                result.raw_status, notified=int(notified), course_name=result.course_name,
                                last_alert_msg_id=message_id)
        if opened and not course["notified"]:
            try:
                await send_log(context, f"🚨 توفر مقعد: {html.escape(result.course_no)} — شعبة {html.escape(result.section_no)}",
                               user_id=course["user_id"])
            except Exception:
                logger.debug("Seat event log unavailable")

    await asyncio.gather(*(check_group(courses) for courses in groups.values()))
