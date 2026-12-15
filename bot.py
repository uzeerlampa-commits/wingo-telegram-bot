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
# HTTPX logs full Telegram API URLs (which contain the bot token); suppress them.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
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
connected_channels = {}  # chat_id -> title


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


# Transcribed from NUMBER TRICK CHART (3).pdf, pages 2-11.
# Pair = two consecutive settled result digits. Repeated pairs retain all
# distinct outcomes shown in the chart; dual outcomes are randomly selected.
CHART_MAP = {
    "24": ["BIG"], "42": ["BIG"], "53": ["BIG"], "71": ["SMALL", "BIG"],
    "28": ["BIG"], "62": ["BIG", "SMALL"], "39": ["BIG"], "96": ["BIG"],
    "13": ["BIG"], "37": ["SMALL"], "97": ["SMALL"], "50": ["BIG", "SMALL"],
    "46": ["SMALL"], "63": ["BIG"], "35": ["SMALL"], "61": ["BIG"],
    "81": ["BIG"], "73": ["SMALL", "BIG"], "93": ["BIG", "SMALL"],
    "65": ["SMALL"], "31": ["BIG"], "99": ["BIG"], "66": ["SMALL"],
    "36": ["BIG"], "09": ["BIG"], "04": ["BIG"], "64": ["BIG"],
    "82": ["BIG"], "05": ["SMALL", "BIG"], "51": ["SMALL"], "59": ["BIG"],
    "95": ["BIG"], "86": ["SMALL"], "47": ["BIG"], "57": ["BIG"],
    "55": ["BIG"], "12": ["BIG"], "30": ["SMALL"], "72": ["SMALL"],
    "75": ["BIG"], "10": ["SMALL", "BIG"], "79": ["BIG"], "01": ["BIG", "SMALL"],
    "80": ["BIG"], "74": ["BIG"], "48": ["SMALL"], "02": ["BIG"],
    "20": ["SMALL", "BIG"], "03": ["SMALL"], "40": ["BIG"], "60": ["BIG"],
    "06": ["SMALL"], "07": ["SMALL"], "70": ["SMALL"],
}

live_stats = {"real_win": 0, "real_loss": 0, "demo_win": 0, "demo_loss": 0,
              "chart": 0, "fallback": 0}


def make_prediction(pair):
    outcomes = CHART_MAP.get(str(pair))
    if outcomes:
        live_stats["chart"] += 1
        side = random.choice(outcomes)
        log.info("Chart prediction: pair=%s choices=%s selected=%s", pair, outcomes, side)
    else:
        live_stats["fallback"] += 1
        side = random.choice(("BIG", "SMALL"))
        log.info("Chart pair missing: pair=%s; random fallback selected=%s", pair, side)
    digit = random.randint(5, 9) if side == "BIG" else random.randint(0, 4)
    return side, digit


def backtest_history(rows):
    # API rows arrive newest-first; reverse to chronological order.
    history = list(reversed(rows))
    total = covered = compatible = 0
    expected_hits = 0.0
    for i in range(2, len(history)):
        d1, d2, actual_digit = (
            result_digit(history[i-2]), result_digit(history[i-1]), result_digit(history[i])
        )
        if d1 is None or d2 is None or actual_digit is None:
            continue
        outcomes = CHART_MAP.get(f"{d1}{d2}")
        if not outcomes:
            continue
        total += 1
        covered += 1
        actual = "BIG" if actual_digit >= 5 else "SMALL"
        if actual in outcomes:
            compatible += 1
            expected_hits += 1.0 / len(outcomes)
    accuracy = (expected_hits / total * 100) if total else 0.0
    compatibility = (compatible / total * 100) if total else 0.0
    coverage = (covered / max(1, len(history)-2) * 100) if len(history) > 2 else 0.0
    return {"samples": total, "coverage": coverage, "expected_accuracy": accuracy,
            "compatible_rate": compatibility}


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    try:
        async with aiohttp.ClientSession() as session:
            payload = await fetch_payload(session)
        rows = rows_from(payload)
        result = backtest_history(rows)
        await update.effective_message.reply_text(
            "📊 KHELV WIN — CHART REPORT\\n"
            f"Historical samples: {result['samples']}\\n"
            f"Chart coverage: {result['coverage']:.1f}%\\n"
            f"Expected chart hit rate: {result['expected_accuracy']:.1f}%\\n"
            f"Outcome compatibility: {result['compatible_rate']:.1f}%\\n\\n"
            f"REAL: {live_stats['real_win']} WIN / {live_stats['real_loss']} LOSS\\n"
            f"DEMO: {live_stats['demo_win']} WIN / {live_stats['demo_loss']} LOSS\\n"
            f"Chart pairs: {live_stats['chart']} | Random fallback: {live_stats['fallback']}\\n\\n"
            "Note: report sirf API history ke available samples par based hai; ye future result guarantee nahi karta."
        )
    except Exception as exc:
        log.exception("Backtest/stats failed")
        await update.effective_message.reply_text(f"⚠️ Stats fetch failed: {exc}")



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
                live_stats["real_win"] += 1
                log.info("WIN %s (%d/5)", pending["issue"], wins)
            else:
                try:
                    await app.bot.delete_message(pending["chat_id"], pending["message_id"])
                except Exception:
                    log.exception("Unable to delete losing prediction")
                live_stats["real_loss"] += 1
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
                    live_stats["demo_win"] += 1
                    await context.bot.send_sticker(chat_id, WIN_STICKER)
                    log.info("DEMO WIN issue=%s predicted=%s actual=%s (%d/5)", issue, side, actual_side, demo_wins)
                else:
                    try:
                        await context.bot.delete_message(chat_id, sent.message_id)
                    except Exception:
                        log.exception("Unable to delete demo losing prediction")
                    live_stats["demo_loss"] += 1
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
    parts = query.data.split(":")
    if len(parts) != 2:
        await query.message.reply_text("⚠️ Invalid channel selection.")
        return
    action, raw_chat_id = parts
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        await query.message.reply_text("⚠️ Invalid channel ID.")
        return
    if chat_id not in connected_channels:
        await query.message.reply_text("⚠️ Ye channel connected list mein nahi hai. Bot ko channel mein admin add karo.")
        return
    if action == "demo_start":
        task = demo_tasks.get(chat_id)
        if task and not task.done():
            await query.message.reply_text("🧪 Is channel mein Demo already running.")
            return
        task = context.application.create_task(demo_loop(context, chat_id))
        demo_tasks[chat_id] = task
        await query.message.reply_text(
            f"▶️ Demo started in {connected_channels[chat_id]}. Separate 5-win counter; 5 verified wins par saved APK isi channel mein send hogi.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop Demo", callback_data=f"demo_stop:{chat_id}")]])
        )
    elif action == "demo_stop":
        task = demo_tasks.pop(chat_id, None)
        if task and not task.done():
            task.cancel()
            await query.message.reply_text(f"⏹ Demo stopped in {connected_channels[chat_id]}.")
        else:
            await query.message.reply_text("ℹ️ Is channel mein Demo running nahi hai.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global destination_chat_id
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup", "channel"):
        destination_chat_id = chat.id
        connected_channels[chat.id] = chat.title or str(chat.id)
    me = await context.bot.get_me()
    add_url = f"https://t.me/{me.username}?startchannel&admin=post_messages+delete_messages"
    rows = [[InlineKeyboardButton("➕ Add another Channel", url=add_url)]]
    for chat_id, title in list(connected_channels.items()):
        rows.append([InlineKeyboardButton(f"🧪 Demo: {title[:35]}", callback_data=f"demo_start:{chat_id}"),
                     InlineKeyboardButton("⏹ Stop", callback_data=f"demo_stop:{chat_id}")])
    await update.effective_message.reply_text(
        "KHELV WIN — Channel Control\n\n"
        "Connected channels neeche list mein hain. Jis channel ke naam ke Demo button ko tap karoge, demo usi channel mein chalega. "
        "Har channel ka alag 5-win demo counter hai. 5 verified wins par saved APK usi channel mein send hogi.\n\n"
        "APK save karne ke liye yahin APK document bhejo. Bot ko har channel mein admin permissions ke saath add karo.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global destination_chat_id
    change = update.my_chat_member
    if not change or change.chat.type not in ("group", "supergroup", "channel"):
        return
    status = change.new_chat_member.status
    if status in ("member", "administrator"):
        destination_chat_id = change.chat.id
        connected_channels[change.chat.id] = change.chat.title or str(change.chat.id)
        await context.bot.send_message(
            ADMIN_ID,
            f"✅ Prediction destination connected: {change.chat.title} ({change.chat.type})"
        )
    elif status in ("left", "kicked"):
        connected_channels.pop(change.chat.id, None)
        task = demo_tasks.pop(change.chat.id, None)
        if task and not task.done():
            task.cancel()
        if destination_chat_id == change.chat.id:
            destination_chat_id = next(iter(connected_channels), None)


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
    asyncio.create_task(schedule_loop(app))
    asyncio.create_task(result_monitor(app))


def main():
    token = os.environ["BOT_TOKEN"]
    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CallbackQueryHandler(demo_buttons, pattern=r"^demo_(start|stop):-?\d+$"))
    app.add_handler(ChatMemberHandler(my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.Document.ALL, save_apk))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
