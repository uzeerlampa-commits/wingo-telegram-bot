import asyncio
import logging
import os
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ChatMemberHandler,
    ContextTypes, filters,
)
from telegram.ext import CallbackQueryHandler

TZ = ZoneInfo("Asia/Kolkata")
API_URL = os.getenv(
    "HISTORY_API_URL",
    "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
)
ADMIN_ID = int(os.getenv("ADMIN_ID", "6574431448"))
WIN_STICKER = "CAACAgUAAxkBAAEJkg9rIZFtHq57Wdr7z-T1u-mzmEOxIwACShgAAoDd6VaX7VD3ytuFdz0E"
SCHEDULE = [(8, 30), (11, 0), (15, 0), (19, 0), (22, 0)]
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wingo")

channel_id = None
apk_file_id = None
apk_caption = ""
wins = 0
active_session = False
pending = None
last_schedule_key = None
seen_issues = set()
demo_tasks = {}


def rows_from(payload):
    data = payload.get("data") or {}
    rows = data.get("list") or data.get("records") or []
    return rows if isinstance(rows, list) else []


def issue_of(row):
    value = row.get("issueNumber", row.get("issue", row.get("period")))
    return str(value) if value is not None else None


def result_digit(row):
    value = row.get("number", row.get("result", row.get("openNumber", "")))
    digits = "".join(c for c in str(value) if c.isdigit())
    return int(digits[-1]) if digits else None


async def fetch_payload(session):
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://draw.ar-lottery01.com/",
    }
    async with session.get(
        API_URL, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
    ) as response:
        response.raise_for_status()
        payload = await response.json(content_type=None)
        if not isinstance(payload, dict):
            raise ValueError("Unexpected API response")
        return payload


def latest_two_digits(rows):
    digits = [result_digit(row) for row in rows]
    digits = [str(d) for d in digits if d is not None]
    if len(digits) < 2:
        raise ValueError("API history has fewer than two numeric results")
    return digits[0] + digits[1]


def current_issue(payload):
    data = payload.get("data") or {}
    candidates = [
        data.get("currentIssue"),
        data.get("current_issue"),
        data.get("issueNumber"),
        payload.get("currentIssue"),
        payload.get("current_issue"),
    ]
    current = data.get("current")
    if isinstance(current, dict):
        candidates.append(current.get("issueNumber"))
    for candidate in candidates:
        if candidate:
            return str(candidate)
    return None


def make_prediction(pair):
    # User's exact chart mapping was not present in the chat, so side is randomized for now.
    side = random.choice(("BIG", "SMALL"))
    digit = random.randint(5, 9) if side == "BIG" else random.randint(0, 4)
    return side, digit


def prediction_message(issue, side, digit):
    return (
        "✨ WINGO 1 MIN ✨\n"
        f"⚡ PERIOD {issue[-3:]} : {side} + {digit} ⚡\n"
        "━━━━━━━━━━━━━━\n"
        "🔮 LIVE PREDICTION"
    )


async def schedule_loop(app):
    global last_schedule_key, wins, active_session, pending
    while True:
        now = datetime.now(TZ)
        for hour, minute in SCHEDULE:
            run_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            key = f"{now.date()}-{hour:02d}:{minute:02d}"
            if run_at <= now < run_at + timedelta(minutes=1) and key != last_schedule_key:
                last_schedule_key = key
                # Each scheduled time begins a fresh 5-win session.
                wins = 0
                active_session = True
                pending = None
                try:
                    async with aiohttp.ClientSession() as session:
                        payload = await fetch_payload(session)
                    rows = rows_from(payload)
                    pair = latest_two_digits(rows)
                    issue = current_issue(payload)
                    if not issue:
                        await app.bot.send_message(
                            ADMIN_ID,
                            "⚠️ API response mein current live issue ID nahi mila. "
                            "Fake period number banane ke bajaye prediction skip ki."
                        )
                        active_session = False
                        continue
                    if issue in seen_issues:
                        await app.bot.send_message(ADMIN_ID, "⚠️ Is live issue par prediction pehle hi process ho chuki hai.")
                        active_session = False
                        continue
                    side, digit = make_prediction(pair)
                    sent = await app.bot.send_message(
                        ADMIN_ID, prediction_message(issue, side, digit)
                    )
                    pending = {
                        "issue": issue,
                        "side": side,
                        "message_id": sent.message_id,
                    }
                    seen_issues.add(issue)
                    log.info("Prediction sent: issue=%s pair=%s side=%s", issue, pair, side)
                except Exception:
                    log.exception("Scheduled prediction failed")
                    active_session = False
                    await app.bot.send_message(ADMIN_ID, "⚠️ Prediction API error. Is session ki prediction skip hui.")
        await asyncio.sleep(3)


async def result_monitor(app):
    global pending, wins, active_session
    while True:
        await asyncio.sleep(20)
        if not pending or not active_session:
            continue
        try:
            async with aiohttp.ClientSession() as session:
                payload = await fetch_payload(session)
            rows = rows_from(payload)
            target = next((row for row in rows if issue_of(row) == pending["issue"]), None)
            if target is None:
                continue
            digit = result_digit(target)
            if digit is None:
                continue
            actual = "BIG" if digit >= 5 else "SMALL"
            won = actual == pending["side"]
            if won:
                wins += 1
                await app.bot.send_sticker(ADMIN_ID, WIN_STICKER)
                log.info("WIN %s (%d/5)", pending["issue"], wins)
            else:
                try:
                    await app.bot.delete_message(ADMIN_ID, pending["message_id"])
                except Exception:
                    log.exception("Unable to delete losing prediction")
                log.info("LOSS %s", pending["issue"])
            pending = None
            if wins >= 5:
                active_session = False
                if channel_id and apk_file_id:
                    await app.bot.send_document(
                        channel_id, apk_file_id,
                        caption=apk_caption or "🎉 Session complete — 5 wins reached!"
                    )
                    await app.bot.send_message(ADMIN_ID, "✅ 5 wins reached. APK broadcast sent; this session is closed.")
                else:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "✅ 5 wins reached. Session closed. Connect a channel and send the APK document to enable broadcast."
                    )
        except Exception:
            log.exception("Result monitoring failed")


async def demo_loop(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Send clearly labelled demo predictions; never affect live sessions or win counts."""
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                payload = await fetch_payload(session)
            issue = current_issue(payload)
            if not issue:
                rows = rows_from(payload)
                issue = issue_of(rows[0]) if rows else None
            if not issue:
                await context.bot.send_message(chat_id, "⚠️ Demo: API se live issue ID nahi mila; demo prediction skip ki.")
            else:
                side = random.choice(("BIG", "SMALL"))
                digit = random.randint(5, 9) if side == "BIG" else random.randint(0, 4)
                await context.bot.send_message(
                    chat_id,
                    "🧪 DEMO PREDICTION — NOT LIVE\n"
                    f"⚡ PERIOD {issue[-3:]} : {side} + {digit} ⚡\n"
                    "━━━━━━━━━━━━━━\n"
                    "ℹ️ Demo only: no WIN/LOSS tracking, no APK broadcast."
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Demo prediction failed")
            await context.bot.send_message(chat_id, "⚠️ Demo API error. Demo phir bhi agle cycle mein try karega.")
        await asyncio.sleep(60)


async def demo_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    if query.data == "demo_start":
        task = demo_tasks.get(chat_id)
        if task and not task.done():
            await query.message.reply_text("🧪 Demo prediction already running. Band karne ke liye Stop dabao.")
            return
        task = context.application.create_task(demo_loop(context, chat_id))
        demo_tasks[chat_id] = task
        await query.message.reply_text(
            "▶️ Demo started. Har 60 seconds mein clearly labelled sample prediction aayegi.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop Demo", callback_data="demo_stop")]])
        )
    elif query.data == "demo_stop":
        task = demo_tasks.pop(chat_id, None)
        if task and not task.done():
            task.cancel()
            await query.message.reply_text("⏹ Demo prediction stopped. Live scheduled sessions par koi asar nahi hua.")
        else:
            await query.message.reply_text("ℹ️ Koi demo prediction running nahi hai.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    me = await context.bot.get_me()
    add_url = f"https://t.me/{me.username}?startchannel&admin=post_messages+delete_messages"
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add to Channel", url=add_url)],
        [InlineKeyboardButton("▶️ Start Demo Prediction", callback_data="demo_start"),
         InlineKeyboardButton("⏹ Stop", callback_data="demo_stop")],
    ])
    await update.effective_message.reply_text(
        "Welcome! Add me to your channel as an administrator with permission to post messages. "
        "Then send your APK here as a document with its caption.\n\n"
        "🧪 Demo mode sends sample predictions every 60 seconds. Demo results do not count toward wins.",
        reply_markup=markup,
    )


async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global channel_id
    change = update.my_chat_member
    if not change or change.chat.type != "channel":
        return
    if change.new_chat_member.status == "administrator":
        channel_id = change.chat.id
        await context.bot.send_message(ADMIN_ID, f"✅ Channel connected: {change.chat.title}")
    elif change.new_chat_member.status in ("left", "kicked"):
        if channel_id == change.chat.id:
            channel_id = None


async def save_apk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global apk_file_id, apk_caption
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    doc = update.effective_message.document
    if not doc:
        return
    apk_file_id = doc.file_id
    apk_caption = update.effective_message.caption or ""
    await update.effective_message.reply_text("✅ APK saved for the next 5-win session broadcast.")


async def post_init(app):
    app.create_task(schedule_loop(app))
    app.create_task(result_monitor(app))


def main():
    token = os.environ["BOT_TOKEN"]
    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(demo_buttons, pattern=r"^demo_(start|stop)$"))
    app.add_handler(ChatMemberHandler(my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.Document.ALL, save_apk))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
