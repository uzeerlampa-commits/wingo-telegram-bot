import asyncio
import logging
import html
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

destination_chat_id = None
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
    """Return the API's active/current issue when supplied."""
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
        candidates.extend([
            current.get("issueNumber"), current.get("issue"), current.get("period")
        ])
    for candidate in candidates:
        if isinstance(candidate, dict):
            candidate = candidate.get("issueNumber", candidate.get("issue", candidate.get("period")))
        if candidate is not None and str(candidate).strip():
            return str(candidate).strip()
    return None


def prediction_issue(payload, rows):
    """Use active issue; otherwise predict the next issue after newest settled history."""
    active = current_issue(payload)
    if active:
        return active
    settled = issue_of(rows[0]) if rows else None
    if not settled:
        return None
    digits = str(settled).strip()
    if not digits.isdigit():
        log.warning("Cannot increment non-numeric settled issue: %r", settled)
        return None
    # Preserve the full issue format (e.g. ...244 -> ...245).
    return str(int(digits) + 1).zfill(len(digits))


PREMIUM_EMOJI_IDS = [
    "5206668477892438918", "5926940334587122131",
    "6323513352429507747", "6323128755288020089",
    "6323605131585656386", "6323091200093984074",
    "6323559626407155077", "6323610066503078372",
    "6323275724773921528", "6323195705238229940",
    "5217902162423592635", "5217629543669446971",
    "5217923740339288459", "5220086930682688906",
    "5217671372355940826", "5217725231245835160",
    "5217906831053041314", "5217961707850183947",
    "5436326529602696436", "5803150490829067186",
    "6102879254641382280", "6158862632926319619",
]


def premium_prediction_message(issue, side, digit=None, demo=False):
    # Same premium KHELV WIN layout for REAL and DEMO.
    def em(index, fallback="✨"):
        emoji_id = PREMIUM_EMOJI_IDS[index]
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'

    return (
        f"{em(0, '🎉')} <b>KHELV WIN</b> {em(1, '🎉')}\n"
        f"{em(2, '🌟')}{em(3, '✨')} <b>WINGO 1 MINT</b> {em(4, '✨')}{em(5, '🌟')}\n"
        f"{em(6, '💫')}{em(7, '🌿')}{em(8, '🌿')}{em(9, '💫')}\n"
        f"{em(10, '⚡')} <b>PERIOD {html.escape(issue[-3:])} : {html.escape(side)}</b> {em(11, '⚡')}\n"
        f"{em(12, '✨')}{em(13, '🌟')}{em(14, '💎')}{em(15, '💎')}"
        f"{em(16, '🌟')}{em(17, '✨')}{em(18, '💫')}{em(19, '🌿')}"
        f"{em(20, '🌿')}{em(21, '💫')}"
    )


def make_prediction(pair):
    # User's exact chart mapping was not present in the chat, so side is randomized for now.
    side = random.choice(("BIG", "SMALL"))
    digit = random.randint(5, 9) if side == "BIG" else random.randint(0, 4)
    return side, digit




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
                    issue = prediction_issue(payload, rows)
                    if not issue:
                        await app.bot.send_message(
                            ADMIN_ID,
                            "⚠️ API mein active issue aur valid last settled period dono nahi mile. Prediction skip hui."
                        )
                        active_session = False
                        continue
                    if issue in seen_issues:
                        await app.bot.send_message(ADMIN_ID, "⚠️ Is live issue par prediction pehle hi process ho chuki hai.")
                        active_session = False
                        continue
                    side, digit = make_prediction(pair)
                    if not destination_chat_id:
                        await app.bot.send_message(ADMIN_ID, "⚠️ Prediction group/channel connect nahi hai. Bot ko target group/channel mein add karo.")
                        active_session = False
                        continue
                    latest_history_issue = issue_of(rows[0]) if rows else "unknown"
                    log.info("Issue check: active_api_issue=%s latest_history_issue=%s", issue, latest_history_issue)
                    sent = await app.bot.send_message(
                        destination_chat_id,
                        premium_prediction_message(issue, side, digit),
                        parse_mode="HTML"
                    )
                    pending = {
                        "issue": issue,
                        "side": side,
                        "message_id": sent.message_id,
                        "chat_id": destination_chat_id,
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
                await app.bot.send_sticker(pending["chat_id"], WIN_STICKER)
                log.info("WIN %s (%d/5)", pending["issue"], wins)
            else:
                try:
                    await app.bot.delete_message(pending["chat_id"], pending["message_id"])
                except Exception:
                    log.exception("Unable to delete losing prediction")
                log.info("LOSS %s", pending["issue"])
            pending = None
            if wins >= 5:
                active_session = False
                if destination_chat_id and apk_file_id:
                    await app.bot.send_document(
                        destination_chat_id, apk_file_id,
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
    """Run an independent demo session; five demo wins send the saved APK."""
    demo_wins = 0
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                payload = await fetch_payload(session)
            rows = rows_from(payload)
            issue = prediction_issue(payload, rows)
            if not issue:
                await context.bot.send_message(chat_id, "⚠️ Demo: active issue aur valid last settled period nahi mila; prediction skip hui.")
                await asyncio.sleep(10)
                continue

            pair = latest_two_digits(rows)
            side, digit = make_prediction(pair)
            sent = await context.bot.send_message(
                chat_id,
                premium_prediction_message(issue, side, digit, demo=True),
                parse_mode="HTML"
            )
            log.info("Demo prediction sent: issue=%s pair=%s side=%s", issue, pair, side)

            # Wait for this exact issue to appear in settled API history.
            while True:
                await asyncio.sleep(10)
                async with aiohttp.ClientSession() as session:
                    settled_payload = await fetch_payload(session)
                settled_rows = rows_from(settled_payload)
                target = next(
                    (row for row in settled_rows if issue_of(row) == issue),
                    None
                )
                if target is None:
                    continue

                actual_digit = result_digit(target)
                if actual_digit is None:
                    continue
                actual_side = "BIG" if actual_digit >= 5 else "SMALL"
                if actual_side == side:
                    demo_wins += 1
                    await context.bot.send_sticker(chat_id, WIN_STICKER)
                    log.info("DEMO WIN issue=%s predicted=%s actual=%s (%d/5)", issue, side, actual_side, demo_wins)
                else:
                    try:
                        await context.bot.delete_message(chat_id, sent.message_id)
                    except Exception:
                        log.exception("Unable to delete demo losing prediction")
                    log.info("DEMO LOSS issue=%s predicted=%s actual=%s (%d/5)", issue, side, actual_side, demo_wins)
                if demo_wins >= 5:
                    if apk_file_id:
                        await context.bot.send_document(
                            chat_id, apk_file_id,
                            caption=apk_caption or "🎉 Demo session complete — 5 wins reached!"
                        )
                        await context.bot.send_message(
                            ADMIN_ID, "✅ DEMO: 5 wins reached. APK sent; demo session closed."
                        )
                    else:
                        await context.bot.send_message(
                            ADMIN_ID, "✅ DEMO: 5 wins reached, but no APK is saved. Send the APK document to the bot, then start Demo again."
                        )
                    log.info("DEMO SESSION CLOSED after 5 wins")
                    return
                break

        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Demo prediction/result check failed")
            await asyncio.sleep(10)


async def demo_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or query.from_user.id != ADMIN_ID:
        await query.answer("Only bot admin can control demo.", show_alert=True)
        return
    await query.answer()
    chat_id = destination_chat_id
    if not chat_id:
        await query.message.reply_text("⚠️ Pehle bot ko apne prediction group/channel mein add karo; phir demo start karo.")
        return
    if query.data == "demo_start":
        task = demo_tasks.get(chat_id)
        if task and not task.done():
            await query.message.reply_text("🧪 Demo prediction already running. Band karne ke liye Stop dabao.")
            return
        task = context.application.create_task(demo_loop(context, chat_id))
        demo_tasks[chat_id] = task
        await query.message.reply_text(
            "▶️ Demo started. REAL jaisa same prediction format; separate 5-win counter. 5 demo wins par saved APK send hogi and demo closes.",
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
    global destination_chat_id
    if update.effective_chat and update.effective_chat.type in ("group", "supergroup", "channel"):
        destination_chat_id = update.effective_chat.id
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
        "🧪 Demo uses the same prediction format as REAL, with a separate 5-win counter. Five demo wins send the saved APK and close the demo session. Demo wins never count toward REAL.",
        reply_markup=markup,
    )


async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global destination_chat_id
    change = update.my_chat_member
    if not change or change.chat.type not in ("group", "supergroup", "channel"):
        return
    status = change.new_chat_member.status
    if status in ("member", "administrator"):
        destination_chat_id = change.chat.id
        await context.bot.send_message(
            ADMIN_ID,
            f"✅ Prediction destination connected: {change.chat.title} ({change.chat.type})"
        )
    elif status in ("left", "kicked"):
        if destination_chat_id == change.chat.id:
            destination_chat_id = None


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
