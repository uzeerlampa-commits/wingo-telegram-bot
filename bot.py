import asyncio
import logging
import math
import html
import os
import random
import io

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError, PhoneCodeExpiredError, PhoneCodeInvalidError
import qrcode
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
TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0") or "0")
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
TELEGRAM_SESSION = os.getenv("TELEGRAM_SESSION", "")
user_client = None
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


def make_prediction(rows, next_issue=None):
    """Generate a fresh formula with random coefficients, constants and windows."""
    numbers = [result_digit(row) for row in rows]
    numbers = [n for n in numbers if n is not None][:30]

    if not numbers:
        digit = rng.randrange(10)
        side = "BIG" if digit >= 5 else "SMALL"
        live_stats["random"] += 1
        log.info("Prediction method=randomized-formula-fallback issue=%s", next_issue)
        return side, digit

    sides = [1 if n >= 5 else -1 for n in numbers]
    last = sides[0]

    # Random constants control feature windows and pattern thresholds.
    short_window = min(len(sides), rng.randint(3, 8))
    long_window = min(len(sides), rng.randint(max( short_window, 6), 20))
    alternation_window = min(len(sides), rng.randint(4, 9))
    alternation_threshold = rng.randint(2, max(2, alternation_window - 1))
    streak_parity_constant = rng.randint(2, 5)
    high_digit_threshold = rng.randint(6, 9)
    gap_cap = rng.randint(4, 15)
    number_window = min(len(numbers), rng.randint(5, 20))
    distance_constant = rng.randint(5, 12)
    score_bias = rng.randint(-8, 8)

    recent_short = sides[:short_window]
    recent_long = sides[:long_window]
    streak = 0
    for value in sides:
        if value != last:
            break
        streak += 1
    alternations = sum(
        1 for i in range(1, alternation_window)
        if sides[i] != sides[i - 1]
    )

    # Signals are history-derived; every coefficient and additive constant
    # is newly sampled for this single prediction.
    trig_terms = [_random_trig_value() for _ in range(rng.randint(2, 5))]
    signals = [
        last,
        sum(recent_short) / len(recent_short),
        sum(recent_long) / len(recent_long),
        last if streak % streak_parity_constant else -last,
        1 if alternations >= alternation_threshold else -1,
        1 if numbers[0] % 2 else -1,
        1 if numbers[0] >= high_digit_threshold else -1,
        *[term[0] for term in trig_terms],
    ]
    coefficients = [
        rng.choice((-1, 1)) * rng.randint(1, 12) for _ in signals
    ]
    side_score = sum(c * s for c, s in zip(coefficients, signals)) + score_bias
    side = ("BIG" if side_score > 0 else "SMALL") if side_score else rng.choice(("BIG", "SMALL"))

    # Independently randomize number-selection coefficients and constants.
    candidates = list(range(5, 10)) if side == "BIG" else list(range(0, 5))
    number_trig = _random_trig_value()
    number_coefficients = [
        rng.choice((-1, 1)) * rng.randint(1, 12) for _ in range(5)
    ]
    number_constants = [
        rng.randint(-6, 6) for _ in range(5)
    ]
    recent = numbers[:number_window]
    scored = []
    for candidate in candidates:
        try:
            gap = recent.index(candidate)
        except ValueError:
            gap = number_window + 1
        frequency = recent.count(candidate)
        parity_match = int(candidate % 2 == numbers[0] % 2)
        distance_score = distance_constant - abs(candidate - numbers[0])
        features = (
            min(gap, gap_cap),
            frequency,
            parity_match,
            distance_score,
            number_trig[0] * (candidate + 1),
        )
        score = sum(
            coefficient * feature + constant
            for coefficient, feature, constant
            in zip(number_coefficients, features, number_constants)
        )
        scored.append((score, candidate))

    best_score = max(score for score, _ in scored)
    best_digits = [candidate for score, candidate in scored if score == best_score]
    digit = rng.choice(best_digits)

    live_stats["random"] += 1
    log.info(
        "Prediction method=fully-randomized-formula issue=%s side=%s digit=%s "
        "side_coefficients=%s number_coefficients=%s score_bias=%s "
        "number_constants=%s windows=%s thresholds=%s trig_terms=%s number_trig=%s",
        next_issue, side, digit, coefficients, number_coefficients,
        score_bias, number_constants,
        (short_window, long_window, alternation_window, number_window),
        (alternation_threshold, streak_parity_constant, high_digit_threshold, gap_cap, distance_constant),
        [(name, angle, op, round(constant, 3)) for _, name, angle, op, constant in trig_terms],
        (number_trig[1], number_trig[2], number_trig[3], round(number_trig[4], 3))
    )
    return side, digit


# Port of the HTML's S1 HYBRID engine. API rows are newest-first.
s1_period_counter = 0


def _side(number):
    return "BIG" if number >= 5 else "SMALL"


def _pattern_prediction(numbers):
    if len(numbers) < 3:
        return ("BIG", 50)
    prefix = "".join("B" if n >= 5 else "S" for n in numbers[:min(len(numbers), 11)])
    matches = []
    for code in range(4096):
        pattern = "".join("B" if code & (1 << j) else "S" for j in range(11, -1, -1))
        if pattern.startswith(prefix) and len(prefix) < len(pattern):
            matches.append(pattern[len(prefix)])
    if not matches:
        return None
    big_count = matches.count("B")
    small_count = matches.count("S")
    total = len(matches)
    predicted = "BIG" if big_count >= small_count else "SMALL"
    confidence = min(95, 55 + round(max(big_count, small_count) / total * 40))
    return predicted, confidence


def _rifu_prediction(numbers, counter):
    if not numbers:
        return "BIG", 70
    sides = [_side(n) for n in numbers[:12]]
    last_side = sides[-1]
    pc = counter + 1
    predicted, confidence = None, 72
    if pc >= 5:
        pc = 0
        last8 = sides[-8:]
        predicted = "BIG" if last8.count("BIG") >= 4 else "SMALL"
        confidence = 88
    if predicted is None and len(sides) >= 5:
        count = 0
        for value in reversed(sides):
            if value == last_side:
                count += 1
            else:
                break
        if count >= 5:
            predicted, confidence = last_side, 92
    if predicted is None and len(sides) >= 3:
        last3 = sides[-3:]
        if last3 == ["BIG", "SMALL", "BIG"]:
            predicted, confidence = "BIG", 84
        elif last3 == ["SMALL", "BIG", "SMALL"]:
            predicted, confidence = "SMALL", 84
    if predicted is None and len(sides) >= 7:
        last7 = sides[-7:]
        if all(last7[i] != last7[i - 1] for i in range(1, 7)):
            predicted, confidence = last7[-1], 90
    if predicted is None:
        last5 = sides[-5:]
        bigs = last5.count("BIG")
        if bigs >= 4:
            predicted = "SMALL"
        elif bigs <= 1:
            predicted = "BIG"
        else:
            predicted = "SMALL" if last_side == "BIG" else "BIG"
        confidence = 76
    return predicted, confidence


def _ultimate_prediction(numbers):
    periods = [{"number": n, "side": _side(n)} for n in numbers[:30]]
    if len(periods) < 8:
        return "BIG", 60
    score = {"BIG": 0.0, "SMALL": 0.0}
    weights = {"mirror": 3, "ema": 2, "gap": 1, "cluster": 2, "trend": 2}
    sides = [p["side"] for p in periods]
    first5 = sides[:5]
    if first5[0] == first5[4] and first5[1] == first5[3]:
        vote = "SMALL" if first5[0] == "BIG" else "BIG"
        score[vote] += weights["mirror"] * 1.5
    max_streak, current_streak = 1, 1
    for i in range(1, len(sides)):
        if sides[i] == sides[i - 1]:
            current_streak += 1
            max_streak = max(max_streak, current_streak)
        else:
            current_streak = 1
    if max_streak >= 4:
        streak_side = sides[0]
        if max_streak >= 6:
            score["SMALL" if streak_side == "BIG" else "BIG"] += 4
        else:
            score[streak_side] += 2
    if len(periods) >= 5:
        last5 = sides[-5:]
        if all(last5[i] != last5[i - 1] for i in range(1, 5)):
            score["SMALL" if last5[4] == "BIG" else "BIG"] += 3
        if last5[0] == last5[1] and last5[3] == last5[4] and last5[0] == last5[4]:
            score[last5[0]] += 3
    fib_score = 0
    fib_weights = [8, 5, 3, 2, 1, 1, 0, 0]
    for i, number in enumerate(numbers[:8]):
        fib_score += (1 if number >= 5 else -1) * fib_weights[i]
    score["BIG" if fib_score > 0 else "SMALL"] += 2
    diff = abs(score["BIG"] - score["SMALL"])
    confidence = 95 if diff >= 5 else 90 if diff >= 4 else 85 if diff >= 3 else 78 if diff >= 2 else 70
    return ("BIG" if score["BIG"] >= score["SMALL"] else "SMALL"), confidence


def _ratio_prediction(numbers):
    if len(numbers) < 20:
        return None
    ratio = sum(1 for n in numbers[:30] if n >= 5) / min(30, len(numbers[:30]))
    predicted = "SMALL" if ratio >= 0.5 else "BIG"
    confidence = min(95, round(70 + abs(ratio - 0.5) * 60))
    return predicted, confidence


def _two_level_prediction(numbers):
    if len(numbers) < 6:
        return None
    sides = [_side(n) for n in numbers[:10]]
    last2 = sides[:2]
    if last2[0] == last2[1]:
        match_count = win_count = 0
        for i in range(len(sides) - 3):
            if sides[i] == sides[i + 1] == last2[0]:
                match_count += 1
                if i + 2 < len(sides) and sides[i + 2] == sides[i]:
                    win_count += 1
        if match_count >= 2 and win_count >= 1:
            return last2[0], 92
        return last2[0], 78
    if len(sides) >= 4:
        alt = sides[:4]
        if all(alt[i] != alt[i - 1] for i in range(1, 4)):
            return ("SMALL" if sides[0] == "BIG" else "BIG"), 85
    return sides[0], 72


def _predict_number(numbers, side, next_issue):
    candidates = list(range(0, 5)) if side == "SMALL" else list(range(5, 10))
    nums = numbers[:20]
    if not nums:
        return random.choice(candidates)
    last_num = nums[0]
    prev_num = nums[1] if len(nums) > 1 else last_num
    transition_hits = {}
    for i in range(1, len(nums)):
        if nums[i] == last_num:
            transition_hits[nums[i - 1]] = transition_hits.get(nums[i - 1], 0) + 1
    recent5 = nums[:5]
    odd_count = sum(n % 2 for n in recent5)
    even_count = len(recent5) - odd_count
    prefer_parity = 0 if odd_count >= 4 else 1 if even_count >= 4 else (1 if last_num % 2 == 0 else 0)
    step_count = min(5, len(nums) - 1)
    avg_step = (sum(abs(nums[i] - nums[i + 1]) for i in range(step_count)) / step_count) if step_count else 3
    period_digit = int(str(next_issue)[-2:]) if str(next_issue)[-2:].isdigit() else 0
    scored = []
    for number in candidates:
        score = transition_hits.get(number, 0) * 3.4
        try:
            gap = nums.index(number)
        except ValueError:
            gap = -1
        if gap == -1:
            score += 3.8
        elif 3 <= gap <= 9:
            score += 2.6 + gap * 0.25
        elif gap == 0:
            score -= 3.2
        else:
            score += gap * 0.4
        freq12 = nums[:12].count(number)
        score += 1.4 if freq12 == 1 else 1.1 if freq12 == 0 else -freq12 * 0.9
        if number % 2 == prefer_parity:
            score += 1.35
        step_diff = abs(abs(number - last_num) - avg_step)
        score += max(0, 2.0 - step_diff * 0.45)
        drift = (last_num + prev_num + period_digit) % 5
        if number % 5 == drift:
            score += 0.75
        scored.append((score, number))
    return max(scored)[1]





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


async def login_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Begin phone-number + Telegram OTP login for the owner's personal account."""
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Security ke liye /login_user bot ke private chat mein chalao.")
        return
    if not TELEGRAM_API_ID or not TELEGRAM_API_HASH:
        await update.effective_message.reply_text("TELEGRAM_API_ID / TELEGRAM_API_HASH missing or invalid. Railway Variables check karo.")
        return
    if TELEGRAM_SESSION:
        await update.effective_message.reply_text("TELEGRAM_SESSION already configured. Pehle existing session disconnect/remove karo.")
        return
    old = context.user_data.get("login_client")
    if old:
        try:
            await old.disconnect()
        except Exception:
            pass
    client = TelegramClient(StringSession(), TELEGRAM_API_ID, TELEGRAM_API_HASH)
    try:
        await client.connect()
        context.user_data["login_client"] = client
        context.user_data["login_state"] = "phone"
        await update.effective_message.reply_text(
            "Apna Telegram phone number country code ke saath bhejo (example: +91XXXXXXXXXX). "
            "Number sirf is private bot chat mein bhejna. Cancel karne ke liye /cancel_login."
        )
    except Exception:
        log.exception("Telegram phone login start failed")
        await client.disconnect()
        await update.effective_message.reply_text("Login start nahi hua. API ID/HASH check karke dobara try karo.")


async def cancel_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    client = context.user_data.pop("login_client", None)
    context.user_data.pop("login_state", None)
    context.user_data.pop("login_phone", None)
    context.user_data.pop("login_phone_code_hash", None)
    if client:
        await client.disconnect()
    await update.effective_message.reply_text("Login cancelled.")


async def login_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle phone, OTP and optional 2FA password. Never log credentials."""
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    state = context.user_data.get("login_state")
    if state not in ("phone", "otp", "password"):
        return
    msg = update.effective_message
    value = (msg.text or "").strip()
    try:
        await msg.delete()
    except Exception:
        pass
    client = context.user_data.get("login_client")
    if not client:
        context.user_data.pop("login_state", None)
        await context.bot.send_message(ADMIN_ID, "Login session expire ho gayi. /login_user dobara bhejo.")
        return
    try:
        if state == "phone":
            phone = value.replace(" ", "").replace("-", "")
            if not phone.startswith("+") or not phone[1:].isdigit():
                await context.bot.send_message(ADMIN_ID, "Valid number country code ke saath bhejo, example +91XXXXXXXXXX.")
                return
            sent = await client.send_code_request(phone)
            context.user_data["login_phone"] = phone
            context.user_data["login_phone_code_hash"] = sent.phone_code_hash
            context.user_data["login_state"] = "otp"
            await context.bot.send_message(
                ADMIN_ID,
                "Telegram ne login code bheja hai. Code yahan bhejo. Code kisi aur ko share mat karna."
            )
        elif state == "otp":
            code = "".join(ch for ch in value if ch.isdigit())
            if not code:
                await context.bot.send_message(ADMIN_ID, "Telegram ka numeric login code bhejo.")
                return
            try:
                await client.sign_in(
                    phone=context.user_data["login_phone"],
                    code=code,
                    phone_code_hash=context.user_data["login_phone_code_hash"],
                )
            except PhoneCodeExpiredError:
                # Telegram may invalidate a code after a resend or a stale attempt.
                # Request a fresh code and replace the hash instead of destroying the login flow.
                sent = await client.send_code_request(context.user_data["login_phone"])
                context.user_data["login_phone_code_hash"] = sent.phone_code_hash
                context.user_data["login_state"] = "otp"
                await context.bot.send_message(
                    ADMIN_ID,
                    "Purana OTP expire ho gaya tha. Telegram se abhi jo naya login code aaya hai, wahi bhejo. "
                    "Sirf latest code use karo; baar-baar /login_user mat bhejna."
                )
                return
            except PhoneCodeInvalidError:
                await context.bot.send_message(
                    ADMIN_ID,
                    "OTP galat hai. Telegram ka latest code dobara check karke bhejo. "
                    "Code expire ho gaya ho to /cancel_login karke fresh login start karo."
                )
                return
            except SessionPasswordNeededError:
                context.user_data["login_state"] = "password"
                await context.bot.send_message(
                    ADMIN_ID,
                    "Telegram Two-Step Verification enabled hai. Apna 2FA password bhejo. "
                    "Ye private chat message process ke baad delete kar diya jayega."
                )
                return
            session_string = client.session.save()
            await client.disconnect()
            context.user_data.pop("login_client", None)
            context.user_data.pop("login_state", None)
            context.user_data.pop("login_phone", None)
            context.user_data.pop("login_phone_code_hash", None)
            await context.bot.send_message(
                ADMIN_ID,
                "Phone + OTP login successful. Neeche wali session string ko Railway Variables mein "
                "TELEGRAM_SESSION ke naam se set karo, phir is message ko delete kar do. "
                "Ye string account access credential hai—kisi ko share mat karna.\n\n"
                + session_string
            )
        elif state == "password":
            await client.sign_in(password=value)
            session_string = client.session.save()
            await client.disconnect()
            context.user_data.pop("login_client", None)
            context.user_data.pop("login_state", None)
            context.user_data.pop("login_phone", None)
            context.user_data.pop("login_phone_code_hash", None)
            await context.bot.send_message(
                ADMIN_ID,
                "2FA verification successful. Railway Variables mein TELEGRAM_SESSION set karo "
                "aur is message ko turant delete kar do. Session string kisi ko share mat karna.\n\n"
                + session_string
            )
    except Exception as exc:
        log.exception("Telegram phone login step failed")
        await context.bot.send_message(
            ADMIN_ID,
            f"Login step failed ({type(exc).__name__}). /cancel_login karke /login_user dobara try karo."
        )
        client = context.user_data.pop("login_client", None)
        context.user_data.pop("login_state", None)
        if client:
            await client.disconnect()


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
    app.add_handler(CommandHandler("login_user", login_user))
    app.add_handler(CommandHandler("cancel_login", cancel_login))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, login_text), group=1)
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CallbackQueryHandler(demo_buttons, pattern=r"^demo_(start|stop):-?\d+$"))
    app.add_handler(ChatMemberHandler(my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.Document.ALL, save_apk))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
