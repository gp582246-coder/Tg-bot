#!/usr/bin/env python3
import os
import re
import gzip
import math
import gc
import json
import uuid
import time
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

# ==============================================================================
# CONFIGURATION (Set BOT_TOKEN & ADMIN_ID in Wispbyte Env or edit defaults below)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9299123376:AAGT5MOuJvCFOe5rVpfOc3JtX-Bx3yyfVus").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8579619026"))
DEV_HANDLE = "@Harshitop_18"
POINT_VALUE_INR = float(os.getenv("POINT_VALUE_INR", "0.01"))
DB_FILE = "naturals_bot.db"

# Legacy Famepilot base (OTP / Verify / Home balance)
BASE = os.getenv("API_BASE_URL", "https://api.famepilot.com/loyalty/public/")
DOMAIN = "rewards.naturalicecreams.in"

# Exact Next.js Server Action config (from natural_santa_terminal.py & HttpCanary)
NEXT_BASE = "https://rewards.naturalicecreams.in"
NEXT_GAME_URL = f"{NEXT_BASE}/play/game"
NEXT_START_ACTION = os.getenv(
    "NEXT_START_ACTION",
    "00fedc5343ae67308eccb67274cdb3581025906338",
).strip()
NEXT_SUBMIT_ACTION = os.getenv(
    "NEXT_SUBMIT_ACTION",
    "40c446939f8f8f7f1b839e861e9d4af703a1af6bb9",
).strip()
NEXT_ROUTER_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A%5B%22play%22%2C"
    "%7B%22children%22%3A%5B%22game%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2C"
    "null%2Cnull%2C162%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2C"
    "null%2C66%5D%7D%2Cnull%2Cnull%2C18%5D"
)
DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 16; RMX3998 Build/BP2A.250605.015) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.8154.107 Mobile Safari/537.36"
)

TIMEOUT = 25
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
BOT_START_TIME = datetime.datetime.now(IST)

def pts_to_inr(pts: float) -> float:
    return float(pts or 0) * POINT_VALUE_INR

def fmt_inr(pts: float) -> str:
    return f"₹{pts_to_inr(pts):,.2f}"

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# Global HTTP Session (with periodic/on-reset recycle to prevent ~30m stale keep-alive/session drift)
_HTTP_LOCK = asyncio.Lock() if False else __import__("threading").Lock()
_HTTP_CREATED_AT = time.monotonic()
HTTP_MAX_AGE_SEC = int(os.getenv("HTTP_MAX_AGE_SEC", "900"))

def _build_http_session() -> requests.Session:
    s = requests.Session()
    r = Retry(total=2, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
    s.mount("https://", HTTPAdapter(max_retries=r, pool_connections=10, pool_maxsize=10))
    return s

HTTP = _build_http_session()

def reset_http_session(reason: str = ""):
    global HTTP, _HTTP_CREATED_AT
    with _HTTP_LOCK:
        old = HTTP
        HTTP = _build_http_session()
        _HTTP_CREATED_AT = time.monotonic()
        try:
            old.close()
        except Exception:
            pass
        if reason:
            print(f"[HTTP] Recycled session ({reason})", flush=True)

def maybe_recycle_http_session():
    if (time.monotonic() - _HTTP_CREATED_AT) >= HTTP_MAX_AGE_SEC:
        reset_http_session("age_ttl")

USER_MENU = ReplyKeyboardMarkup(
    [
        ["➕ Add Number", "📊 All Status"],
        ["🎮 Auto Play All", "⏹ Stop All"],
        ["🏆 Leaderboard", "🚪 Manage / Logout"],
        ["ℹ️ Help"],
    ],
    resize_keyboard=True,
)
ADMIN_MENU = ReplyKeyboardMarkup(
    [
        ["📊 Bot Stats", "📢 Broadcast"],
        ["➕ Add Channel", "📋 List Channels"],
        ["➖ Remove Channel", "🏆 Leaderboard"],
        ["🔙 User Menu"],
    ],
    resize_keyboard=True,
)

ACTIVE_AUTO_TASKS = {}
MAX_CONCURRENT_PLAYS = int(os.getenv("MAX_CONCURRENT_PLAYS", "2"))
SIM_LOOKAHEAD_H = int(os.getenv("SIM_LOOKAHEAD_H", "12"))
PLAY_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_PLAYS)

# ==============================================================================
# DATABASE (SQLite WAL mode for multi-account safety)
# ==============================================================================
def db():
    con = sqlite3.connect(DB_FILE, timeout=15)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT
        )""")
        try:
            con.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
        except sqlite3.OperationalError:
            pass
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
        con.execute("""CREATE TABLE IF NOT EXISTS leaderboard (
            user_id INTEGER PRIMARY KEY,
            name TEXT,
            total_points REAL DEFAULT 0,
            total_plays INTEGER DEFAULT 0,
            updated_at TEXT
        )""")

def save_user(user_id, username=None, first_name=None):
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO users(user_id, username, first_name) VALUES (?, ?, ?)",
            (user_id, username, first_name),
        )
        if username or first_name:
            con.execute(
                "UPDATE users SET username=COALESCE(?, username), first_name=COALESCE(?, first_name) WHERE user_id=?",
                (username, first_name, user_id),
            )

def get_display_name(user_id):
    with db() as con:
        row = con.execute("SELECT username, first_name FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row:
        if row["first_name"]:
            return row["first_name"]
        if row["username"]:
            return f"@{row['username']}"
    return f"User {str(user_id)[-4:]}"

def add_leaderboard_score(user_id: int, name: str, pts: float):
    now_str = datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        con.execute("""
            INSERT INTO leaderboard (user_id, name, total_points, total_plays, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                name = excluded.name,
                total_points = total_points + excluded.total_points,
                total_plays = total_plays + 1,
                updated_at = excluded.updated_at
        """, (user_id, name or f"User {str(user_id)[-4:]}", float(pts), now_str))

def get_top_leaderboard(limit: int = 10):
    with db() as con:
        return con.execute("""
            SELECT user_id, name, total_points, total_plays
            FROM leaderboard
            ORDER BY total_points DESC, total_plays DESC
            LIMIT ?
        """, (limit,)).fetchall()

def get_full_bot_stats():
    with db() as con:
        total_users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_accounts = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        db_autoplay_on = con.execute("SELECT COUNT(*) FROM accounts WHERE auto_play=1").fetchone()[0]
        total_channels = con.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
        lb_row = con.execute(
            "SELECT COALESCE(SUM(total_points), 0), COALESCE(SUM(total_plays), 0), COUNT(*) FROM leaderboard"
        ).fetchone()
        total_points_claimed = float(lb_row[0] or 0)
        total_plays_done = int(lb_row[1] or 0)
        active_players = int(lb_row[2] or 0)
        top_player = con.execute(
            "SELECT name, total_points, total_plays FROM leaderboard ORDER BY total_points DESC LIMIT 1"
        ).fetchone()

    live_tasks = sum(1 for t in ACTIVE_AUTO_TASKS.values() if not t.done())
    uptime_delta = datetime.datetime.now(IST) - BOT_START_TIME
    hours, rem = divmod(int(uptime_delta.total_seconds()), 3600)
    mins, secs = divmod(rem, 60)
    uptime_str = f"{hours}h {mins}m {secs}s"

    top_str = "N/A"
    if top_player:
        sname = (top_player["name"] or "User").replace("*", "").replace("_", "").replace("`", "")
        tp = float(top_player["total_points"] or 0)
        top_str = f"{sname} ({tp:.1f} pts ≈ {fmt_inr(tp)} | {top_player['total_plays']} plays)"

    return (
        "📊 Full Bot Statistics\n\n"
        f"👥 Total Users: {total_users}\n"
        f"📱 Logged-in Numbers: {total_accounts}\n"
        f"🟢 Live Running Tasks: {live_tasks} (DB ON: {db_autoplay_on})\n"
        f"📢 Force-Sub Channels: {total_channels}\n\n"
        f"🎮 Total Plays Done: {total_plays_done}\n"
        f"💰 Total Points Claimed: {total_points_claimed:.1f} pts\n"
        f"💵 Total Value (INR): {fmt_inr(total_points_claimed)}\n"
        f"🏅 Users with Points: {active_players}\n"
        f"👑 Top Player: {top_str}\n\n"
        f"⏱ Bot Uptime: {uptime_str}\n"
        f"👨‍💻 Developer: {DEV_HANDLE}"
    )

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

def get_all_running_accounts():
    with db() as con:
        return con.execute("SELECT user_id, id, phone FROM accounts WHERE auto_play=1").fetchall()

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

async def safe_send(bot, chat_id: int, text: str, retries: int = 3, parse_mode=None, reply_markup=None):
    for attempt in range(retries):
        try:
            await bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup)
            return True
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 1.0)
        except (TimedOut, NetworkError):
            if attempt < retries - 1:
                await asyncio.sleep(4 * (attempt + 1))
            else:
                log.warning(f"safe_send timeout for chat_id={chat_id}")
        except Exception as e:
            if parse_mode:
                try:
                    await bot.send_message(chat_id, text, reply_markup=reply_markup)
                    return True
                except Exception as e2:
                    log.warning(f"safe_send plain fallback error for chat_id={chat_id}: {e2}")
            else:
                log.warning(f"safe_send error for chat_id={chat_id}: {e}")
            return False
    return False

def calc_wait_until_next_hour_ist(msg: str = ""):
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

# ==============================================================================
# NETWORK & NEXT.JS SERVER ACTION HELPERS
# ==============================================================================
def decode_response_text(res: requests.Response) -> str:
    raw = res.content or b""
    enc = (res.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    return raw.decode("utf-8", errors="replace")

def parse_rsc_data(text: str):
    if not text:
        return None
    for line in text.splitlines():
        m = re.match(r"^\d+:(.*)$", line.strip())
        if not m:
            continue
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and "ok" in obj:
                return obj
        except Exception:
            pass
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return None

def make_next_headers(action: str, token: str, device_id: str) -> dict:
    return {
        "Host": DOMAIN,
        "next-action": action,
        "next-router-state-tree": NEXT_ROUTER_STATE_TREE,
        "User-Agent": DEFAULT_UA,
        "Accept": "text/x-component",
        "Content-Type": "text/plain;charset=UTF-8",
        "Origin": NEXT_BASE,
        "Referer": NEXT_GAME_URL,
        "X-Requested-With": "mark.via.gp",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
        "Cookie": f"loyalty_device={device_id}; loyalty_token={token}",
    }

def next_action_call(action: str, payload, token: str, device_id: str):
    maybe_recycle_http_session()
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    try:
        res = HTTP.post(NEXT_GAME_URL, data=body, headers=make_next_headers(action, token, device_id), timeout=TIMEOUT)
    except Exception as e:
        print(f"[SANTA_NET_ERR] {e}", flush=True)
        return {"ok": False, "code": "network", "message": f"Network error: {e}"}

    text = decode_response_text(res)
    obj = parse_rsc_data(text)
    if obj is None:
        print(f"[SANTA_UNREADABLE] status={res.status_code} body={text[:220]!r}", flush=True)
        return {"ok": False, "code": "unreadable_response", "message": "Unreadable API response"}
    return obj

def api_call(path, method="GET", body=None, token=None, device_id=None):
    headers = {
        "Content-Type": "application/json",
        "X-Loyalty-Domain": DOMAIN,
        "X-Device-Id": device_id or "",
        "Accept": "application/json, text/x-component",
        "Origin": NEXT_BASE,
        "Referer": NEXT_BASE + "/",
        "User-Agent": DEFAULT_UA,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        res = HTTP.request(method, BASE + path.lstrip("/"), headers=headers, json=body, timeout=TIMEOUT)
    except Exception as e:
        return {"success": False, "code": "network", "message": f"Network error: {e}"}

    text = decode_response_text(res)
    try:
        data = json.loads(text)
    except Exception:
        data = parse_rsc_data(text)
    if not isinstance(data, dict):
        return {"success": False, "code": "unreadable_response", "message": "Unreadable API response"}
    if "ok" in data and "success" not in data:
        data["success"] = bool(data.get("ok"))
    return data

# ==============================================================================
# SAFE RETRY-AFTER PARSER (Fixes ValueError: invalid literal for int(): '$undefined')
# ==============================================================================
def parse_retry_after(val, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return max(0, int(val))
    s = str(val).strip()
    if not s or s.startswith("$") or s.lower() in ("none", "null", "undefined"):
        return default
    try:
        return max(0, int(float(s)))
    except ValueError:
        return default

# ==============================================================================
# REAL SANTA CATCH v2 SIMULATOR & SOLVER (From natural_santa_all_in_one.py, H=12)
# ==============================================================================
# -------------------- Embedded Santa Catch v2 Simulator --------------------

def _i32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x


def _u32(x):
    return x & 0xFFFFFFFF


def _imul(a, b):
    return _i32(_i32(a) * _i32(b))


def _js_round(x):
    return math.floor(x + 0.5)


def _aT(e):
    return _js_round(100.0 * e) / 100.0


def _lerp(a, b, t):
    return a + (b - a) * t


def _default_config():
    return {
        "version": 0,
        "points": {"scoop": 1, "gold": 2, "coal": -1.5, "serve": 10},
        "combo_step": 4, "max_multiplier": 5, "max_stack": 4,
        "coal_floors_at_zero": True,
        "spawn": {"coal_chance": .15, "coal_from_s": 3, "gold_chance": .1, "gold_from_s": 5, "gold_speed_mult": 1.25},
        "rank_thresholds": [20, 45, 80],
    }


def _merge_config(e):
    aw = _default_config()
    if not e:
        return aw
    out = {**aw, **e}
    out["points"] = {**aw["points"], **(e.get("points") or {})}
    out["spawn"] = {**aw["spawn"], **(e.get("spawn") or {})}
    if not (isinstance(e.get("rank_thresholds"), list) and e.get("rank_thresholds")):
        out["rank_thresholds"] = aw["rank_thresholds"]
    return out


class Sim:
    def __init__(self, seed, seconds=30, tick_rate=60, config=None, demo=False):
        self.tickRate = tick_rate
        self.dt = 1.0 / tick_rate
        self.total = 10**9 if demo else _js_round(seconds * tick_rate)
        self.cfg = _merge_config(config) if config else _default_config()
        self.demo = demo
        self._s = _i32(seed)
        self.moves = []
        self.items = []
        self.tick = 0
        self.stacked = 0
        self.spawnT = _js_round((0.5 if demo else 1.2) * tick_rate)
        self.tally = {
            "score": 0, "combo": 0, "topStreak": 0, "serves": 0,
            "catches": 0, "scoops": 0, "golds": 0, "coalHits": 0, "misses": 0,
        }
        self.nextId = 0

    def rng(self):
        s = _i32(self._s + 0x6D2B79F5)
        self._s = s
        e = _imul(_i32(s ^ (_u32(s) >> 15)), _i32(1 | s))
        old = e
        e2 = _i32(old + _imul(_i32(old ^ (_u32(old) >> 7)), _i32(61 | old)))
        e3 = _i32(e2 ^ old)
        return _u32(_i32(e3 ^ (_u32(e3) >> 14))) / 4294967296.0

    @property
    def done(self):
        return self.tick >= self.total

    def results(self):
        t = self.tally
        return {
            "score": t["score"], "scoops": t["scoops"], "golds": t["golds"],
            "coal_hits": t["coalHits"], "serves": t["serves"],
            "top_streak": t["topStreak"], "misses": t["misses"],
        }

    def fallen(self, vy, age):
        return math.floor(vy * age / self.tickRate)

    def spawn_due(self, e, events):
        self.spawnT -= 1
        if self.spawnT > 0:
            return
        i = self.tick + 1
        n = 0.3 if self.demo else i / self.total
        r = self.rng()
        s = self.rng()
        arrs = [[self.rng() for _ in range(5)] for _ in range(3)]
        self.spawnT = _js_round(_lerp(.85, .36, n) * (.8 + .4 * r) * (1.5 if self.demo else 1) * self.tickRate)
        o = 3 if ((not self.demo) and i > 10 * self.tickRate and s < .18) else 1
        for arr in arrs[:o]:
            self.spawn(e, i, arr, events)

    def spawn(self, e, t, arr, events):
        i, n, r, s, a = arr
        l = self.cfg["spawn"]
        h = self.tickRate
        c = "scoop"
        if (not self.demo) and t > l["coal_from_s"] * h and i < l["coal_chance"]:
            c = "coal"
        elif (not self.demo) and t > l["gold_from_s"] * h and i > 1 - l["gold_chance"]:
            c = "gold"
        u = 0.27 if self.demo else t / self.total
        if n < .4:
            x = max(-430, min(430, e + _js_round(600 * r) - 300))
        else:
            x = _js_round(860 * r) - 430
        d = {
            "id": self.nextId, "type": c, "x": x, "y": 1840,
            "vy": _js_round(_lerp(540, 900, u) * (.9 + .25 * s) * (l["gold_speed_mult"] if c == "gold" else 1)),
            "ph": 6 * a, "age": 0,
        }
        self.nextId += 1
        self.items.append(d)
        events.append({"kind": "spawn", "item": d})

    def catch_item(self, item, active, events):
        n = 0
        if item["type"] == "coal":
            if active:
                tt = self.tally
                sc = _aT(tt["score"] + self.cfg["points"]["coal"])
                if self.cfg["coal_floors_at_zero"] and sc < 0:
                    sc = 0
                tt["combo"] = 0
                tt["score"] = sc
                tt["coalHits"] += 1
            self.stacked = max(0, self.stacked - 1)
        else:
            if active:
                tt = self.tally
                combo = tt["combo"] + 1
                mult = min(1 + math.floor(combo / self.cfg["combo_step"]), self.cfg["max_multiplier"])
                r = _aT(self.cfg["points"][item["type"]] * mult)
                tt["combo"] = combo
                tt["topStreak"] = max(tt["topStreak"], combo)
                tt["score"] = _aT(tt["score"] + r)
                tt["catches"] += 1
                if item["type"] == "scoop":
                    tt["scoops"] += 1
                if item["type"] == "gold":
                    tt["golds"] += 1
                n = r
            self.stacked += 1
        events.append({"kind": "catch", "item": item, "points": n})
        if self.stacked >= self.cfg["max_stack"]:
            self.stacked = 0
            if active:
                self.tally["serves"] += 1
                self.tally["score"] = _aT(self.tally["score"] + self.cfg["points"]["serve"])
            events.append({"kind": "serve"})

    def step(self, e):
        events = []
        i = not self.done
        n = i and not self.demo
        if i:
            if (not self.demo) and (not self.moves or e != self.moves[-1][1]):
                self.moves.append([self.tick, e])
            self.spawn_due(e, events)
        for idx in range(len(self.items) - 1, -1, -1):
            r = self.items[idx]
            s = r["y"]
            r["y"] -= self.fallen(r["vy"], r["age"] + 1) - self.fallen(r["vy"], r["age"])
            r["age"] += 1
            a = 530 + 85 * self.stacked
            if s > a and r["y"] <= a and 90 > abs(r["x"] - e):
                self.items.pop(idx)
                self.catch_item(r, n, events)
            elif r["y"] < 45:
                self.items.pop(idx)
                if n and r["type"] != "coal":
                    self.tally["combo"] = 0
                    self.tally["misses"] += 1
                events.append({"kind": "miss", "item": r})
        if i:
            self.tick += 1
        return events


# -------------------- Embedded Solver (Lookahead H=12) --------------------

def _clone_sim(s):
    n = Sim.__new__(Sim)
    n.tickRate = s.tickRate; n.dt = s.dt; n.total = s.total; n.cfg = s.cfg
    n.demo = s.demo; n._s = s._s
    n.moves = list(s.moves)
    n.items = [dict(it) for it in s.items]
    n.tick = s.tick; n.stacked = s.stacked; n.spawnT = s.spawnT
    n.tally = dict(s.tally); n.nextId = s.nextId
    return n


def _cross_eta(s, it):
    a = 530 + 85 * s.stacked
    if it["y"] <= a:
        return None
    y = it["y"]; age = it["age"]; vy = it["vy"]
    base = s.fallen(vy, age)
    k = 1
    while True:
        ny = y - (s.fallen(vy, age + k) - base)
        if ny <= a:
            return k
        k += 1
        if k > 400:
            return None


def _greedy_step(s, spd):
    e = s.moves[-1][1] if s.moves else 0
    a = 530 + 85 * s.stacked
    crossing = []
    for it in s.items:
        ny = it["y"] - (s.fallen(it["vy"], it["age"] + 1) - s.fallen(it["vy"], it["age"]))
        if it["y"] > a and ny <= a:
            crossing.append(it)
    target = None
    if crossing:
        non_coal = [it for it in crossing if it["type"] != "coal"]
        coals = [it for it in crossing if it["type"] == "coal"]
        if non_coal:
            non_coal.sort(key=lambda it: 0 if it["type"] == "gold" else 1)
            tx = non_coal[0]["x"]
            cand = None
            for off in (0, 20, -20, 40, -40, 60, -60, 80, -80):
                ex = max(-430, min(430, tx + off))
                if abs(ex - tx) < 90 and all(abs(ex - c["x"]) >= 90 for c in coals):
                    cand = ex; break
            target = tx if cand is None else cand
        elif coals:
            c = coals[0]
            target = max(-430, min(430, c["x"] + (95 if c["x"] <= 0 else -95)))
            if abs(target - c["x"]) < 90:
                target = max(-430, min(430, c["x"] + 95))
    if target is None:
        best = None
        for it in s.items:
            if it["type"] == "coal":
                continue
            eta = _cross_eta(s, it)
            if eta is not None and (best is None or eta < best[0]):
                best = (eta, it)
        target = best[1]["x"] if best is not None else 0
    d = target - e
    if d > spd:
        return e + spd
    if d < -spd:
        return e - spd
    return max(-430, min(430, e + d))


def _eval_cand(s, e, spd, H):
    c = _clone_sim(s)
    c.step(e)
    for _ in range(H):
        if c.done:
            break
        c.step(_greedy_step(c, spd))
    t = c.tally
    return t["score"] + 0.25 * t["combo"] - 3.0 * t["misses"]


def _choose_e(s, spd, H=12):
    e = s.moves[-1][1] if s.moves else 0
    cands = {e, max(-430, e - spd), min(430, e + spd), max(-430, e - spd // 2), min(430, e + spd // 2)}
    for it in s.items:
        tx = max(-430, min(430, it["x"]))
        if abs(tx - e) <= spd:
            cands.add(tx)
        cands.add(max(-430, min(430, e + (spd if tx > e else -spd))))
    best_e, best_v = e, -1e18
    for cand in cands:
        v = _eval_cand(s, cand, spd, H)
        if v > best_v:
            best_v, best_e = v, cand
    return best_e


def play_sim(seed, seconds=30, tick_rate=60, config=None, spd=24, H=12):
    s = Sim(seed, seconds=seconds, tick_rate=tick_rate, config=config)
    while not s.done:
        s.step(_choose_e(s, spd, H))
    return s

def gen_builtin_game_result(seed: int, seconds: float = 30.0, tick_rate: int = 60, config: dict = None):
    s = play_sim(int(seed), seconds=seconds, tick_rate=tick_rate, config=config, spd=24, H=SIM_LOOKAHEAD_H)
    res = s.results()
    moves = s.moves
    del s
    return res, moves

# ==============================================================================
# FORCE-SUB & TELEGRAM UI
# ==============================================================================
def get_channels():
    with db() as con:
        return [r["channel"] for r in con.execute("SELECT channel FROM channels ORDER BY channel").fetchall()]

async def get_missing_channels(user_id, context):
    missing = []
    for ch in get_channels():
        try:
            m = await context.bot.get_chat_member(ch, user_id)
            if m.status not in ("member", "administrator", "creator"):
                missing.append(ch)
        except Exception as e:
            log.warning(f"Force-sub check failed for {ch}: {e}")
            missing.append(ch)
    return missing

def build_join_markup(channels):
    buttons = []
    row = []
    for ch in channels:
        clean_username = ch.lstrip("@").strip()
        url = f"https://t.me/{clean_username}"
        row.append(InlineKeyboardButton(f"📢 Join {ch}", url=url))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("✅ Joined! Verify Now", callback_data="check_join")])
    return InlineKeyboardMarkup(buttons)

async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    missing = await get_missing_channels(uid, context)
    if not missing:
        return True
    text = (
        "🔒 Access Locked!\n\n"
        "Bot ko use karne ke liye neeche diye gaye sabhi channels join karo aur phir Verify Now dabao:\n\n"
        f"👨‍💻 Developer: {DEV_HANDLE}"
    )
    markup = build_join_markup(missing)
    if update.effective_chat:
        await safe_send(context.bot, update.effective_chat.id, text, reply_markup=markup)
    return False

async def sleep_unreadable_backoff(bot, user_id: int, tag: str, streak: int):
    if streak <= 5:
        await asyncio.sleep(min(75, 15 * streak))
        return
    cooldown = min(1800, 300 * (streak - 5))
    if streak == 6:
        await safe_send(
            bot, user_id,
            f"⏸ [{tag}] API unreadable (5 retries failed). Loop OFF nahi kiya — "
            f"{cooldown // 60} min baad khud retry hoga.\nAny problem: {DEV_HANDLE}"
        )
    wait_hr, _ = calc_wait_until_next_hour_ist("")
    await asyncio.sleep(min(cooldown, max(30.0, wait_hr)))

# ==============================================================================
# AUTO-PLAY WORKER & WATCHDOG (WITH LIVE CONSOLE LOGS)
# ==============================================================================
async def run_auto_play_loop(user_id: int, account_id: int, bot, start_delay: float = 0.0):
    if start_delay > 0:
        await asyncio.sleep(start_delay)
    plays = 0
    total_pts = 0.0
    unreadable_retries = 0
    play_fail_streak = 0
    key = (user_id, account_id)
    print(f"[SANTA] Loop started for user={user_id} acc={account_id}", flush=True)
    try:
        while True:
            try:
                acc = get_account_by_id(account_id, user_id)
                if not acc or not acc["token"]:
                    await safe_send(bot, user_id, f"❌ Account removed ya token missing.\nAny problem: {DEV_HANDLE}")
                    break
                if not acc["auto_play"]:
                    print(f"[SANTA] auto_play=0 exit user={user_id} acc={account_id}", flush=True)
                    break
                tag = mask_phone(acc["phone"])
                dev = acc["device_id"] or str(uuid.uuid4())

                # 1. START (Next.js Server Action)
                print(f"[SANTA] [{tag}] Sending START...", flush=True)
                start_res = await asyncio.to_thread(
                    next_action_call, NEXT_START_ACTION, [], acc["token"], dev
                )

                if start_res.get("code") == "unreadable_response":
                    unreadable_retries += 1
                    print(f"[SANTA] [{tag}] START unreadable (streak={unreadable_retries})", flush=True)
                    await sleep_unreadable_backoff(bot, user_id, tag, unreadable_retries)
                    continue

                if not start_res.get("ok"):
                    msg = start_res.get("message") or str(start_res)
                    ra = parse_retry_after(start_res.get("retryAfter"), default=0)
                    print(f"[SANTA] [{tag}] START failed: {msg} (retryAfter={ra})", flush=True)
                    if ra > 0:
                        await asyncio.sleep(ra + 2)
                        continue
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
                    elif start_res.get("code") in ("token_invalid", "unauthorized"):
                        await safe_send(bot, user_id, f"❌ [{tag}] Token expire ho gaya! Dobara Add Number karo.\nAny problem: {DEV_HANDLE}")
                        set_account_autoplay(account_id, 0)
                        break
                    elif start_res.get("code") == "network":
                        await asyncio.sleep(25)
                        continue
                    else:
                        unreadable_retries += 1
                        await sleep_unreadable_backoff(bot, user_id, tag, unreadable_retries)
                        continue

                unreadable_retries = 0
                d = start_res.get("data") or {}
                seconds = float(d.get("seconds", 30))
                tick = int(d.get("tick_rate", 60))
                gver = int(d.get("game_version", 2))
                seed = int(d.get("seed", 0))

                # 2. BUILT-IN TRACE & STATS GENERATION (anti-crash thread + semaphore)
                t0 = time.monotonic()
                async with PLAY_SEMAPHORE:
                    res, moves = await asyncio.to_thread(gen_builtin_game_result, seed, seconds, tick, d.get("config"))
                elapsed = time.monotonic() - t0
                wait_s = max(1.0, (seconds + 1.0) - elapsed)
                print(f"[SANTA] [{tag}] START OK! score={res['score']} moves={len(moves)} waiting {wait_s:.1f}s...", flush=True)
                await asyncio.sleep(wait_s)

                # 3. SUBMIT (Next.js Server Action)
                payload = {
                    **res,
                    "session": d.get("session"),
                    "game_version": gver,
                    "trace": {"v": 1, "moves": moves},
                }
                play_res = await asyncio.to_thread(
                    next_action_call, NEXT_SUBMIT_ACTION, [payload], acc["token"], dev
                )

                if play_res.get("code") == "unreadable_response":
                    unreadable_retries += 1
                    print(f"[SANTA] [{tag}] SUBMIT unreadable (streak={unreadable_retries})", flush=True)
                    await sleep_unreadable_backoff(bot, user_id, tag, unreadable_retries)
                    continue

                if play_res.get("ok"):
                    unreadable_retries = 0
                    play_fail_streak = 0
                    pd = play_res.get("data") or {}
                    plays += 1
                    pts = float(pd.get("points", 100) or 0)
                    total_pts += pts
                    add_leaderboard_score(user_id, get_display_name(user_id), pts)
                    print(f"[SANTA] [{tag}] SUBMIT OK! Play #{plays} +{pts:.1f} pts Score={pd.get('score')}", flush=True)
                    await safe_send(
                        bot, user_id,
                        f"🎮 [{tag}] Play #{plays} | Score: {pd.get('score')} | +{pts:.1f} pts ({fmt_inr(pts)})"
                    )
                else:
                    try:
                        del payload, moves, res
                    except Exception:
                        pass
                    gc.collect()
                    msg = play_res.get("message") or str(play_res)
                    ra = parse_retry_after(play_res.get("retryAfter"), default=0)
                    play_fail_streak += 1
                    print(f"[SANTA] [{tag}] SUBMIT failed: {msg} (retryAfter={ra})", flush=True)
                    if ra > 0:
                        await asyncio.sleep(ra + 2)
                        continue
                    low_m = msg.lower()
                    if "start the game again" in low_m:
                        reset_http_session(f"stale_session:{tag}")
                        if play_fail_streak == 1:
                            await safe_send(bot, user_id, f"🔄 [{tag}] Session reset — HTTP pool refresh karke naye START session se retry ho raha hai.")
                        if play_fail_streak >= 4:
                            wait_secs, target_str = calc_wait_until_next_hour_ist(msg)
                            sleep_s = min(900.0, max(90.0, min(wait_secs, 600.0)))
                            await safe_send(bot, user_id, f"⏳ [{tag}] Repeated session reset — ~{max(1, round(sleep_s/60))} min ({target_str}) baad fresh retry hoga.")
                            await asyncio.sleep(sleep_s)
                            play_fail_streak = 0
                            continue
                        await asyncio.sleep(min(25, 6 * play_fail_streak) + random.uniform(1.0, 3.0))
                        continue
                    if play_fail_streak in (1, 5):
                        await safe_send(bot, user_id, f"⚠️ [{tag}] Submit failed: {msg} (retrying)")
                    await asyncio.sleep(min(90, 15 * play_fail_streak))
                    continue

                del payload, moves
                gc.collect()
                await asyncio.sleep(random.uniform(3.0, 6.0))

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[SANTA_ERR] ({user_id}, {account_id}): {type(e).__name__}: {e}", flush=True)
                await asyncio.sleep(20)

    except asyncio.CancelledError:
        acc = get_account_by_id(account_id, user_id)
        tag = mask_phone(acc["phone"]) if acc else f"ID:{account_id}"
        await safe_send(
            bot, user_id,
            f"🛑 [{tag}] Stopped. Plays: {plays} | Earned: +{total_pts:.1f} pts ({fmt_inr(total_pts)})"
        )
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

async def supervisor_loop(app: Application):
    while True:
        await asyncio.sleep(60)
        try:
            rows = get_all_running_accounts()
            for idx, r in enumerate(rows):
                key = (r["user_id"], r["id"])
                task = ACTIVE_AUTO_TASKS.get(key)
                if task is None or task.done():
                    print(f"[WATCHDOG] Reviving account {key}", flush=True)
                    start_account_task(r["user_id"], r["id"], app.bot, start_delay=idx * 6.0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[WATCHDOG_ERR] {e}", flush=True)

async def resume_on_startup(app: Application):
    rows = get_all_running_accounts()
    resumed = 0
    for idx, r in enumerate(rows):
        if start_account_task(r["user_id"], r["id"], app.bot, start_delay=idx * 6.0):
            resumed += 1
            await safe_send(
                app.bot, r["user_id"],
                f"🔄 Server restart ke baad [{mask_phone(r['phone'])}] Auto-Play automatic resume ho gaya!"
            )
    if resumed:
        log.info(f"Auto-resumed {resumed} account(s) on startup.")
    asyncio.create_task(supervisor_loop(app))

async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, (TimedOut, NetworkError, RetryAfter)):
        log.warning(f"Network blip handled: {err}")
    else:
        log.error(f"Unhandled bot error: {err}")

# ==============================================================================
# COMMAND & MESSAGE HANDLERS
# ==============================================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u:
        return
    save_user(u.id, u.username, u.first_name)
    if not await gate(update, context):
        return
    await safe_send(
        context.bot,
        update.effective_chat.id,
        f"🍦 Naturals Rewards Multi-Account Bot\n\n"
        f"Neeche buttons se multiple numbers add karo aur sabko ek saath Auto Play par lagao!\n\n"
        f"👨‍💻 Developer: {DEV_HANDLE}",
        reply_markup=ADMIN_MENU if is_admin(u.id) else USER_MENU,
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat:
        return
    await safe_send(
        context.bot,
        update.effective_chat.id,
        "📖 Commands & Buttons\n\n"
        "➕ Add Number — Naya WhatsApp number login karo\n"
        "📊 All Status — Saare numbers ka points aur ₹ balance dekho\n"
        "🎮 Auto Play All — Saare logged-in numbers ek saath chalao\n"
        "⏹ Stop All — Saare running tasks roko\n"
        "🏆 Leaderboard — Top 10 players (Points + ₹) dekho\n"
        "🚪 Manage / Logout — Kisi ek number ko Start/Stop ya Logout karo\n\n"
        f"👨‍💻 Developer: {DEV_HANDLE}",
    )

async def show_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    rows = get_top_leaderboard(10)
    if not rows:
        await safe_send(context.bot, update.effective_chat.id, "🏆 Abhi leaderboard khaali hai. Pehle Auto Play chalaao!")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 Top 10 Leaderboard\n"]
    total_pts_lb = 0.0
    for idx, r in enumerate(rows, start=1):
        prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
        sname = (r["name"] or f"User {str(r['user_id'])[-4:]}").replace("*", "").replace("_", "").replace("`", "")
        pts = float(r["total_points"] or 0)
        total_pts_lb += pts
        lines.append(f"{prefix} {sname} — {pts:.1f} pts | {fmt_inr(pts)} ({r['total_plays']} plays)")
    lines.append(f"\n💰 Top 10 Total: {total_pts_lb:.1f} pts ≈ {fmt_inr(total_pts_lb)}")
    lines.append(f"👨‍💻 Dev: {DEV_HANDLE}")
    await safe_send(context.bot, update.effective_chat.id, "\n".join(lines))

async def show_all_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    uid = update.effective_user.id
    accs = get_accounts(uid)
    if not accs:
        await safe_send(context.bot, uid, "Abhi koi number login nahi hai. ➕ Add Number dabao.")
        return
    status_msg = await update.message.reply_text(f"⏳ Checking status for {len(accs)} account(s)...")
    lines = ["📊 All Accounts Status\n"]
    total_bal = 0.0
    for idx, acc in enumerate(accs, 1):
        tag = mask_phone(acc["phone"])
        running = "🟢 ON" if (uid, acc["id"]) in ACTIVE_AUTO_TASKS and not ACTIVE_AUTO_TASKS[(uid, acc["id"])].done() else "🔴 OFF"
        res = await asyncio.to_thread(api_call, "home/", "GET", None, acc["token"], acc["device_id"])
        if res.get("success"):
            d = res.get("data") or {}
            bal = float((d.get("points") or {}).get("balance", 0) or 0)
            total_bal += bal
            lines.append(f"{idx}. {tag} | {running} | {bal:.1f} pts ({fmt_inr(bal)})")
        else:
            lines.append(f"{idx}. {tag} | {running} | ⚠️ Error: {res.get('message', 'Failed')}")
    lines.append(f"\n💰 Total Points: {total_bal:.1f} pts")
    lines.append(f"💵 Total Value: {fmt_inr(total_bal)}")
    try:
        await status_msg.edit_text("\n".join(lines))
    except Exception:
        await safe_send(context.bot, uid, "\n".join(lines))

async def manage_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    uid = update.effective_user.id
    accs = get_accounts(uid)
    if not accs:
        await safe_send(context.bot, uid, "Koi number login nahi hai. ➕ Add Number dabao.")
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
    await safe_send(
        context.bot,
        uid,
        "⚙️ Manage Accounts:\nKisi bhi number ko Start/Stop ya Logout karo:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = query.from_user.id
    data = query.data or ""

    if data == "check_join":
        missing = await get_missing_channels(uid, context)
        if missing:
            await query.answer("❌ Abhi bhi kuch channels join nahi kiye!", show_alert=True)
            try:
                await query.edit_message_text(
                    "🔒 Access Locked!\n\n"
                    "Abhi bhi ye channels join karna baaki hai:\n"
                    "Join karke dubara Verify Now dabao:\n\n"
                    f"👨‍💻 Developer: {DEV_HANDLE}",
                    reply_markup=build_join_markup(missing),
                )
            except Exception:
                pass
            return
        await query.answer("✅ Verification Successful!", show_alert=True)
        try:
            await query.message.delete()
        except Exception:
            pass
        await safe_send(
            context.bot,
            uid,
            f"🎉 Welcome! Sabhi channels verify ho gaye.\n\n"
            f"🍦 Naturals Rewards Multi-Account Bot\n"
            f"Neeche buttons se apna kaam shuru karo!\n\n"
            f"👨‍💻 Developer: {DEV_HANDLE}",
            reply_markup=ADMIN_MENU if is_admin(uid) else USER_MENU,
        )
        return

    try:
        await query.answer()
    except Exception:
        pass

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

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await safe_send(context.bot, update.effective_chat.id, "⚙️ Admin Panel", reply_markup=ADMIN_MENU)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    uid = u.id
    text = (update.message.text or "").strip()
    save_user(uid, u.username, u.first_name)

    if text == "➕ Add Number":
        if not await gate(update, context):
            return
        context.user_data["step"] = "phone"
        await safe_send(context.bot, uid, "Apna 10-digit WhatsApp number bhejo (/cancel se ruko):")
        return

    if text == "📊 All Status":
        await show_all_status(update, context)
        return

    if text == "🏆 Leaderboard":
        await show_leaderboard(update, context)
        return

    if text == "🎮 Auto Play All":
        if not await gate(update, context):
            return
        accs = get_accounts(uid)
        if not accs:
            await safe_send(context.bot, uid, "Pehle ➕ Add Number karke account login karo.")
            return
        started = 0
        for idx, acc in enumerate(accs):
            if start_account_task(uid, acc["id"], context.bot, start_delay=idx * 6.0):
                started += 1
        await safe_send(context.bot, uid, f"🎮 {started} naye account(s) par Auto Play start ho gaya! (Total accounts: {len(accs)})")
        return

    if text == "⏹ Stop All":
        accs = get_accounts(uid)
        stopped = 0
        for acc in accs:
            if stop_account_task(uid, acc["id"]):
                stopped += 1
        await safe_send(context.bot, uid, f"⏹ {stopped} running account(s) ko stop karne ki request bhej di gayi.")
        return

    if text == "🚪 Manage / Logout":
        await manage_accounts(update, context)
        return

    if text in ("ℹ️ Help", "Help", "help", "🆘 Help"):
        await help_cmd(update, context)
        return

    if text == "🔙 User Menu":
        await safe_send(context.bot, uid, "User menu:", reply_markup=USER_MENU)
        return

    if is_admin(uid):
        if text in ("📊 Bot Stats", "👥 Total Users"):
            await safe_send(context.bot, uid, get_full_bot_stats())
            return
        if text == "📢 Broadcast":
            context.user_data["step"] = "broadcast"
            await safe_send(context.bot, uid, "Broadcast message bhejo (/cancel):")
            return
        if text == "➕ Add Channel":
            context.user_data["step"] = "add_channel"
            await safe_send(context.bot, uid, "@channel username bhejo:")
            return
        if text == "📋 List Channels":
            chs = get_channels()
            await safe_send(context.bot, uid, "\n".join(chs) if chs else "Koi channel nahi hai.")
            return
        if text == "➖ Remove Channel":
            context.user_data["step"] = "remove_channel"
            await safe_send(context.bot, uid, "Remove karne wala @channel bhejo:")
            return

    step = context.user_data.get("step")
    if step == "phone":
        phone = "".join(c for c in text if c.isdigit())
        if phone.startswith("91") and len(phone) == 12:
            phone = phone[2:]
        if len(phone) != 10:
            await safe_send(context.bot, uid, "Valid 10-digit number bhejo.")
            return
        dev = str(uuid.uuid4())
        r = await asyncio.to_thread(api_call, "otp/", "POST", {"phone": phone}, None, dev)
        if not r.get("success"):
            await safe_send(context.bot, uid, f"OTP failed: {r.get('message') or r}\nAny problem: {DEV_HANDLE}")
            return
        context.user_data["pending_phone"] = phone
        context.user_data["pending_dev"] = dev
        context.user_data["step"] = "otp"
        await safe_send(context.bot, uid, f"[{mask_phone(phone)}] par OTP bhej diya gaya. 4-digit OTP bhejo:")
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
            await safe_send(context.bot, uid, f"Verify failed: {v.get('message') or v}\nAny problem: {DEV_HANDLE}")
            return
        add_or_update_account(uid, phone, token, dev)
        context.user_data.clear()
        await safe_send(
            context.bot,
            uid,
            f"✅ [{mask_phone(phone)}] add ho gaya! Aur numbers add karne ke liye ➕ Add Number dabao, ya 🎮 Auto Play All dabao.",
            reply_markup=USER_MENU,
        )
        return

    if step == "add_channel" and is_admin(uid):
        ch = text.strip()
        try:
            await context.bot.get_chat(ch)
        except Exception as e:
            await safe_send(context.bot, uid, f"⚠️ Channel verify nahi ho paya ({e}). Make sure bot us channel me Admin hai.")
            return
        with db() as con:
            con.execute("INSERT OR IGNORE INTO channels(channel) VALUES (?)", (ch,))
        context.user_data.pop("step", None)
        await safe_send(context.bot, uid, f"✅ Added: {ch}")
        return

    if step == "remove_channel" and is_admin(uid):
        with db() as con:
            con.execute("DELETE FROM channels WHERE channel=?", (text.strip(),))
        context.user_data.pop("step", None)
        await safe_send(context.bot, uid, "Removed.")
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
        await safe_send(context.bot, uid, f"📢 Sent: {sent} | Failed: {failed}")
        return

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await safe_send(context.bot, update.effective_chat.id, "Cancelled.", reply_markup=ADMIN_MENU if is_admin(update.effective_user.id) else USER_MENU)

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
    log.info("Anti-Crash Multi-Account Bot (Never-OFF + Watchdog) running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
