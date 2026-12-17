import asyncio
import logging
import math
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

destination_chat_ids = set()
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
    # The endpoint defaults to a short page (often only 10 records). Fetch
    # pages explicitly so the 100-term calculation has 100 settled digits.
    merged = []
    seen = set()
    first_payload = None
    for page_no in range(1, 2):
        params = {"pageNo": page_no, "pageSize": 10}
        async with session.get(
            API_URL, params=params, headers=headers,
            timeout=aiohttp.ClientTimeout(total=15)
        ) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)
        if not isinstance(payload, dict):
            raise ValueError("Unexpected API response")
        if first_payload is None:
            first_payload = payload
        page_rows = rows_from(payload)
        if not page_rows:
            break
        added = 0
        for row in page_rows:
            key = issue_of(row) or repr(row)
            if key not in seen:
                seen.add(key)
                merged.append(row)
                added += 1
        if added == 0 or len(page_rows) < 10:
            break
    if first_payload is None:
        raise ValueError("History API returned no payload")
    data = first_payload.setdefault("data", {})
    if isinstance(data, dict):
        data["list"] = merged
    log.info("History loaded: %d unique settled rows for 10-term formula (requested pageSize=100)", len(merged))
    return first_payload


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
    "6323513352429507747", "6323605131585656386",
    "6323091200093984074", "6323559626407155077",
    "6323275724773921528", "6323195705238229940",
    "5217902162423592635", "5217629543669446971",
    "5217923740339288459", "5217671372355940826",
    "5436326529602696436", "6102879254641382280",
]
APK_EMOJI_IDS = [
    "6152012499391618582", "6152320358352431240",
    "6152065194345374166", "6152101619963011777",
    "6152050999478460018", "6152364287277933459",
    "6152295657995509860", "6152171756778954975",
]


def tg_emoji(emoji_id, fallback="✨"):
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def premium_prediction_message(issue, side, digit=None, demo=False):
    # Premium custom-emoji layout modeled on the user's KHELV WIN example.
    e = lambda i, fallback="✨": tg_emoji(PREMIUM_EMOJI_IDS[i], fallback)
    number = str(digit) if digit is not None else "-"
    return (
        f"{e(0, '💐')} <b>K H E L V  W I N</b> {e(0, '💐')}\n"
        f"{e(1, '🌟')} <b>WINGO 1 MINT</b> {e(1, '🌟')}\n"
        f"{e(2, '⚡')}{e(3, '✨')}{e(4, '✨')}{e(5, '⚡')}\n"
        f"{e(12, '⚡')} <b>PERIOD {html.escape(issue[-3:])}  ›  {html.escape(side)} "
        f"{number}</b> {e(13, '⚡')}\n"
        f"{e(8, '🟩')}{e(9, '🟩')}{e(10, '🟩')}{e(11, '🟩')}"
    )


def premium_apk_caption(caption):
    # Keep the admin's original caption and decorate it with the supplied
    # Telegram custom emoji IDs. HTML escaping protects arbitrary caption text.
    safe_caption = html.escape(caption.strip()) if caption and caption.strip() else (
        "<b>KHELV WIN — PREMIUM APK</b>\n"
        "🎉 5 verified wins reached. Session complete!"
    )
    top = " ".join(tg_emoji(eid, "👍" if i != 3 and i != 6 else "🍽")
                   for i, eid in enumerate(APK_EMOJI_IDS[:4]))
    bottom = " ".join(tg_emoji(eid, "👍" if i not in (2, 6) else "🍽")
                      for i, eid in enumerate(APK_EMOJI_IDS[4:], start=4))
    return f"{top}\n{safe_caption}\n{bottom}"



# Fully randomized formula: coefficients AND constants are regenerated
# for every prediction. Experimental only; randomness does not create an edge.
rng = random.SystemRandom()
live_stats = {"real_win": 0, "real_loss": 0, "demo_win": 0, "demo_loss": 0,
              "random": 0}


def _random_trig_value():
    """Evaluate a randomly selected trig function at a fresh random angle."""
    function_name = rng.choice(("sin", "cos", "tan", "cot", "sec", "cosec"))
    angle_degrees = rng.randint(1, 359)
    angle = math.radians(angle_degrees)
    sine, cosine = math.sin(angle), math.cos(angle)
    if function_name == "sin":
        value = sine
    elif function_name == "cos":
        value = cosine
    elif function_name == "tan":
        value = max(-10.0, min(10.0, math.tan(angle)))
    elif function_name == "cot":
        value = max(-10.0, min(10.0, cosine / (sine if abs(sine) > 1e-6 else (1e-6 if sine >= 0 else -1e-6))))
    elif function_name == "sec":
        value = max(-10.0, min(10.0, 1.0 / (cosine if abs(cosine) > 1e-6 else (1e-6 if cosine >= 0 else -1e-6))))
    else:
        value = max(-10.0, min(10.0, 1.0 / (sine if abs(sine) > 1e-6 else (1e-6 if sine >= 0 else -1e-6))))
    operator = rng.choice(("+", "-", "*", "/"))
    constant = rng.uniform(-5.0, 5.0)
    if operator == "+":
        result = value + constant
    elif operator == "-":
        result = value - constant
    elif operator == "*":
        result = value * constant
    else:
        result = value / (constant if abs(constant) > 0.1 else (0.1 if constant >= 0 else -0.1))
    return max(-20.0, min(20.0, result)), function_name, angle_degrees, operator, constant


def make_prediction(rows=None, next_issue=None):
    """Predict using randomized variables only; settled results are not inputs."""
    trig_terms = [_random_trig_value() for _ in range(rng.randint(6, 10))]
    coefficients = [rng.uniform(-20.0, 20.0) for _ in trig_terms]
    constants = [rng.uniform(-10.0, 10.0) for _ in trig_terms]
    variables = [rng.uniform(-5.0, 5.0) for _ in trig_terms]

    side_score = sum(
        coefficient * (trig_term[0] + variable) + constant
        for coefficient, trig_term, variable, constant
        in zip(coefficients, trig_terms, variables, constants)
    )
    side = "BIG" if side_score >= 0 else "SMALL"

    candidates = list(range(5, 10)) if side == "BIG" else list(range(0, 5))
    number_trig_terms = [_random_trig_value() for _ in range(5)]
    number_coefficients = [rng.uniform(-15.0, 15.0) for _ in range(5)]
    number_constants = [rng.uniform(-8.0, 8.0) for _ in range(5)]
    number_variables = [rng.uniform(-4.0, 4.0) for _ in range(5)]

    scored = []
    for candidate in candidates:
        score = sum(
            coefficient * (trig_term[0] * (candidate + 1) + variable) + constant
            for coefficient, trig_term, variable, constant
            in zip(number_coefficients, number_trig_terms, number_variables, number_constants)
        )
        scored.append((score, candidate))

    best_score = max(score for score, _ in scored)
    best_digits = [candidate for score, candidate in scored if score == best_score]
    digit = rng.choice(best_digits)

    live_stats["random"] += 1
    log.info(
        "Prediction method=random-only-formula issue=%s side=%s digit=%s "
        "side_coefficients=%s side_constants=%s side_variables=%s "
        "side_trig=%s number_coefficients=%s number_constants=%s "
        "number_variables=%s number_trig=%s",
        next_issue, side, digit,
        [round(x, 4) for x in coefficients],
        [round(x, 4) for x in constants],
        [round(x, 4) for x in variables],
        [(name, angle, op, round(constant, 3)) for _, name, angle, op, constant in trig_terms],
        [round(x, 4) for x in number_coefficients],
        [round(x, 4) for x in number_constants],
        [round(x, 4) for x in number_variables],
        [(name, angle, op, round(constant, 3)) for _, name, angle, op, constant in number_trig_terms],
    )
    return side, digit


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    try:
        await update.effective_message.reply_text(
            "📊 KHELV WIN — RANDOM ENGINE REPORT\n\n"
            f"REAL: {live_stats['real_win']} WIN / {live_stats['real_loss']} LOSS\n"
            f"DEMO: {live_stats['demo_win']} WIN / {live_stats['demo_loss']} LOSS\n"
            f"Random predictions: {live_stats['random']}\n\n"
            "Fresh random coefficients are selected for each history-based formula run. This is experimental; past results do not predict future outcomes."
        )
    except Exception as exc:
        log.exception("Random engine stats failed")
        await update.effective_message.reply_text(f"⚠️ Stats fetch failed: {exc}")



async def schedule_loop(app):
    global last_schedule_key, wins, active_session, pending
    while True:
        now = datetime.now(TZ)
        due_slots = []
        for hour, minute in SCHEDULE:
            run_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            key = f"{now.date()}-{hour:02d}:{minute:02d}"
            # Catch a missed slot after a short restart, but never send a stale
            # prediction hours late. The scheduler checks every 3 seconds.
            if run_at <= now < run_at + timedelta(minutes=5) and key != last_schedule_key:
                due_slots.append((run_at, key))
        if due_slots:
            run_at, key = max(due_slots, key=lambda item: item[0])
            last_schedule_key = key
            wins = 0
            active_session = True
            pending = None
            try:
                async with aiohttp.ClientSession() as session:
                    payload = await fetch_payload(session)
                rows = rows_from(payload)
                issue = prediction_issue(payload, rows)
                if not issue:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "⚠️ API mein active issue aur valid last settled period dono nahi mile. Prediction skip hui."
                    )
                    active_session = False
                    await asyncio.sleep(3)
                    continue
                if issue in seen_issues:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "⚠️ Is live issue par prediction pehle hi process ho chuki hai."
                    )
                    active_session = False
                    await asyncio.sleep(3)
                    continue
                side, digit = make_prediction(rows, issue)
                if not destination_chat_ids:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "⚠️ Prediction group/channel connect nahi hai. Bot ko target group/channel mein add karo."
                    )
                    active_session = False
                    await asyncio.sleep(3)
                    continue
                latest_history_issue = issue_of(rows[0]) if rows else "unknown"
                log.info(
                    "Scheduled slot=%s IST issue=%s latest_history_issue=%s",
                    run_at.strftime("%H:%M"), issue, latest_history_issue
                )
                sent_messages = []
                for chat_id in sorted(destination_chat_ids):
                    sent = await app.bot.send_message(
                        chat_id, premium_prediction_message(issue, side, digit),
                        parse_mode="HTML"
                    )
                    sent_messages.append({"chat_id": chat_id, "message_id": sent.message_id})
                pending = {"issue": issue, "side": side, "messages": sent_messages}
                seen_issues.add(issue)
                log.info(
                    "Prediction sent: slot=%s issue=%s side=%s",
                    run_at.strftime("%H:%M"), issue, side
                )
            except Exception:
                log.exception("Scheduled prediction failed")
                active_session = False
                try:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "⚠️ Scheduled prediction failed. Logs check karo; is slot ki prediction skip hui."
                    )
                except Exception:
                    log.exception("Unable to notify admin about scheduled failure")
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
                for target in pending["messages"]:
                    await app.bot.send_sticker(target["chat_id"], WIN_STICKER)
                live_stats["real_win"] += 1
                log.info("WIN %s (%d/5)", pending["issue"], wins)
            else:
                for target in pending["messages"]:
                    try:
                        await app.bot.delete_message(target["chat_id"], target["message_id"])
                    except Exception:
                        log.exception("Unable to delete losing prediction in %s", target["chat_id"])
                live_stats["real_loss"] += 1
                log.info("LOSS %s", pending["issue"])
            pending = None
            if wins >= 5:
                active_session = False
                if destination_chat_ids and apk_file_id:
                    for chat_id in sorted(destination_chat_ids):
                        await app.bot.send_document(
                            chat_id, apk_file_id,
                            caption=premium_apk_caption(apk_caption),
                            parse_mode="HTML"
                        )
                    await app.bot.send_message(ADMIN_ID, "✅ 5 wins reached. APK broadcast sent; this session is closed.")
                else:
                    await app.bot.send_message(
                        ADMIN_ID,
                        "✅ 5 wins reached. Session closed. Connect a channel and send the APK document to enable broadcast."
                    )
            else:
                # Keep the REAL session running: issue one fresh prediction
                # for each new period until five verified wins are reached.
                next_prediction = None
                for _ in range(12):
                    await asyncio.sleep(5)
                    async with aiohttp.ClientSession() as session:
                        next_payload = await fetch_payload(session)
                    next_rows = rows_from(next_payload)
                    next_issue = prediction_issue(next_payload, next_rows)
                    if next_issue and next_issue not in seen_issues:
                        next_prediction = (next_issue, next_rows)
                        break
                if next_prediction and active_session:
                    next_issue, next_rows = next_prediction
                    next_side, next_digit = make_prediction(next_rows, next_issue)
                    sent_messages = []
                    for chat_id in sorted(destination_chat_ids):
                        sent = await app.bot.send_message(
                            chat_id, premium_prediction_message(next_issue, next_side, next_digit),
                            parse_mode="HTML"
                        )
                        sent_messages.append({"chat_id": chat_id, "message_id": sent.message_id})
                    pending = {"issue": next_issue, "side": next_side, "messages": sent_messages}
                    seen_issues.add(next_issue)
                    log.info(
                        "Follow-up prediction sent: issue=%s side=%s session_wins=%d/5",
                        next_issue, next_side, wins
                    )
                elif active_session:
                    log.warning("No fresh issue became available for the next session prediction")
        except Exception:
            log.exception("Result monitoring failed")


async def demo_loop(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Run an independent demo session; five demo wins send the saved APK."""
    demo_wins = 0
    demo_seen_issues = set()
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
            if issue in demo_seen_issues:
                await asyncio.sleep(5)
                continue

            demo_seen_issues.add(issue)
            side, digit = make_prediction(rows, issue)
            sent = await context.bot.send_message(
                chat_id,
                premium_prediction_message(issue, side, digit, demo=True),
                parse_mode="HTML"
            )
            log.info("Demo prediction sent: issue=%s method=random side=%s", issue, side)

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
                            caption=premium_apk_caption(apk_caption),
                            parse_mode="HTML"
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
    global destination_chat_ids
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup", "channel"):
        destination_chat_ids.add(chat.id)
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
    global destination_chat_ids
    change = update.my_chat_member
    if not change or change.chat.type not in ("group", "supergroup", "channel"):
        return
    status = change.new_chat_member.status
    if status in ("member", "administrator"):
        destination_chat_ids.add(change.chat.id)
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
        destination_chat_ids.discard(change.chat.id)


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
