#!/usr/bin/env python3
import os
import re
import uuid
import random
import asyncio
import sqlite3
import logging
import datetime
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import TimedOut, RetryAfter, NetworkError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9207635978:AAFUumGPP2kwdoJBZTwbqaVzTgHQKwcgSgY").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8579619026"))
DB_FILE = "naturals_bot.db"
BASE = "https://api.famepilot.com/loyalty/public/"
DOMAIN = "rewards.naturalicecreams.in"
TIMEOUT = 25
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# Global HTTP Session for low CPU & memory reuse
HTTP = requests.Session()
_retry = Retry(total=2, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
HTTP.mount("https://", HTTPAdapter(max_retries=_retry, pool_connections=10, pool_maxsize=10))

USER_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Add Number", "📊 All Status"],
        ["🎮 Auto Play All", "⏹ Stop All"],
        ["🚪 Manage / Logout", "ℹ️ Help"],
    ],
    resize_keyboard=True,
)
ADMIN_MENU = ReplyKeyboardMarkup(
    [
        ["👥 Total Users", "📢 Broadcast"],
        ["➕ Add Channel", "📋 List Channels"],
        ["➖ Remove Channel", "🔙 User Menu"],
    ],
    resize_keyboard=True,
)

# Key: (user_id, account_id) -> asyncio.Task
ACTIVE_AUTO_TASKS = {}

def db():
    con = sqlite3.connect(DB_FILE, timeout=15)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            phone TEXT NOT NULL,
            token TEXT NOT NULL,
            device_id TEXT NOT NULL,
            auto_play INTEGER DEFAULT 0,
            UNIQUE(user_id, phone)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS channels (
            channel TEXT PRIMARY KEY
        )""")

def save_user(user_id, username=None):
    with db() as con:
        con.execute("INSERT OR IGNORE INTO users(user_id, username) VALUES (?, ?)", (user_id, username))
        if username:
            con.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))

def add_or_update_account(user_id, phone, token, device_id):
    with db() as con:
        con.execute("""
            INSERT INTO accounts(user_id, phone, token, device_id, auto_play)
            VALUES (?, ?, ?, ?, 0)
            ON CONFLICT(user_id, phone) DO UPDATE SET
                token=excluded.token,
                device_id=excluded.device_id
        """, (user_id, phone, token, device_id))

def get_accounts(user_id):
    with db() as con:
        return con.execute("SELECT * FROM accounts WHERE user_id=? ORDER BY id", (user_id,)).fetchall()

def get_account_by_id(account_id, user_id=None):
    with db() as con:
        if user_id is not None:
            return con.execute("SELECT * FROM accounts WHERE id=? AND user_id=?", (account_id, user_id)).fetchone()
        return con.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()

def set_account_autoplay(account_id, state: int):
    with db() as con:
        con.execute("UPDATE accounts SET auto_play=? WHERE id=?", (state, account_id))

def delete_account(account_id, user_id):
    with db() as con:
        con.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (account_id, user_id))

def mask_phone(phone: str) -> str:
    if len(phone) >= 10:
        return f"{phone[:2]}XXXX{phone[-4:]}"
    return phone

def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID

async def safe_send(bot, chat_id: int, text: str, retries: int = 3):
    """Telegram TimedOut / NetworkError / RetryAfter ko safely handle karta hai."""
    for attempt in range(retries):
        try:
            await bot.send_message(chat_id, text)
            return True
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 1.0)
        except (TimedOut, NetworkError):
            if attempt < retries - 1:
                await asyncio.sleep(4 * (attempt + 1))
            else:
                log.warning(f"safe_send timeout for chat_id={chat_id}")
        except Exception as e:
            log.warning(f"safe_send error for chat_id={chat_id}: {e}")
            return False
    return False

def calc_wait_until_next_hour_ist(msg: str = ""):
    """IST (UTC+5:30) ke hisaab se exact next reset time calculate karta hai."""
    now = datetime.datetime.now(IST)
    m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", msg or "", re.IGNORECASE)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ampm = m.group(3).upper()
        if ampm == "PM" and hh != 12:
            hh += 12
        elif ampm == "AM" and hh == 12:
            hh = 0
        target = now.replace(hour=hh, minute=mm, second=15, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        wait_secs = max(5.0, (target - now).total_seconds())
        return wait_secs, target.strftime("%I:%M %p IST")

    next_hour = (now + datetime.timedelta(hours=1)).replace(minute=0, second=15, microsecond=0)
    wait_secs = max(5.0, (next_hour - now).total_seconds())
    return wait_secs, next_hour.strftime("%I:%M %p IST")

def api_call(path, method="GET", body=None, token=None, device_id=None):
    headers = {
        "Content-Type": "application/json",
        "X-Loyalty-Domain": DOMAIN,
        "X-Device-Id": device_id or "",
        "Accept": "application/json",
        "Origin": "https://rewards.naturalicecreams.in",
        "Referer": "https://rewards.naturalicecreams.in/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 15; SM-S938B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        res = HTTP.request(method, BASE + path.lstrip("/"), headers=headers, json=body, timeout=TIMEOUT)
    except Exception as e:
        return {"success": False, "code": "network", "message": f"Network error: {e}"}
    try:
        data = res.json()
    except ValueError:
        return {"success": False, "message": "Unreadable API response"}
    if res.status_code >= 400 and "success" not in data:
        return {"success": False, "code": f"http_{res.status_code}", "message": data.get("message", "API error")}
    return data

def gen_santa_stats(rng):
    for _ in range(100):  # Lowered iterations for low CPU usage
        t_steps = int(max(46, min(71, round(rng.gauss(58, 5)))))
        p_catch = rng.uniform(0.78, 0.94)
        q_coal = rng.uniform(0.08, 0.30)
        stack = combo = top = scoops = golds = coal = serves = misses = 0
        score = 0.0
        for i in range(t_steps):
            tsec = (i / max(1, t_steps - 1)) * 30.0
            r = rng.random()
            if tsec >= 3.0 and r < 0.15:
                kind = "coal"
            elif tsec >= 5.0 and r > 0.90:
                kind = "gold"
            else:
                kind = "scoop"
            if kind == "coal":
                if rng.random() < q_coal:
                    score = max(0.0, round(score - 1.5, 2))
                    combo = 0
                    coal += 1
                    if stack > 0:
                        stack -= 1
            else:
                if rng.random() < p_catch:
                    combo += 1
                    top = max(top, combo)
                    pts = 1 if kind == "scoop" else 2
                    score = round(score + pts * min(1 + combo // 4, 5), 2)
                    if kind == "scoop":
                        scoops += 1
                    else:
                        golds += 1
                    stack += 1
                    if stack >= 4:
                        serves += 1
                        score = round(score + 10, 2)
                        stack = 0
                else:
                    misses += 1
                    combo = 0
        if 100 <= score <= 520 and top <= 70:
            return {
                "score": score, "scoops": scoops, "golds": golds,
                "coal_hits": coal, "serves": serves, "top_streak": top, "misses": misses,
            }
    return {"score": 150.0, "scoops": 35, "golds": 3, "coal_hits": 2, "serves": 8, "top_streak": 12, "misses": 4}

def get_channels():
    with db() as con:
        return [r["channel"] for r in con.execute("SELECT channel FROM channels ORDER BY channel").fetchall()]

async def check_membership(user_id, context):
    for ch in get_channels():
        try:
            m = await context.bot.get_chat_member(ch, user_id)
            if m.status not in ("member", "administrator", "creator"):
                return False, ch
        except Exception:
            return False, ch
    return True, None

async def gate(update, context):
    ok, missing = await check_membership(update.effective_user.id, context)
    if ok:
        return True
    await update.effective_message.reply_text(f"Pehle channel join karo: {missing}\nJoin karke /start bhejo.")
    return False

async def run_auto_play_loop(user_id: int, account_id: int, bot, start_delay: float = 0.0):
    if start_delay > 0:
        await asyncio.sleep(start_delay)
    rng = random.Random()
    plays = 0
    total_pts = 0.0
    key = (user_id, account_id)
    try:
        while True:
            try:
                acc = get_account_by_id(account_id, user_id)
                if not acc or not acc["token"]:
                    await safe_send(bot, user_id, "❌ Account removed ya token missing. Loop stopped.")
                    break
                tag = mask_phone(acc["phone"])

                start_res = await asyncio.to_thread(
                    api_call, "games/santa-catch/start/", "POST", {}, acc["token"], acc["device_id"]
                )
                if not start_res.get("success"):
                    msg = start_res.get("message") or str(start_res)
                    if "plays for this hour" in msg.lower() or "next plays from" in msg.lower():
                        wait_secs, target_str = calc_wait_until_next_hour_ist(msg)
                        mins = max(1, round(wait_secs / 60))
                        await safe_send(
                            bot, user_id,
                            f"⏳ [{tag}] Hourly limit reached!\n"
                            f"Bot ~{mins} min baad ({target_str}) automatic resume hoga."
                        )
                        await asyncio.sleep(wait_secs)
                        continue
                    elif start_res.get("code") == "token_invalid":
                        await safe_send(bot, user_id, f"❌ [{tag}] Token expire ho gaya! Dobara Add Number karo.")
                        set_account_autoplay(account_id, 0)
                        break
                    elif start_res.get("code") == "network":
                        await asyncio.sleep(30)
                        continue
                    else:
                        await safe_send(bot, user_id, f"⏹ [{tag}] Auto Play ruk gaya: {msg}")
                        set_account_autoplay(account_id, 0)
                        break

                data = start_res.get("data") or {}
                session = data.get("session")
                seconds = data.get("seconds", 30)
                await asyncio.sleep(rng.uniform(seconds + 1.5, seconds + 3.0))

                body = gen_santa_stats(rng)
                body["session"] = session
                body["device_id"] = acc["device_id"]

                play_res = await asyncio.to_thread(
                    api_call, "games/santa-catch/play/", "POST", body, acc["token"], acc["device_id"]
                )
                if play_res.get("success"):
                    d = play_res.get("data") or {}
                    plays += 1
                    pts = float(d.get("points", 0) or 0)
                    total_pts += pts
                    await safe_send(
                        bot, user_id, f"🎮 [{tag}] Play #{plays} | Score: {d.get('score')} | +{pts} pts"
                    )
                else:
                    await safe_send(bot, user_id, f"⚠️ [{tag}] Play failed: {play_res.get('message') or play_res}")

                await asyncio.sleep(rng.uniform(22.0, 32.0))

            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f"Loop error ({user_id}, {account_id}): {e}")
                await asyncio.sleep(25)

    except asyncio.CancelledError:
        acc = get_account_by_id(account_id, user_id)
        tag = mask_phone(acc["phone"]) if acc else f"ID:{account_id}"
        await safe_send(bot, user_id, f"🛑 [{tag}] Stopped. Plays: {plays} | Earned: +{total_pts:.1f} pts")
    finally:
        ACTIVE_AUTO_TASKS.pop(key, None)

def start_account_task(user_id: int, account_id: int, bot, start_delay: float = 0.0) -> bool:
    key = (user_id, account_id)
    existing = ACTIVE_AUTO_TASKS.get(key)
    if existing and not existing.done():
        return False
    set_account_autoplay(account_id, 1)
    ACTIVE_AUTO_TASKS[key] = asyncio.create_task(run_auto_play_loop(user_id, account_id, bot, start_delay))
    return True

def stop_account_task(user_id: int, account_id: int) -> bool:
    set_account_autoplay(account_id, 0)
    key = (user_id, account_id)
    existing = ACTIVE_AUTO_TASKS.get(key)
    if existing and not existing.done():
        existing.cancel()
        return True
    return False

async def resume_on_startup(app: Application):
    with db() as con:
        rows = con.execute("SELECT user_id, id, phone FROM accounts WHERE auto_play=1").fetchall()
    resumed = 0
    for idx, r in enumerate(rows):
        # Staggered delay (3s per account) to prevent startup CPU spike on Wispbyte
        if start_account_task(r["user_id"], r["id"], app.bot, start_delay=idx * 3.0):
            resumed += 1
            await safe_send(
                app.bot, r["user_id"],
                f"🔄 Server restart ke baad [{mask_phone(r['phone'])}] Auto-Play automatic resume ho gaya!"
            )
    if resumed:
        log.info(f"Auto-resumed {resumed} account(s) on startup.")

async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, (TimedOut, NetworkError, RetryAfter)):
        log.warning(f"Network blip handled: {err}")
    else:
        log.error(f"Unhandled bot error: {err}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    save_user(u.id, u.username)
    if not await gate(update, context):
        return
    await update.message.reply_text(
        "🍦 Naturals Rewards Multi-Account Bot (Anti-Crash Edition)\n"
        "Neeche buttons se multiple numbers add karo aur sabko ek saath Auto Play par lagao!",
        reply_markup=ADMIN_MENU if is_admin(u.id) else USER_MENU
    )

async def help_cmd(update, context):
    await update.message.reply_text(
        "Commands & Buttons:\n"
        "➕ Add Number - Naya WhatsApp number login karo\n"
        "📊 All Status - Saare numbers ka points balance dekho\n"
        "🎮 Auto Play All - Saare logged-in numbers ek saath chalao\n"
        "⏹ Stop All - Saare running tasks roko\n"
        "🚪 Manage / Logout - Kisi ek number ko Start/Stop ya Logout karo"
    )

async def show_all_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    uid = update.effective_user.id
    accs = get_accounts(uid)
    if not accs:
        await update.message.reply_text("Abhi koi number login nahi hai. ➕ Add Number dabao.")
        return
    status_msg = await update.message.reply_text(f"⏳ Checking status for {len(accs)} account(s)...")
    lines = ["📊 *All Accounts Status*\n"]
    total_bal = 0.0
    for idx, acc in enumerate(accs, 1):
        tag = mask_phone(acc["phone"])
        running = "🟢 ON" if (uid, acc["id"]) in ACTIVE_AUTO_TASKS and not ACTIVE_AUTO_TASKS[(uid, acc["id"])].done() else "🔴 OFF"
        res = await asyncio.to_thread(api_call, "home/", "GET", None, acc["token"], acc["device_id"])
        if res.get("success"):
            d = res.get("data") or {}
            bal = float((d.get("points") or {}).get("balance", 0) or 0)
            total_bal += bal
            lines.append(f"{idx}. `{tag}` | {running} | Points: *{bal:.1f}*")
        else:
            lines.append(f"{idx}. `{tag}` | {running} | ⚠️ Error: {res.get('message', 'Failed')}")
    lines.append(f"\n💰 *Total Points:* `{total_bal:.1f}`")
    try:
        await status_msg.edit_text("\n".join(lines), parse_mode="Markdown")
    except Exception:
        await safe_send(context.bot, uid, "\n".join(lines))

async def manage_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    uid = update.effective_user.id
    accs = get_accounts(uid)
    if not accs:
        await update.message.reply_text("Koi number login nahi hai. ➕ Add Number dabao.")
        return
    buttons = []
    for acc in accs:
        tag = mask_phone(acc["phone"])
        is_on = (uid, acc["id"]) in ACTIVE_AUTO_TASKS and not ACTIVE_AUTO_TASKS[(uid, acc["id"])].done()
        toggle_txt = f"⏹ Stop {tag}" if is_on else f"▶️ Start {tag}"
        buttons.append([
            InlineKeyboardButton(toggle_txt, callback_data=f"toggle_{acc['id']}"),
            InlineKeyboardButton("🚪 Logout", callback_data=f"logout_{acc['id']}")
        ])
    await update.effective_message.reply_text(
        "⚙️ *Manage Accounts:*\nKisi bhi number ko Start/Stop ya Logout karo:",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode="Markdown"
    )

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass
    uid = query.from_user.id
    data = query.data or ""

    if data.startswith("toggle_"):
        acc_id = int(data.split("_")[1])
        acc = get_account_by_id(acc_id, uid)
        if not acc:
            await query.edit_message_text("Account nahi mila.")
            return
        tag = mask_phone(acc["phone"])
        if stop_account_task(uid, acc_id):
            await safe_send(context.bot, uid, f"⏹ [{tag}] Stop request bhej di gayi hai.")
        else:
            start_account_task(uid, acc_id, context.bot)
            await safe_send(context.bot, uid, f"🎮 [{tag}] Auto Play start ho gaya!")
        await manage_accounts(update, context)

    elif data.startswith("logout_"):
        acc_id = int(data.split("_")[1])
        acc = get_account_by_id(acc_id, uid)
        if not acc:
            await query.edit_message_text("Account pehle hi remove ho chuka hai.")
            return
        tag = mask_phone(acc["phone"])
        stop_account_task(uid, acc_id)
        delete_account(acc_id, uid)
        await query.edit_message_text(f"✅ [{tag}] successfully logout & remove ho gaya!")

async def admin_panel(update, context):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("⚙️ Admin Panel", reply_markup=ADMIN_MENU)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    save_user(uid, update.effective_user.username)

    if text == "➕ Add Number":
        if not await gate(update, context):
            return
        context.user_data["step"] = "phone"
        await update.message.reply_text("Apna 10-digit WhatsApp number bhejo (/cancel se ruko):")
        return

    if text == "📊 All Status":
        await show_all_status(update, context)
        return

    if text == "🎮 Auto Play All":
        if not await gate(update, context):
            return
        accs = get_accounts(uid)
        if not accs:
            await update.message.reply_text("Pehle ➕ Add Number karke account login karo.")
            return
        started = 0
        for idx, acc in enumerate(accs):
            if start_account_task(uid, acc["id"], context.bot, start_delay=idx * 2.5):
                started += 1
        await update.message.reply_text(f"🎮 {started} naye account(s) par Auto Play start ho gaya! (Total accounts: {len(accs)})")
        return

    if text == "⏹ Stop All":
        accs = get_accounts(uid)
        stopped = 0
        for acc in accs:
            if stop_account_task(uid, acc["id"]):
                stopped += 1
        await update.message.reply_text(f"⏹ {stopped} running account(s) ko stop karne ki request bhej di gayi.")
        return

    if text == "🚪 Manage / Logout":
        await manage_accounts(update, context)
        return

    if text == "ℹ️ Help":
        await help_cmd(update, context)
        return

    if text == "🔙 User Menu":
        await update.message.reply_text("User menu:", reply_markup=USER_MENU)
        return

    if is_admin(uid):
        if text == "👥 Total Users":
            with db() as con:
                c = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                a = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            await update.message.reply_text(f"👥 Users: {c}\n📱 Logged-in Numbers: {a}")
            return
        if text == "📢 Broadcast":
            context.user_data["step"] = "broadcast"
            await update.message.reply_text("Broadcast message bhejo (/cancel):")
            return
        if text == "➕ Add Channel":
            context.user_data["step"] = "add_channel"
            await update.message.reply_text("@channel username bhejo:")
            return
        if text == "📋 List Channels":
            chs = get_channels()
            await update.message.reply_text("\n".join(chs) if chs else "Koi channel nahi hai.")
            return
        if text == "➖ Remove Channel":
            context.user_data["step"] = "remove_channel"
            await update.message.reply_text("Remove karne wala @channel bhejo:")
            return

    step = context.user_data.get("step")
    if step == "phone":
        phone = "".join(c for c in text if c.isdigit())
        if phone.startswith("91") and len(phone) == 12:
            phone = phone[2:]
        if len(phone) != 10:
            await update.message.reply_text("Valid 10-digit number bhejo.")
            return
        dev = str(uuid.uuid4())
        r = await asyncio.to_thread(api_call, "otp/", "POST", {"phone": phone}, None, dev)
        if not r.get("success"):
            await update.message.reply_text(f"OTP failed: {r.get('message') or r}")
            return
        context.user_data["pending_phone"] = phone
        context.user_data["pending_dev"] = dev
        context.user_data["step"] = "otp"
        await update.message.reply_text(f"[{mask_phone(phone)}] par OTP bhej diya gaya. 4-digit OTP bhejo:")
        return

    if step == "otp":
        otp = "".join(c for c in text if c.isdigit())
        phone = context.user_data.get("pending_phone")
        dev = context.user_data.get("pending_dev") or str(uuid.uuid4())
        v = await asyncio.to_thread(
            api_call, "verify/", "POST", {"phone": phone, "otp": otp, "consent": True}, None, dev
        )
        token = ((v.get("data") or {}).get("token")) if v.get("success") else None
        if not token:
            await update.message.reply_text(f"Verify failed: {v.get('message') or v}")
            return
        add_or_update_account(uid, phone, token, dev)
        context.user_data.clear()
        await update.message.reply_text(
            f"✅ [{mask_phone(phone)}] add ho gaya! Aur numbers add karne ke liye ➕ Add Number dabao, ya 🎮 Auto Play All dabao.",
            reply_markup=USER_MENU
        )
        return

    if step == "add_channel" and is_admin(uid):
        ch = text.strip()
        await context.bot.get_chat(ch)
        with db() as con:
            con.execute("INSERT OR IGNORE INTO channels(channel) VALUES (?)", (ch,))
        context.user_data.pop("step", None)
        await update.message.reply_text(f"✅ Added: {ch}")
        return

    if step == "remove_channel" and is_admin(uid):
        with db() as con:
            con.execute("DELETE FROM channels WHERE channel=?", (text.strip(),))
        context.user_data.pop("step", None)
        await update.message.reply_text("Removed.")
        return

    if step == "broadcast" and is_admin(uid):
        context.user_data.pop("step", None)
        with db() as con:
            ids = [r[0] for r in con.execute("SELECT user_id FROM users").fetchall()]
        sent = failed = 0
        for target in ids:
            try:
                await context.bot.copy_message(target, update.effective_chat.id, update.message.message_id)
                sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(f"📢 Sent: {sent} | Failed: {failed}")
        return

async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("Cancelled.", reply_markup=ADMIN_MENU if is_admin(update.effective_user.id) else USER_MENU)

def main():
    if not BOT_TOKEN or not ADMIN_ID:
        raise SystemExit("BOT_TOKEN aur ADMIN_ID set karo.")
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .read_timeout(35)
        .write_timeout(35)
        .connect_timeout(25)
        .pool_timeout(25)
        .post_init(resume_on_startup)
        .build()
    )
    app.add_error_handler(global_error_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Anti-Crash Multi-Account Bot running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
