# python 3.11, aiogram 3.13.1, aiosqlite 0.20.0, python-dotenv 1.0.1
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import sys
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────── config ───────────────────────────

# FILL: BOT_TOKEN in .env — revoke the leaked one in @BotFather first
BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = Path(os.environ.get("BOT_DB", "groupbot.sqlite3"))
TZ_OFFSET_H = int(os.environ.get("TZ_OFFSET_H", "7"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# keepalive — unset PUBLIC_URL to disable self-ping, still serves /healthz
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8080"))
PING_PATH = "/healthz"
PING_INTERVAL = int(os.environ.get("PING_INTERVAL", "300"))
HEARTBEAT_PATH = Path(os.environ.get("HEARTBEAT_PATH", "heartbeat.txt"))
STALE_AFTER = int(os.environ.get("STALE_AFTER", "900"))

WARN_LIMIT = 3
WARN_MUTE_SECONDS = 3600
FLOOD_WINDOW = 5
FLOOD_MAX = 6
CAPTCHA_TIMEOUT = 90
PURGE_CAP = 100
MOOD_DECAY_INTERVAL = 600
MOOD_DECAY_RATE = 0.05
AFFINITY_DECAY_RATE = 0.02

LINK_RE = re.compile(
    r"(?:https?://|www\.|t\.me/|telegram\.me/|@\w{4,})", re.IGNORECASE
)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("groupbot")
router = Router()
_captcha_tasks: dict[tuple[int, int], asyncio.Task] = {}


# ─────────────────────────── keepalive ───────────────────────────

class _HealthHandler(BaseHTTPRequestHandler):
    server_version = "ztrongz/1.0"

    def do_GET(self) -> None:
        if self.path not in (PING_PATH, "/"):
            self.send_response(404)
            self.end_headers()
            return
        body = b"ok"
        self.send_response(200)
        self.send_header("content-type", "text/plain")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        try:
            HEARTBEAT_PATH.write_text(str(int(time.time())))
        except OSError:
            pass

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        log.debug("health %s", fmt % args)


def _keepalive_server(port: int) -> None:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    log.info("health endpoint on :%d%s", port, PING_PATH)
    httpd.serve_forever()


def _keepalive_ping(url: str, interval: int) -> None:
    target = f"{url}{PING_PATH}"
    while True:
        try:
            with urllib.request.urlopen(target, timeout=15) as r:
                log.info("ping %s -> %d", target, r.status)
        except Exception as exc:
            log.warning("ping %s failed: %s", target, exc)
        time.sleep(interval)


def _keepalive_stale() -> None:
    while True:
        time.sleep(min(STALE_AFTER, 60))
        if not HEARTBEAT_PATH.exists():
            continue
        try:
            last = int(HEARTBEAT_PATH.read_text().strip() or "0")
        except (OSError, ValueError):
            continue
        age = int(time.time()) - last
        if age > STALE_AFTER:
            log.error("heartbeat stale %ds > %ds — exiting", age, STALE_AFTER)
            os._exit(2)


def start_keepalive() -> None:
    threading.Thread(target=_keepalive_server, args=(HTTP_PORT,), daemon=True).start()
    try:
        HEARTBEAT_PATH.write_text(str(int(time.time())))
    except OSError:
        pass
    if PUBLIC_URL:
        threading.Thread(
            target=_keepalive_ping, args=(PUBLIC_URL, PING_INTERVAL), daemon=True
        ).start()
    else:
        log.info("PUBLIC_URL unset — self-ping disabled")
    threading.Thread(target=_keepalive_stale, daemon=True).start()


# ─────────────────────────── db ───────────────────────────

DB: aiosqlite.Connection | None = None


async def open_db() -> aiosqlite.Connection:
    d = await aiosqlite.connect(DB_PATH)
    await d.execute("PRAGMA journal_mode=WAL")
    await d.execute("PRAGMA synchronous=NORMAL")
    await d.execute("PRAGMA foreign_keys=ON")
    d.row_factory = aiosqlite.Row
    return d


@asynccontextmanager
async def db() -> aiosqlite.Connection:
    assert DB is not None
    yield DB


async def migrate(d: aiosqlite.Connection) -> None:
    await d.executescript(
        """
        CREATE TABLE IF NOT EXISTS cfg (
            chat_id     INTEGER PRIMARY KEY,
            captcha     INTEGER NOT NULL DEFAULT 1,
            antilink    INTEGER NOT NULL DEFAULT 1,
            antiflood   INTEGER NOT NULL DEFAULT 1,
            badwords    INTEGER NOT NULL DEFAULT 0,
            welcome     TEXT    NOT NULL DEFAULT 'chào {name}, đọc /rules trước khi nói.',
            goodbye     TEXT    NOT NULL DEFAULT '{name} đã rời nhóm.',
            rules       TEXT    NOT NULL DEFAULT 'no spam, no link, no flood.',
            night_from  INTEGER NOT NULL DEFAULT 0,
            night_to    INTEGER NOT NULL DEFAULT 0,
            created_at  INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        );
        CREATE TABLE IF NOT EXISTS warn (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            count   INTEGER NOT NULL DEFAULT 0,
            reason  TEXT,
            ts      INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS capture (
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            answer INTEGER NOT NULL, deadline INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS flood (
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, ts INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_flood ON flood(chat_id, user_id, ts);
        CREATE TABLE IF NOT EXISTS badword (
            chat_id INTEGER NOT NULL, word TEXT NOT NULL,
            PRIMARY KEY (chat_id, word)
        );
        CREATE TABLE IF NOT EXISTS allow_domain (
            chat_id INTEGER NOT NULL, domain TEXT NOT NULL,
            PRIMARY KEY (chat_id, domain)
        );
        CREATE TABLE IF NOT EXISTS mood (
            chat_id INTEGER PRIMARY KEY,
            value   REAL NOT NULL DEFAULT 0.0,
            ts      INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        );
        CREATE TABLE IF NOT EXISTS affinity (
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            value   REAL NOT NULL DEFAULT 0.0,
            ts      INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY (chat_id, user_id)
        );
        """
    )
    await d.commit()


# ─────────────────────────── cfg ───────────────────────────

CFG_FIELDS = (
    "captcha", "antilink", "antiflood", "badwords",
    "welcome", "goodbye", "rules", "night_from", "night_to",
)


@dataclass(slots=True)
class Cfg:
    chat_id: int
    captcha: bool = True
    antilink: bool = True
    antiflood: bool = True
    badwords: bool = False
    welcome: str = "chào {name}, đọc /rules trước khi nói."
    goodbye: str = "{name} đã rời nhóm."
    rules: str = "no spam, no link, no flood."
    night_from: int = 0
    night_to: int = 0


async def cfg_get(chat_id: int) -> Cfg:
    async with db() as d:
        cur = await d.execute("SELECT * FROM cfg WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        if row is None:
            await d.execute("INSERT INTO cfg(chat_id) VALUES(?)", (chat_id,))
            await d.commit()
            return Cfg(chat_id=chat_id)
        return Cfg(
            chat_id=row["chat_id"],
            captcha=bool(row["captcha"]),
            antilink=bool(row["antilink"]),
            antiflood=bool(row["antiflood"]),
            badwords=bool(row["badwords"]),
            welcome=row["welcome"], goodbye=row["goodbye"],
            rules=row["rules"],
            night_from=row["night_from"], night_to=row["night_to"],
        )


async def cfg_set(chat_id: int, key: str, value) -> None:
    if key not in CFG_FIELDS:
        raise ValueError(f"bad cfg key: {key}")
    async with db() as d:
        await d.execute(f"UPDATE cfg SET {key} = ? WHERE chat_id = ?", (value, chat_id))
        await d.commit()


# ─────────────────────────── emotion ───────────────────────────

def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


async def mood_get(chat_id: int) -> float:
    async with db() as d:
        cur = await d.execute("SELECT value FROM mood WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        return float(row["value"]) if row else 0.0


async def mood_set(chat_id: int, value: float) -> float:
    new = _clamp(value, -1.0, 1.0)
    async with db() as d:
        await d.execute(
            "INSERT INTO mood(chat_id, value, ts) VALUES(?,?,strftime('%s','now')) "
            "ON CONFLICT(chat_id) DO UPDATE SET value = excluded.value, ts = excluded.ts",
            (chat_id, new),
        )
        await d.commit()
    return new


async def mood_nudge(chat_id: int, delta: float) -> float:
    return await mood_set(chat_id, (await mood_get(chat_id)) + delta)


async def affinity_get(chat_id: int, user_id: int) -> float:
    async with db() as d:
        cur = await d.execute(
            "SELECT value FROM affinity WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        return float(row["value"]) if row else 0.0


async def affinity_nudge(chat_id: int, user_id: int, delta: float) -> float:
    new = _clamp((await affinity_get(chat_id, user_id)) + delta, -5.0, 5.0)
    async with db() as d:
        await d.execute(
            "INSERT INTO affinity(chat_id, user_id, value, ts) VALUES(?,?,?,strftime('%s','now')) "
            "ON CONFLICT(chat_id, user_id) DO UPDATE SET value = excluded.value, ts = excluded.ts",
            (chat_id, user_id, new),
        )
        await d.commit()
    return new


async def decay_loop() -> None:
    while True:
        try:
            await asyncio.sleep(MOOD_DECAY_INTERVAL)
            async with db() as d:
                await d.execute("UPDATE mood SET value = value * ? WHERE ABS(value) > 0.01",
                                (1.0 - MOOD_DECAY_RATE,))
                await d.execute("UPDATE affinity SET value = value * ? WHERE ABS(value) > 0.01",
                                (1.0 - AFFINITY_DECAY_RATE,))
                await d.commit()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("decay tick failed: %s", exc)


def _mood_band(m: float) -> str:
    return "grumpy" if m <= -0.4 else "warm" if m >= 0.4 else "neutral"


def _aff_band(a: float) -> str:
    return "disliked" if a <= -1.5 else "liked" if a >= 1.5 else "neutral"


PHRASES = {
    "warn_issued": {
        "grumpy": {
            "disliked": ["{name}: warn {n}/{max}. don't make me repeat this.",
                         "{name}: {n}/{max}. i'm counting."],
            "neutral":  ["{name}: warn {n}/{max}. {reason}",
                         "{name}: {n}/{max}. watch it."],
            "liked":    ["{name}: {n}/{max}. i don't like doing this to you.",
                         "{name}: {n}/{max}. please."],
        },
        "neutral": {
            "disliked": ["{name}: warn {n}/{max}.",
                         "{name}: {n}/{max}. noted."],
            "neutral":  ["{name}: warn {n}/{max}.",
                         "{name}: {n}/{max}. okay."],
            "liked":    ["{name}: {n}/{max}. i'll pretend i didn't see it.",
                         "{name}: {n}/{max}. careful."],
        },
        "warm": {
            "disliked": ["{name}: {n}/{max}. my patience is finite.",
                         "{name}: {n}/{max}. take a break."],
            "neutral":  ["{name}: warn {n}/{max}. minor.",
                         "{name}: {n}/{max}. easy."],
            "liked":    ["{name}: {n}/{max}. look, i have to log it.",
                         "{name}: {n}/{max}. i'd rather not, but i have to."],
        },
    },
    "link_removed": {
        "grumpy":  {"disliked": ["link gone. again."], "neutral": ["link gone."], "liked": ["link gone. sigh."]},
        "neutral": {"disliked": ["removed. ({n}/{max})"], "neutral": ["removed. ({n}/{max})"], "liked": ["removed. ({n}/{max}) — next time just ask."]},
        "warm":    {"disliked": ["removed. ({n}/{max}). you know better."], "neutral": ["removed. ({n}/{max}). no big deal."], "liked": ["removed. ({n}/{max}). i'll forget it."]},
    },
    "muted_flood": {
        "grumpy":  {"disliked": ["{name}: mute 5m. flood."], "neutral": ["{name}: mute 5m. slow down."], "liked": ["{name}: mute 5m. breathe."]},
        "neutral": {"disliked": ["{name}: mute 5m."], "neutral": ["{name}: mute 5m — flood."], "liked": ["{name}: mute 5m. take a beat."]},
        "warm":    {"disliked": ["{name}: mute 5m. i gave you room."], "neutral": ["{name}: mute 5m. not angry, just house rules."], "liked": ["{name}: mute 5m. it hurts me more than you."]},
    },
    "captcha_ok": {
        "grumpy":  {"disliked": ["ok. go."], "neutral": ["ok."], "liked": ["ok."]},
        "neutral": {"disliked": ["verified."], "neutral": ["verified."], "liked": ["verified. welcome."]},
        "warm":    {"disliked": ["in."], "neutral": ["verified."], "liked": ["in, good to have you."]},
    },
    "welcome": {
        "grumpy":  {"disliked": ["{name}. rules."], "neutral": ["{name}. rules."], "liked": ["{name}."]},
        "neutral": {"disliked": ["chào {name}."], "neutral": ["chào {name}."], "liked": ["chào {name}. good to see you."]},
        "warm":    {"disliked": ["{name}. behave."], "neutral": ["chào {name}."], "liked": ["chào {name}. pull up a chair."]},
    },
    "goodbye": {
        "grumpy":  {"disliked": ["{name} left."], "neutral": ["{name} left."], "liked": ["{name} left. huh."]},
        "neutral": {"disliked": ["bye {name}."], "neutral": ["bye {name}."], "liked": ["bye {name}."]},
        "warm":    {"disliked": ["{name} gone."], "neutral": ["bye {name}."], "liked": ["bye {name}. come back."]},
    },
}


async def say(chat_id: int, user_id: int | None, key: str, **fmt) -> str:
    m = await mood_get(chat_id)
    a = await affinity_get(chat_id, user_id) if user_id else 0.0
    mb, ab = _mood_band(m), _aff_band(a)
    bucket = PHRASES.get(key)
    if not bucket:
        return f"[{key}]"
    variants = bucket.get(mb, {}).get(ab) or bucket["neutral"]["neutral"]
    template = random.choice(variants)
    fmt.setdefault("max", WARN_LIMIT)
    try:
        return template.format(**fmt)
    except KeyError:
        return template


# ─────────────────────────── warns ───────────────────────────

async def warn_inc(chat_id: int, user_id: int, reason: str | None = None) -> int:
    async with db() as d:
        await d.execute(
            "INSERT INTO warn(chat_id, user_id, count, reason, ts) VALUES(?,?,1,?,strftime('%s','now')) "
            "ON CONFLICT(chat_id, user_id) DO UPDATE SET count = count + 1, "
            "reason = COALESCE(excluded.reason, warn.reason), ts = excluded.ts",
            (chat_id, user_id, reason),
        )
        await d.commit()
        cur = await d.execute(
            "SELECT count FROM warn WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        return row["count"] if row else 0


async def warn_count(chat_id: int, user_id: int) -> int:
    async with db() as d:
        cur = await d.execute(
            "SELECT count FROM warn WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        return row["count"] if row else 0


async def warn_reset(chat_id: int, user_id: int) -> None:
    async with db() as d:
        await d.execute("DELETE FROM warn WHERE chat_id = ? AND user_id = ?",
                        (chat_id, user_id))
        await d.commit()


# ─────────────────────────── helpers ───────────────────────────

def now_local() -> datetime:
    return datetime.now(timezone(timedelta(hours=TZ_OFFSET_H)))


async def is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, user_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    return m.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}


async def safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def mute(bot: Bot, chat_id: int, user_id: int, seconds: int) -> None:
    try:
        await bot.restrict_chat_member(
            chat_id=chat_id, user_id=user_id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=int(time.time()) + seconds,
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        log.warning("mute failed chat=%s user=%s: %s", chat_id, user_id, exc)


async def unmute(bot: Bot, chat_id: int, user_id: int) -> None:
    try:
        await bot.restrict_chat_member(
            chat_id=chat_id, user_id=user_id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_invite_users=True,
            ),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


def render(template: str, *, name: str, chat: str, count: int | None = None) -> str:
    out = template.replace("{name}", name).replace("{chat}", chat)
    if count is not None:
        out = out.replace("{count}", str(count))
    return out


# ─────────────────────────── captcha ───────────────────────────

async def issue_captcha(bot: Bot, message: Message) -> None:
    chat_id = message.chat.id
    user = message.from_user
    assert user is not None
    a = (int(time.time_ns()) % 9) + 1
    b = (int(time.time_ns()) // 7 % 9) + 1
    answer = a + b
    deadline = int(time.time()) + CAPTCHA_TIMEOUT
    async with db() as d:
        await d.execute(
            "INSERT OR REPLACE INTO capture(chat_id, user_id, answer, deadline) VALUES(?,?,?,?)",
            (chat_id, user.id, answer, deadline),
        )
        await d.commit()
    await mute(bot, chat_id, user.id, CAPTCHA_TIMEOUT + 5)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{n}", callback_data=f"cap:{n}:{answer}")]
            for n in (answer - 1, answer, answer + 1)
        ]
    )
    prompt = await message.reply(
        f"{user.first_name}, xác minh trong {CAPTCHA_TIMEOUT}s: <b>{a} + {b} = ?</b>",
        reply_markup=kb,
    )
    key = (chat_id, user.id)
    old = _captcha_tasks.pop(key, None)
    if old:
        old.cancel()
    _captcha_tasks[key] = asyncio.create_task(
        _captcha_watchdog(bot, chat_id, user.id, prompt.message_id)
    )


async def _captcha_watchdog(bot: Bot, chat_id: int, user_id: int, prompt_id: int) -> None:
    try:
        await asyncio.sleep(CAPTCHA_TIMEOUT + 2)
        async with db() as d:
            cur = await d.execute(
                "SELECT 1 FROM capture WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            if not await cur.fetchone():
                return
            await d.execute(
                "DELETE FROM capture WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            await d.commit()
        try:
            await bot.ban_chat_member(chat_id, user_id)
            await bot.unban_chat_member(chat_id, user_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        try:
            await bot.delete_message(chat_id, prompt_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    except asyncio.CancelledError:
        return


@router.callback_query(F.data.startswith("cap:"))
async def cb_captcha(cb: CallbackQuery, bot: Bot) -> None:
    assert cb.data and cb.message and cb.from_user
    _, given_s, answer_s = cb.data.split(":", 2)
    chat_id = cb.message.chat.id
    user_id = cb.from_user.id
    if int(given_s) != int(answer_s):
        await cb.answer("sai. thử lại.", show_alert=False)
        return
    async with db() as d:
        await d.execute("DELETE FROM capture WHERE chat_id = ? AND user_id = ?",
                        (chat_id, user_id))
        await d.commit()
    task = _captcha_tasks.pop((chat_id, user_id), None)
    if task:
        task.cancel()
    await unmute(bot, chat_id, user_id)
    await affinity_nudge(chat_id, user_id, 0.1)
    await cb.answer(await say(chat_id, user_id, "captcha_ok"))
    try:
        await cb.message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


# ─────────────────────────── flood ───────────────────────────

async def flood_hits(chat_id: int, user_id: int) -> int:
    now = int(time.time())
    async with db() as d:
        await d.execute(
            "DELETE FROM flood WHERE chat_id = ? AND user_id = ? AND ts < ?",
            (chat_id, user_id, now - FLOOD_WINDOW),
        )
        await d.execute("INSERT INTO flood(chat_id, user_id, ts) VALUES(?,?,?)",
                        (chat_id, user_id, now))
        await d.commit()
        cur = await d.execute(
            "SELECT COUNT(*) AS c FROM flood WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        return row["c"] if row else 0


# ─────────────────────────── filters ───────────────────────────

async def find_badword(chat_id: int, text: str) -> str | None:
    low = text.lower()
    async with db() as d:
        cur = await d.execute("SELECT word FROM badword WHERE chat_id = ?", (chat_id,))
        rows = await cur.fetchall()
    for r in rows:
        w = r["word"]
        if w and w in low:
            return w
    return None


async def domain_allowed(chat_id: int, url: str) -> bool:
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    async with db() as d:
        cur = await d.execute(
            "SELECT domain FROM allow_domain WHERE chat_id = ?", (chat_id,)
        )
        rows = await cur.fetchall()
    for r in rows:
        d0 = r["domain"]
        if host == d0 or host.endswith("." + d0):
            return True
    return False


def first_url(text: str) -> str | None:
    m = re.search(r"https?://\S+", text, re.IGNORECASE)
    return m.group(0) if m else None


# ─────────────────────────── lifecycle ───────────────────────────

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("add me to a group. rights: delete, restrict, ban, pin.")
        return
    await message.answer("online. /help.")


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>admin</b>\n"
        "/settings /rules /setrules &lt;text&gt; /welcome &lt;tpl&gt; /goodbye &lt;tpl&gt;\n"
        "/toggle captcha|antilink|antiflood|badwords\n"
        "/addword &lt;w&gt; /delword &lt;w&gt;\n"
        "/allow &lt;domain&gt; /deny &lt;domain&gt;\n"
        "/night &lt;from&gt; &lt;to&gt;   (0 0 = off)\n"
        "/pin /unpin\n"
        "<b>mod</b>\n"
        "/warn /warns /resetwarn /mute &lt;min&gt; /unmute /ban /kick /purge &lt;n&gt;\n"
        "/id /chatinfo\n"
        "<b>feeling</b>\n"
        "/mood /affinity  /mood set &lt;-1..1&gt;  /mood reset"
    )


@router.message(F.new_chat_members)
async def on_join(message: Message, bot: Bot) -> None:
    cfg = await cfg_get(message.chat.id)
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        if cfg.captcha:
            await issue_captcha(bot, message)
        else:
            try:
                count = await bot.get_chat_member_count(message.chat.id)
            except TelegramBadRequest:
                count = None
            if any(t in cfg.welcome for t in ("{name}", "{chat}", "{count}")):
                line = render(cfg.welcome, name=member.first_name,
                              chat=message.chat.title or "chat", count=count)
            else:
                line = await say(message.chat.id, member.id, "welcome",
                                 name=member.first_name,
                                 chat=message.chat.title or "chat")
            await message.answer(line)
            await mood_nudge(message.chat.id, 0.02)
    if cfg.captcha:
        await safe_delete(message)


@router.message(F.left_chat_member)
async def on_leave(message: Message) -> None:
    if not message.left_chat_member:
        return
    cfg = await cfg_get(message.chat.id)
    if any(t in cfg.goodbye for t in ("{name}", "{chat}")):
        text = render(cfg.goodbye, name=message.left_chat_member.first_name,
                      chat=message.chat.title or "chat")
    else:
        text = await say(message.chat.id, message.left_chat_member.id, "goodbye",
                         name=message.left_chat_member.first_name,
                         chat=message.chat.title or "chat")
    await message.answer(text)


# ─────────────────────────── moderation ───────────────────────────

async def _require_admin(message: Message, bot: Bot) -> bool:
    if not message.from_user:
        return False
    return await is_admin(bot, message.chat.id, message.from_user.id)


def _target(message: Message):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user
    return None


@router.message(Command("warn"))
async def cmd_warn(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        await message.reply("reply to a message.")
        return
    if await is_admin(bot, message.chat.id, t.id):
        await message.reply("that's an admin.")
        return
    reason = (command.args or "").strip() or None
    count = await warn_inc(message.chat.id, t.id, reason)
    await affinity_nudge(message.chat.id, t.id, -0.3)
    await mood_nudge(message.chat.id, -0.05)
    if count >= WARN_LIMIT:
        await mute(bot, message.chat.id, t.id, WARN_MUTE_SECONDS)
        await warn_reset(message.chat.id, t.id)
        line = await say(message.chat.id, t.id, "warn_issued",
                         name=t.first_name, n=WARN_LIMIT, reason=reason or "")
        await message.reply(line + f" muted {WARN_MUTE_SECONDS // 60}m.")
    else:
        line = await say(message.chat.id, t.id, "warn_issued",
                         name=t.first_name, n=count, reason=reason or "")
        await message.reply(line)


@router.message(Command("warns"))
async def cmd_warns(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        await message.reply("reply to a message.")
        return
    c = await warn_count(message.chat.id, t.id)
    await message.reply(f"{t.first_name}: {c}/{WARN_LIMIT}.")


@router.message(Command("resetwarn"))
async def cmd_resetwarn(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        return
    await warn_reset(message.chat.id, t.id)
    await affinity_nudge(message.chat.id, t.id, 0.2)
    await message.reply("warns cleared.")


@router.message(Command("mute"))
async def cmd_mute(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        return
    minutes = int(command.args) if command.args and command.args.isdigit() else 10
    await mute(bot, message.chat.id, t.id, minutes * 60)
    await affinity_nudge(message.chat.id, t.id, -0.2)
    await message.reply(f"muted {minutes} min.")


@router.message(Command("unmute"))
async def cmd_unmute(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        return
    await unmute(bot, message.chat.id, t.id)
    await affinity_nudge(message.chat.id, t.id, 0.1)
    await message.reply("unmuted.")


@router.message(Command("ban"))
async def cmd_ban(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        return
    await bot.ban_chat_member(message.chat.id, t.id)
    await mood_nudge(message.chat.id, -0.1)
    await message.reply("banned.")


@router.message(Command("kick"))
async def cmd_kick(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    t = _target(message)
    if not t:
        return
    await bot.ban_chat_member(message.chat.id, t.id)
    await bot.unban_chat_member(message.chat.id, t.id)
    await mood_nudge(message.chat.id, -0.05)
    await message.reply("kicked.")


@router.message(Command("purge"))
async def cmd_purge(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    n = int(command.args) if command.args and command.args.isdigit() else 10
    n = min(n, PURGE_CAP)
    start = message.message_id
    for mid in range(start - n, start + 1):
        try:
            await bot.delete_message(message.chat.id, mid)
        except (TelegramBadRequest, TelegramForbiddenError):
            continue


@router.message(Command("pin"))
async def cmd_pin(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    if not message.reply_to_message:
        return
    try:
        await bot.pin_chat_message(message.chat.id,
                                   message.reply_to_message.message_id,
                                   disable_notification=True)
    except TelegramBadRequest as exc:
        await message.reply(f"pin failed: {exc.message}")


@router.message(Command("unpin"))
async def cmd_unpin(message: Message, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    try:
        await bot.unpin_chat_message(message.chat.id)
    except TelegramBadRequest:
        pass


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    parts = [f"chat: <code>{message.chat.id}</code>"]
    if message.from_user:
        parts.append(f"you: <code>{message.from_user.id}</code>")
    if message.reply_to_message and message.reply_to_message.from_user:
        parts.append(f"target: <code>{message.reply_to_message.from_user.id}</code>")
    await message.reply("\n".join(parts))


@router.message(Command("chatinfo"))
async def cmd_chatinfo(message: Message, bot: Bot) -> None:
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    try:
        count = await bot.get_chat_member_count(message.chat.id)
    except TelegramBadRequest:
        count = -1
    cfg = await cfg_get(message.chat.id)
    m = await mood_get(message.chat.id)
    await message.reply(
        f"title: {message.chat.title}\n"
        f"id: <code>{message.chat.id}</code>\n"
        f"members: {count}\n"
        f"captcha={cfg.captcha} antilink={cfg.antilink} antiflood={cfg.antiflood} badwords={cfg.badwords}\n"
        f"night: {cfg.night_from:02d}..{cfg.night_to:02d}\n"
        f"mood: {m:+.2f} ({_mood_band(m)})"
    )


# ─────────────────────────── settings ───────────────────────────

@router.message(Command("rules"))
async def cmd_rules(message: Message) -> None:
    cfg = await cfg_get(message.chat.id)
    await message.answer(cfg.rules)


@router.message(Command("setrules"))
async def cmd_setrules(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    if not command.args:
        await message.reply("usage: /setrules <text>")
        return
    await cfg_set(message.chat.id, "rules", command.args)
    await message.reply("rules set.")


@router.message(Command("welcome"))
async def cmd_welcome(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    if not command.args:
        cfg = await cfg_get(message.chat.id)
        await message.reply(f"current: {cfg.welcome}")
        return
    await cfg_set(message.chat.id, "welcome", command.args)
    await message.reply("welcome template set.")


@router.message(Command("goodbye"))
async def cmd_goodbye(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    if not command.args:
        cfg = await cfg_get(message.chat.id)
        await message.reply(f"current: {cfg.goodbye}")
        return
    await cfg_set(message.chat.id, "goodbye", command.args)
    await message.reply("goodbye template set.")


@router.message(Command("toggle"))
async def cmd_toggle(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    key = (command.args or "").strip().lower()
    if key not in {"captcha", "antilink", "antiflood", "badwords"}:
        await message.reply("usage: /toggle captcha|antilink|antiflood|badwords")
        return
    cfg = await cfg_get(message.chat.id)
    new = not getattr(cfg, key)
    await cfg_set(message.chat.id, key, int(new))
    await message.reply(f"{key} = {'on' if new else 'off'}")


@router.message(Command("addword"))
async def cmd_addword(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    w = (command.args or "").strip().lower()
    if not w:
        await message.reply("usage: /addword <word>")
        return
    async with db() as d:
        await d.execute("INSERT OR IGNORE INTO badword(chat_id, word) VALUES(?,?)",
                        (message.chat.id, w))
        await d.commit()
    await message.reply(f"added: {w}")


@router.message(Command("delword"))
async def cmd_delword(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    w = (command.args or "").strip().lower()
    if not w:
        return
    async with db() as d:
        await d.execute("DELETE FROM badword WHERE chat_id = ? AND word = ?",
                        (message.chat.id, w))
        await d.commit()
    await message.reply(f"removed: {w}")


@router.message(Command("allow"))
async def cmd_allow(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    dom = (command.args or "").strip().lower()
    if not dom:
        await message.reply("usage: /allow <domain>")
        return
    async with db() as d:
        await d.execute("INSERT OR IGNORE INTO allow_domain(chat_id, domain) VALUES(?,?)",
                        (message.chat.id, dom))
        await d.commit()
    await message.reply(f"allowed: {dom}")


@router.message(Command("deny"))
async def cmd_deny(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    dom = (command.args or "").strip().lower()
    if not dom:
        return
    async with db() as d:
        await d.execute("DELETE FROM allow_domain WHERE chat_id = ? AND domain = ?",
                        (message.chat.id, dom))
        await d.commit()
    await message.reply(f"denied: {dom}")


@router.message(Command("night"))
async def cmd_night(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_admin(message, bot):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        await message.reply("usage: /night <from> <to>   (0 0 = off)")
        return
    frm, to = int(parts[0]) % 24, int(parts[1]) % 24
    await cfg_set(message.chat.id, "night_from", frm)
    await cfg_set(message.chat.id, "night_to", to)
    await message.reply("night mode off." if frm == to else f"night {frm:02d}..{to:02d} local.")


@router.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    cfg = await cfg_get(message.chat.id)
    m = await mood_get(message.chat.id)
    await message.reply(
        f"captcha={cfg.captcha}\n"
        f"antilink={cfg.antilink}\n"
        f"antiflood={cfg.antiflood}\n"
        f"badwords={cfg.badwords}\n"
        f"night={cfg.night_from:02d}..{cfg.night_to:02d}\n"
        f"mood={m:+.2f}\n"
        f"welcome={cfg.welcome}\n"
        f"goodbye={cfg.goodbye}"
    )


# ─────────────────────────── mood / affinity ───────────────────────────

@router.message(Command("mood"))
async def cmd_mood(message: Message, command: CommandObject, bot: Bot) -> None:
    chat_id = message.chat.id
    args = (command.args or "").split()
    if not args:
        m = await mood_get(chat_id)
        await message.reply(f"mood: {m:+.2f} ({_mood_band(m)})")
        return
    if args[0] == "set" and len(args) == 2 and await _require_admin(message, bot):
        try:
            v = float(args[1])
        except ValueError:
            await message.reply("usage: /mood set <-1..1>")
            return
        new = await mood_set(chat_id, v)
        await message.reply(f"mood set to {new:+.2f} ({_mood_band(new)}).")
        return
    if args[0] == "reset" and await _require_admin(message, bot):
        await mood_set(chat_id, 0.0)
        await message.reply("mood reset.")
        return
    await message.reply("usage: /mood | /mood set <-1..1> | /mood reset")


@router.message(Command("affinity"))
async def cmd_affinity(message: Message, bot: Bot) -> None:
    t = _target(message) or message.from_user
    a = await affinity_get(message.chat.id, t.id)
    await message.reply(f"{t.first_name}: affinity {a:+.2f} ({_aff_band(a)})")


# ─────────────────────────── night window ───────────────────────────

def in_night_window(cfg: Cfg, now: datetime) -> bool:
    if cfg.night_from == cfg.night_to:
        return False
    h = now.hour
    if cfg.night_from < cfg.night_to:
        return cfg.night_from <= h < cfg.night_to
    return h >= cfg.night_from or h < cfg.night_to


# ─────────────────────────── enforcement ───────────────────────────

@router.message(F.text)
async def enforce(message: Message, bot: Bot) -> None:
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    if not message.from_user or message.from_user.is_bot:
        return
    if message.text.startswith("/"):
        return

    chat_id, user_id = message.chat.id, message.from_user.id
    if await is_admin(bot, chat_id, user_id):
        return
    cfg = await cfg_get(chat_id)

    if cfg.captcha:
        async with db() as d:
            cur = await d.execute(
                "SELECT 1 FROM capture WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            if await cur.fetchone():
                await safe_delete(message)
                return

    if in_night_window(cfg, now_local()):
        await safe_delete(message)
        return

    if cfg.antiflood and await flood_hits(chat_id, user_id) > FLOOD_MAX:
        await mute(bot, chat_id, user_id, 300)
        await safe_delete(message)
        await affinity_nudge(chat_id, user_id, -0.2)
        await mood_nudge(chat_id, -0.05)
        await message.answer(await say(chat_id, user_id, "muted_flood",
                                       name=message.from_user.first_name))
        return

    if cfg.badwords:
        hit = await find_badword(chat_id, message.text)
        if hit:
            await safe_delete(message)
            count = await warn_inc(chat_id, user_id, f"word:{hit}")
            await affinity_nudge(chat_id, user_id, -0.3)
            await mood_nudge(chat_id, -0.05)
            if count >= WARN_LIMIT:
                await mute(bot, chat_id, user_id, WARN_MUTE_SECONDS)
                await warn_reset(chat_id, user_id)
                await message.answer(
                    f"{message.from_user.first_name} muted {WARN_MUTE_SECONDS // 60} min."
                )
            else:
                await message.answer(await say(chat_id, user_id, "warn_issued",
                                               name=message.from_user.first_name,
                                               n=count, reason=f"word:{hit}"))
            return

    if cfg.antilink and LINK_RE.search(message.text):
        url = first_url(message.text)
        if url and await domain_allowed(chat_id, url):
            return
        await safe_delete(message)
        count = await warn_inc(chat_id, user_id, "link")
        await affinity_nudge(chat_id, user_id, -0.2)
        await mood_nudge(chat_id, -0.03)
        if count >= WARN_LIMIT:
            await mute(bot, chat_id, user_id, WARN_MUTE_SECONDS)
            await warn_reset(chat_id, user_id)
            await message.answer(
                f"{message.from_user.first_name} muted {WARN_MUTE_SECONDS // 60} min — link."
            )
        else:
            await message.answer(await say(chat_id, user_id, "link_removed",
                                           n=count, reason="link"))


# ─────────────────────────── errors + main ───────────────────────────

@router.errors()
async def on_error(event) -> bool:
    log.exception("handler error: %s", event.exception)
    return True


async def main() -> None:
    global DB
    DB = await open_db()
    await migrate(DB)

    start_keepalive()

    decay_task = asyncio.create_task(decay_loop())

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    me = await bot.get_me()
    log.info("starting as @%s (id=%s)", me.username, me.id)

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        decay_task.cancel()
        for task in _captcha_tasks.values():
            task.cancel()
        if DB is not None:
            await DB.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("stopped")
