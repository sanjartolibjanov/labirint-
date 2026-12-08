"""
Strelka Mini App: bot + admin panel + API (bitta fayl).

Ishga tushirish:  python bot.py
.env:  BOT_TOKEN, ADMIN_ID, WEBAPP_URL (https), APP_SHORT (ixtiyoriy), HOST, PORT
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery,
                           ChatJoinRequest, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           WebAppInfo)
from dotenv import load_dotenv

load_dotenv()
def _clean_token(raw):
    """Render/Railway'ga nusxalaganda qo'shilib qoladigan qo'shtirnoq, «bot»/«BOT_TOKEN=» prefiksi, probel va
    ko'rinmas belgilarni olib tashlaydi. Topilmasa — tozalangan matnning o'zi."""
    import re as _re
    t = _re.sub(r"[\s\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff\u00a0]", "", str(raw or ""))
    m = _re.search(r"\d{5,}:[A-Za-z0-9_-]{30,}", t)
    return m.group(0) if m else t.strip("'\"`")


def _first_id(raw):
    import re as _re
    m = _re.search(r"-?\d{3,}", str(raw or ""))
    return int(m.group(0)) if m else 0


_RAW_TOKEN = os.getenv("BOT_TOKEN", "")
BOT_TOKEN = _clean_token(_RAW_TOKEN)
ADMIN_ID = _first_id(os.getenv("ADMIN_ID") or os.getenv("ADMIN_IDS"))
print(f"[bot] BOT_TOKEN: bot ID={BOT_TOKEN.split(':')[0] if ':' in BOT_TOKEN else '?'}, uzunlik={len(BOT_TOKEN)} "
      f"(asl={len(_RAW_TOKEN)}){', ortiqcha belgilar olib tashlandi' if BOT_TOKEN != _RAW_TOKEN else ''} | ADMIN_ID={ADMIN_ID or 'YO‘Q'}",
      flush=True)
# Railway'da WEBAPP_URL yozilmasa, Railway bergan domen avtomatik olinadi
WEBAPP_URL = (os.getenv("WEBAPP_URL")
              or (f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN')}" if os.getenv("RAILWAY_PUBLIC_DOMAIN") else "")
              or os.getenv("RENDER_EXTERNAL_URL", "")  # Render manzili avtomatik
              ).strip().rstrip("/")
APP_SHORT = os.getenv("APP_SHORT", "").strip()      # BotFather /newapp dagi short name (bo'sh bo'lsa ?start= havola ishlatiladi)
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
DEV_MODE = os.getenv("DEV_MODE", "0") == "1"        # faqat brauzerda sinash uchun
BASE_DIR = Path(__file__).parent
WEBAPP_DIR = BASE_DIR / "webapp"
# Ma'lumotlar papkasi — HAR DOIM Railway Volume ichida (aks holda har deploy'da baza o'chib ketadi).
# Railway volume ulangan papkani RAILWAY_VOLUME_MOUNT_PATH da o'zi beradi (masalan /data yoki /app/data).
# DATA_DIR / DB_FILE qiymatlaridagi ko'rinmas belgilar (oxiridagi yangi qator, bo'sh joy) olib tashlanadi.
_VOL = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip().rstrip("/")
_dd = (os.getenv("DATA_DIR") or "").strip()
if _VOL and _dd and not (os.path.abspath(_dd) + os.sep).startswith(os.path.abspath(_VOL) + os.sep):
    print(f"[DB] DIQQAT: DATA_DIR={_dd!r} volume ({_VOL}) ichida emas — baza har deploy'da o'chib ketardi. "
          f"Volume ishlatiladi: {_VOL}", flush=True)
    _dd = ""
DATA_DIR = Path(_dd or _VOL or ("/data" if os.path.isdir("/data") else BASE_DIR))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / ((os.getenv("DB_FILE") or "").strip() or "miniapp.db")


def _db_users(path) -> int:
    try:
        c = sqlite3.connect(str(path), timeout=30)
        try:
            return int(c.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        finally:
            c.close()
    except Exception:
        return -1


def _find_volume_db():
    """Bir martalik: kerakli nomdagi baza bo'sh/yo'q bo'lsa — volume ichidagi eng katta bazani (nomida ko'rinmas belgi
    bo'lsa ham) o'z joyiga qaytaradi. Hozirgi bo'sh baza «….bo'sh-<vaqt>» nomi bilan saqlab qo'yiladi."""
    cur = _db_users(DB_PATH) if DB_PATH.exists() else -1
    best, best_n = None, max(cur, 0)
    root = DATA_DIR
    for dirpath, dirs, files in os.walk(root):
        if str(dirpath)[len(str(root)):].count(os.sep) >= 2:
            dirs[:] = []
        for f in files:
            p = Path(dirpath) / f
            if p == DB_PATH or f == "miniapp-live.db" or f.endswith(("-wal", "-shm", "-journal")) or not f.strip().endswith(".db"):
                continue
            n = _db_users(p)
            if n > best_n:
                best, best_n = p, n
    if not best:
        return
    if DB_PATH.exists():
        aside = DB_PATH.with_name(DB_PATH.name + f".bosh-{int(time.time())}")
        os.replace(DB_PATH, aside)
        for suf in ("-wal", "-shm"):
            if os.path.exists(str(DB_PATH) + suf):
                os.replace(str(DB_PATH) + suf, str(aside) + suf)
    c = sqlite3.connect(str(best), timeout=30)
    try:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        c.close()
    os.replace(best, DB_PATH)
    print(f"[DB] VOLUME'DAGI BAZA TIKLANDI: {best.name!r} → {DB_PATH.name} ({best_n} foydalanuvchi)", flush=True)


def _merge_live_copy():
    """Bir martalik qutqarish: deploy'dan OLDIN eski konteynerdagi bazani volume'ga «miniapp-live.db» nomi bilan
    nusxalagan bo'lsangiz — undagi yangi foydalanuvchilar, so'rovlar va obunalar asosiy bazaga qo'shiladi.
    Asosiy bazada bor foydalanuvchilarning ma'lumoti (balansi) o'zgarmaydi."""
    live = DATA_DIR / "miniapp-live.db"
    if not live.exists() or not DB_PATH.exists():
        return
    c = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    moved = 0
    try:
        c.execute("ATTACH DATABASE ? AS n", (str(live),))
        c.execute("BEGIN IMMEDIATE")
        cols = lambda d, t: [r[1] for r in c.execute(f"PRAGMA {d}.table_info({t})")]
        has = lambda t: c.execute("SELECT 1 FROM n.sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
        new_ids = [r[0] for r in c.execute("SELECT id FROM n.users WHERE id NOT IN (SELECT id FROM main.users)")]
        moved = len(new_ids)
        uc = [x for x in cols("n", "users") if x in cols("main", "users")]
        c.execute(f"INSERT INTO main.users({','.join(uc)}) SELECT {','.join(uc)} FROM n.users WHERE id NOT IN (SELECT id FROM main.users)")
        if new_ids:  # yangi kelganlarni taklif qilgan eski foydalanuvchilarga do'st va mukofot
            r = c.execute("SELECT value FROM main.settings WHERE key='ref_reward'").fetchone()
            rr = int(r[0]) if r else DEFAULTS["ref_reward"]
            c.execute("CREATE TEMP TABLE _new(id INTEGER PRIMARY KEY)")
            c.executemany("INSERT INTO _new VALUES (?)", [(i,) for i in new_ids])
            c.execute("UPDATE main.users SET friends = friends + (SELECT COUNT(*) FROM n.users x JOIN _new ON _new.id=x.id WHERE x.ref_by=main.users.id), "
                      "balance = balance + ? * (SELECT COUNT(*) FROM n.users x JOIN _new ON _new.id=x.id WHERE x.ref_by=main.users.id) "
                      "WHERE id IN (SELECT ref_by FROM n.users x JOIN _new ON _new.id=x.id) AND id NOT IN (SELECT id FROM _new)", (rr,))
        if has("withdrawals"):
            wc = [x for x in cols("n", "withdrawals") if x != "id" and x in cols("main", "withdrawals")]
            c.execute(f"INSERT INTO main.withdrawals({','.join(wc)}) SELECT {','.join(wc)} FROM n.withdrawals w "
                      "WHERE NOT EXISTS (SELECT 1 FROM main.withdrawals m WHERE m.user_id=w.user_id AND m.created=w.created)")
        for t in ("join_requests", "user_subs"):
            if has(t):
                tc = [x for x in cols("n", t) if x in cols("main", t)]
                c.execute(f"INSERT OR IGNORE INTO main.{t}({','.join(tc)}) SELECT {','.join(tc)} FROM n.{t}")
        c.execute("COMMIT")
    except Exception as e:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        print(f"[DB] miniapp-live.db ni qo'shishda xato: {e}", flush=True)
        return
    finally:
        c.close()
    os.replace(live, live.with_name(f"miniapp-live.qoshildi-{int(time.time())}.db.bak"))
    print(f"[DB] miniapp-live.db qo'shildi: {moved} ta yangi foydalanuvchi ko'chirildi", flush=True)


if _VOL:
    try:
        _find_volume_db()
        _merge_live_copy()
    except Exception as _e:
        print(f"[DB] volume tekshiruvida xato: {_e}", flush=True)
print(f"[DB] Baza: {DB_PATH} | Volume: {_VOL or 'ULANMAGAN — baza har deployda o‘chadi!'} | "
      f"foydalanuvchilar: {_db_users(DB_PATH) if DB_PATH.exists() else 'yangi baza'}", flush=True)

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN yo'q: Render → servis → Environment bo'limida BOT_TOKEN qo'shing")
if ":" not in BOT_TOKEN or not BOT_TOKEN.split(":")[0].isdigit():
    raise SystemExit("BOT_TOKEN noto'g'ri ko'rinishda. @BotFather → /mybots → bot → API Token dagi tokenni to'liq nusxalang "
                     "(masalan 123456789:AA...)")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("strelka")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
BOT_USERNAME = ""

# ----------------------------------------------------------------- DB

# ----------------------------------------------------------------- zaxiradan tiklash (bot qayta ishga tushganda)
RESTORE_PENDING = Path(str(DB_PATH) + ".tiklash")   # /tiklash tasdiqlanganda tayyorlanadi


def _apply_pending_restore():
    if not RESTORE_PENDING.exists():
        return
    try:
        if DB_PATH.exists():
            for suf in ("", "-wal", "-shm"):
                if os.path.exists(str(DB_PATH) + suf):
                    import shutil as _sh
                    _sh.copy2(str(DB_PATH) + suf, str(DB_PATH) + ".tiklashdan-oldin" + suf)
        for suf in ("-wal", "-shm"):  # eski bazaning WAL fayllari yangi bazaga tegishli emas
            if os.path.exists(str(DB_PATH) + suf):
                os.remove(str(DB_PATH) + suf)
        os.replace(RESTORE_PENDING, DB_PATH)
        print("[DB] Baza zaxiradan tiklandi", flush=True)
    except Exception as e:
        print(f"[DB] Tiklashda xato: {e}", flush=True)


_apply_pending_restore()
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

DEFAULTS = {"reward": 1000, "ref_reward": 1000, "min_withdraw": 300000,
            "need_friends": 15,   # har bir yechib olish uchun kerak bo'lgan faol do'stlar (0 = talab yo'q)
            "wd_chat": 0}         # arizalar tushadigan kanal ID si (0 = ulanmagan, arizalar adminga keladi)


def init_db():
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY, username TEXT, name TEXT,
        balance INTEGER NOT NULL DEFAULT 0, friends INTEGER NOT NULL DEFAULT 0,
        solved INTEGER NOT NULL DEFAULT 0, ref_by INTEGER,
        created INTEGER NOT NULL, last_seen INTEGER NOT NULL,
        blocked INTEGER NOT NULL DEFAULT 0,
        lv_token TEXT, lv_left INTEGER NOT NULL DEFAULT 0, lv_ts REAL NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS withdrawals(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        card TEXT NOT NULL, amount INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', created INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS channels(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,   -- 'plain' | 'request'
        title TEXT NOT NULL, link TEXT NOT NULL, chat_id INTEGER,
        auto_approve INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS join_requests(
        user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, ts INTEGER NOT NULL,
        PRIMARY KEY(user_id, chat_id)
    );
    CREATE TABLE IF NOT EXISTS user_subs(
        user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
        PRIMARY KEY(user_id, channel_id)
    );
    """)
    # eski bazalar uchun yangi ustunlar
    ucols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
    if "friends_used" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN friends_used INTEGER NOT NULL DEFAULT 0")
    if "level" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN level INTEGER NOT NULL DEFAULT 1")
    if "remind_bonus_given" not in ucols:  # eslatma bonusi berilgan vaqt (har kimga bir marta)
        db.execute("ALTER TABLE users ADD COLUMN remind_bonus_given INTEGER")
    db.execute("""CREATE TABLE IF NOT EXISTS remind_slots(
        day TEXT NOT NULL, slot TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0,
        blocked INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
        bonus_users INTEGER NOT NULL DEFAULT 0, bonus_sum INTEGER NOT NULL DEFAULT 0, late INTEGER NOT NULL DEFAULT 0,
        started INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, slot))""")
    wcols = {r["name"] for r in db.execute("PRAGMA table_info(withdrawals)")}
    if "used" not in wcols:
        db.execute("ALTER TABLE withdrawals ADD COLUMN used INTEGER NOT NULL DEFAULT 0")
    db.commit()


def get_setting(key: str) -> int:
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return int(r["value"]) if r else DEFAULTS[key]


def set_setting(key: str, value: int):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    db.commit()


def get_user(uid: int):
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def upsert_user(uid: int, username, name):
    now = int(time.time())
    db.execute(
        "INSERT INTO users(id,username,name,created,last_seen) VALUES(?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name, "
        "last_seen=excluded.last_seen, blocked=0",
        (uid, username, name, now, now))
    db.commit()
    return get_user(uid)


def try_referral(uid: int, inviter: int) -> bool:
    """Yangi foydalanuvchi uchun bir marta, taklif qilgan odamga mukofot."""
    if uid == inviter:
        return False
    u, inv = get_user(uid), get_user(inviter)
    if not u or not inv or u["ref_by"] is not None:
        return False
    if time.time() - u["created"] > 3600:        # faqat yangi kelganlar uchun
        return False
    db.execute("UPDATE users SET ref_by=? WHERE id=?", (inviter, uid))
    db.execute("UPDATE users SET friends=friends+1, balance=balance+? WHERE id=?",
               (get_setting("ref_reward"), inviter))
    db.commit()
    return True


def one(sql: str, *args):
    return db.execute(sql, args).fetchone()[0]


# Faol do'st: sizning havolangiz orqali kirgan va barcha majburiy obuna kanallaridan o'tgan odam
ACTIVE_SQL = ("SELECT COUNT(*) FROM users u WHERE u.ref_by=? AND NOT EXISTS ("
              "SELECT 1 FROM channels c WHERE NOT EXISTS ("
              "SELECT 1 FROM user_subs s WHERE s.user_id=u.id AND s.channel_id=c.id))")


def friend_stats(uid: int) -> dict:
    total = one("SELECT COUNT(*) FROM users WHERE ref_by=?", uid)
    active = one(ACTIVE_SQL, uid)
    u = get_user(uid)
    used = u["friends_used"] if u else 0          # oldingi yechib olishlarga sarflangan do'stlar
    return {"friends_total": total, "friends_active": active,
            "friends_inactive": total - active,
            "friends_free": max(0, active - used),
            "need_friends": get_setting("need_friends")}


def fmt(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


def luhn_ok(card: str) -> bool:
    s, alt = 0, False
    for ch in reversed(card):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        s += d
        alt = not alt
    return s % 10 == 0


def esc(s) -> str:
    return html.escape(str(s or ""))


def play_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 O'ynash", web_app=WebAppInfo(url=WEBAPP_URL))]])


async def notify_referral(inviter: int, name: str):
    try:
        await bot.send_message(
            inviter, f"🎉 <b>{esc(name)}</b> havolangiz orqali qo'shildi!\n"
                     f"Sizga <b>{fmt(get_setting('ref_reward'))} so'm</b> berildi.")
    except Exception:
        pass


# ----------------------------------------------------------------- Majburiy obuna
def gate_item(ch) -> dict:
    return {"id": ch["id"], "title": ch["title"], "link": ch["link"], "kind": ch["kind"]}


def add_channel(kind: str, title: str, link: str, chat_id=None):
    db.execute("INSERT INTO channels(kind,title,link,chat_id,created) VALUES(?,?,?,?,?)",
               (kind, title, link, chat_id, int(time.time())))
    db.commit()


async def is_member(chat_id: int, uid: int) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, uid)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def compute_gate(uid: int, verify: bool = False) -> list:
    """Foydalanuvchi hali o'tmagan majburiy obuna kanallari ro'yxati.

    - zayavka havola: zayavka tashlagan (bazada yozilgan) yoki kanal a'zosi bo'lsa o'tgan hisoblanadi;
    - oddiy havola: tekshirilmaydi, «Tekshirish» bosilganda (verify=True) o'tgan hisoblanadi;
    - bir marta o'tgan kanal qayta ko'rsatilmaydi.
    """
    unmet = []
    passed = {r[0] for r in db.execute("SELECT channel_id FROM user_subs WHERE user_id=?", (uid,))}
    for ch in db.execute("SELECT * FROM channels ORDER BY id").fetchall():
        if ch["id"] in passed:
            continue
        ok = False
        if ch["kind"] == "request":
            ok = db.execute("SELECT 1 FROM join_requests WHERE user_id=? AND chat_id=?",
                            (uid, ch["chat_id"])).fetchone() is not None
            if not ok and verify:
                ok = await is_member(ch["chat_id"], uid)
        elif verify:
            ok = True
        if ok:
            db.execute("INSERT OR IGNORE INTO user_subs(user_id,channel_id) VALUES(?,?)", (uid, ch["id"]))
        else:
            unmet.append(ch)
    db.commit()
    return unmet


@dp.chat_join_request()
async def on_join_request(r: ChatJoinRequest):
    """Kanalga zayavka tashlanganda (bot kanalda admin bo'lishi kerak)."""
    ch = db.execute("SELECT * FROM channels WHERE kind='request' AND chat_id=?", (r.chat.id,)).fetchone()
    if not ch:
        return
    db.execute("INSERT OR IGNORE INTO join_requests(user_id,chat_id,ts) VALUES(?,?,?)",
               (r.from_user.id, r.chat.id, int(time.time())))
    db.execute("INSERT OR IGNORE INTO user_subs(user_id,channel_id) VALUES(?,?)", (r.from_user.id, ch["id"]))
    db.commit()
    if ch["auto_approve"]:
        try:
            await r.approve()
        except Exception as e:
            log.warning("zayavkani qabul qilib bo'lmadi: %s", e)


# ----------------------------------------------------------------- Foydalanuvchi: /start
@dp.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject):
    u = m.from_user
    upsert_user(u.id, u.username, u.full_name)
    arg = command.args or ""
    if arg.startswith("ref_") and arg[4:].isdigit():
        if try_referral(u.id, int(arg[4:])):
            await notify_referral(int(arg[4:]), u.full_name)
    text = (f"Salom, <b>{esc(u.first_name)}</b>! 👋\n\n"
            f"🎯 Strelkalar labirintini yeching: yo'li ochiq strelkani bosing, u chiqib ketadi.\n"
            f"💰 Har bir strelka uchun <b>{fmt(get_setting('reward'))} so'm</b>.\n"
            f"👥 Do'st taklif qilsangiz, har biri uchun <b>{fmt(get_setting('ref_reward'))} so'm</b>.\n"
            f"💳 Minimal chiqarish: <b>{fmt(get_setting('min_withdraw'))} so'm</b>.\n\n"
            f"Boshlash uchun pastdagi tugmani bosing 👇")
    await m.answer(text, reply_markup=play_kb())


# ----------------------------------------------------------------- Admin panel
admin = Router()
admin.message.filter(F.from_user.id == ADMIN_ID)
admin.callback_query.filter(F.from_user.id == ADMIN_ID)


class Ads(StatesGroup):
    waiting = State()
    confirm = State()


class SetVal(StatesGroup):
    waiting = State()


SET_NAMES = {"reward": "🎯 Strelka mukofoti",
             "ref_reward": "👥 Referal mukofoti",
             "min_withdraw": "💳 Minimal chiqarish"}


def admin_menu_kb() -> InlineKeyboardMarkup:
    web_row = [[InlineKeyboardButton(text="🖥 Web admin panel", web_app=WebAppInfo(url=f"{WEBAPP_URL}/admin"))]] if WEBAPP_URL else []
    return InlineKeyboardMarkup(inline_keyboard=web_row + [
        [InlineKeyboardButton(text="📊 Statistika", callback_data="adm:stats"),
         InlineKeyboardButton(text="📢 Reklama", callback_data="adm:ads")],
        [InlineKeyboardButton(text="⚙️ Sozlamalar", callback_data="adm:set"),
         InlineKeyboardButton(text="💸 To'lov so'rovlari", callback_data="adm:wd")],
        [InlineKeyboardButton(text="📣 Majburiy obuna", callback_data="adm:subs")],
        [InlineKeyboardButton(text="📤 Yechib olish arizasi", callback_data="adm:wdch")],
        [InlineKeyboardButton(text="💾 Zaxira nusxa", callback_data="bk:view")]])


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")]])


async def safe_edit(c: CallbackQuery, text: str, kb=None):
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@admin.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Admin panel</b>", reply_markup=admin_menu_kb())


@admin.callback_query(F.data == "adm:home")
async def adm_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c, "🛠 <b>Admin panel</b>", admin_menu_kb())
    await c.answer()


# ---- statistika
@admin.callback_query(F.data == "adm:stats")
async def adm_stats(c: CallbackQuery):
    day = int(time.time()) - 86400
    week = int(time.time()) - 7 * 86400
    text = (
        "📊 <b>Statistika</b>\n\n"
        f"👤 Jami foydalanuvchi: <b>{fmt(one('SELECT COUNT(*) FROM users'))}</b>\n"
        f"🆕 Oxirgi 24 soatda yangi: <b>{fmt(one('SELECT COUNT(*) FROM users WHERE created>?', day))}</b>\n"
        f"🔥 24 soatda faol: <b>{fmt(one('SELECT COUNT(*) FROM users WHERE last_seen>?', day))}</b>\n"
        f"📅 7 kunda faol: <b>{fmt(one('SELECT COUNT(*) FROM users WHERE last_seen>?', week))}</b>\n"
        f"🚫 Botni bloklagan: <b>{fmt(one('SELECT COUNT(*) FROM users WHERE blocked=1'))}</b>\n\n"
        f"🎯 Yechilgan strelkalar: <b>{fmt(one('SELECT COALESCE(SUM(solved),0) FROM users'))}</b>\n"
        f"👥 Referallar: <b>{fmt(one('SELECT COALESCE(SUM(friends),0) FROM users'))}</b>\n"
        f"💰 Foydalanuvchilar balansi: <b>{fmt(one('SELECT COALESCE(SUM(balance),0) FROM users'))} so'm</b>\n\n"
        f"⏳ Kutilayotgan so'rovlar: <b>{fmt(one('SELECT COUNT(*) FROM withdrawals WHERE status=?', 'pending'))}</b> "
        f"({fmt(one('SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status=?', 'pending'))} so'm)\n"
        f"✅ To'langan: <b>{fmt(one('SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status=?', 'paid'))} so'm</b>"
    )
    await safe_edit(c, text, back_kb())
    await c.answer()


# ---- reklama
@admin.callback_query(F.data == "adm:ads")
async def adm_ads(c: CallbackQuery, state: FSMContext):
    await state.set_state(Ads.waiting)
    await safe_edit(
        c, "📢 <b>Reklama</b>\n\nYubormoqchi bo'lgan xabarni yuboring: matn, rasm, video, GIF, "
           "fayl, audio, ovozli xabar, stiker, so'rovnoma. Istalgan turda bo'ladi (bitta xabar).\n\n"
           "Bekor qilish: /admin", back_kb())
    await c.answer()


@admin.message(Ads.waiting)
async def ads_got(m: Message, state: FSMContext):
    await state.update_data(chat_id=m.chat.id, msg_id=m.message_id)
    await state.set_state(Ads.confirm)
    total = one("SELECT COUNT(*) FROM users WHERE blocked=0")
    await m.answer("👆 Reklama shunday ko'rinadi.\n"
                   f"Qabul qiluvchilar: <b>{fmt(total)}</b> ta foydalanuvchi.",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                       [InlineKeyboardButton(text="✅ «O'ynash» tugmasi bilan yuborish", callback_data="ads:go:1")],
                       [InlineKeyboardButton(text="📤 Tugmasiz yuborish", callback_data="ads:go:0")],
                       [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="adm:home")]]),
                   reply_to_message_id=m.message_id)


# run_broadcast — pastda («REKLAMA (tez, parallel)» bo'limi): ~20 xabar/soniya, eslatma bilan bir vaqtda ketmaydi.


@admin.callback_query(Ads.confirm, F.data.startswith("ads:go:"))
async def ads_go(c: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    with_button = c.data.endswith(":1")
    await safe_edit(c, "⏳ Reklama yuborilmoqda... Tugagach xabar beraman.")
    asyncio.create_task(run_broadcast(data["chat_id"], data["msg_id"], with_button))
    await c.answer()


# ---- sozlamalar
def settings_text() -> str:
    return ("⚙️ <b>Sozlamalar</b>\n\n" + "\n".join(
        f"{SET_NAMES[k]}: <b>{fmt(get_setting(k))} so'm</b>" for k in SET_NAMES))


def settings_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"✏️ {SET_NAMES[k]}", callback_data=f"set:{k}")] for k in SET_NAMES]
    rows.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@admin.callback_query(F.data == "adm:set")
async def adm_set(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c, settings_text(), settings_kb())
    await c.answer()


@admin.callback_query(F.data.startswith("set:"))
async def set_pick(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":", 1)[1]
    if key not in SET_NAMES:
        return await c.answer()
    await state.set_state(SetVal.waiting)
    await state.update_data(key=key)
    await safe_edit(c, f"{SET_NAMES[key]}\nHozirgi qiymat: <b>{fmt(get_setting(key))} so'm</b>\n\n"
                       "Yangi qiymatni raqam bilan yuboring (so'mda). Bekor qilish: /admin")
    await c.answer()


@admin.message(SetVal.waiting)
async def set_value(m: Message, state: FSMContext):
    digits = "".join(ch for ch in (m.text or "") if ch.isdigit())
    if not digits:
        return await m.answer("Faqat raqam yuboring, masalan: 1500")
    val = int(digits)
    key = (await state.get_data())["key"]
    if val > 1_000_000_000 or (key == "min_withdraw" and val < 1):
        return await m.answer("Qiymat noto'g'ri. Qaytadan yuboring.")
    set_setting(key, val)
    await state.clear()
    await m.answer(f"✅ Saqlandi: {SET_NAMES[key]} = <b>{fmt(val)} so'm</b>")
    await m.answer(settings_text(), reply_markup=settings_kb())


# ---- to'lov so'rovlari
def wd_text(r) -> str:
    u = get_user(r["user_id"])
    name = esc(u["name"]) if u else str(r["user_id"])
    card = " ".join(r["card"][i:i + 4] for i in range(0, 16, 4))
    st = friend_stats(r["user_id"])
    return (f"💸 <b>So'rov #{r['id']}</b>\n"
            f"👤 <a href=\"tg://user?id={r['user_id']}\">{name}</a> (<code>{r['user_id']}</code>)\n"
            f"💳 <code>{card}</code>\n"
            f"💰 <b>{fmt(r['amount'])} so'm</b>\n"
            f"👥 Do'stlar: {st['friends_total']} (faol: {st['friends_active']})")


def wd_kb(wid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ To'landi", callback_data=f"wd:ok:{wid}"),
        InlineKeyboardButton(text="❌ Rad etish", callback_data=f"wd:no:{wid}")]])


@admin.callback_query(F.data == "adm:wd")
async def adm_wd(c: CallbackQuery):
    rows = db.execute("SELECT * FROM withdrawals WHERE status='pending' ORDER BY id LIMIT 10").fetchall()
    total = one("SELECT COUNT(*) FROM withdrawals WHERE status='pending'")
    await safe_edit(c, f"💸 Kutilayotgan so'rovlar: <b>{total}</b>" +
                    ("" if total else "\n\nHozircha yo'q."), back_kb())
    for r in rows:
        await c.message.answer(wd_text(r), reply_markup=wd_kb(r["id"]))
    if total > len(rows):
        await c.message.answer(f"Yana {total - len(rows)} ta so'rov bor. Bularni hal qilgach qayta oching.")
    await c.answer()


@admin.callback_query(F.data.startswith("wd:"))
async def wd_decide(c: CallbackQuery):
    _, action, wid = c.data.split(":")
    wid = int(wid)
    r = db.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
    if not r:
        return await c.answer("Topilmadi", show_alert=True)
    new_status = "paid" if action == "ok" else "rejected"
    cur = db.execute("UPDATE withdrawals SET status=? WHERE id=? AND status='pending'", (new_status, wid))
    if cur.rowcount == 0:
        db.commit()
        return await c.answer("Bu so'rov allaqachon hal qilingan", show_alert=True)
    if new_status == "rejected":
        # pul ham, do'stlar ham qaytariladi
        db.execute("UPDATE users SET balance=balance+?, friends_used=MAX(0, friends_used-?) WHERE id=?",
                   (r["amount"], r["used"], r["user_id"]))
    db.commit()
    mark = "✅ To'langan" if new_status == "paid" else "❌ Rad etilgan (pul balansga qaytarildi)"
    await safe_edit(c, wd_text(r) + f"\n\n<b>{mark}</b>")
    try:
        if new_status == "paid":
            await bot.send_message(r["user_id"], f"✅ So'rovingiz bajarildi: <b>{fmt(r['amount'])} so'm</b> kartangizga o'tkazildi.")
        else:
            await bot.send_message(r["user_id"], f"❌ <b>{fmt(r['amount'])} so'm</b> chiqarish so'rovi rad etildi. Mablag' balansingizga qaytarildi.")
    except Exception:
        pass
    await c.answer()


# ---- majburiy obuna (kanallar)
class AddSub(StatesGroup):
    link = State()
    title = State()
    chat = State()
    reqlink = State()


def norm_link(s):
    s = (s or "").strip()
    if s.startswith("t.me/"):
        s = "https://" + s
    if s.startswith(("https://t.me/", "http://t.me/", "https://telegram.me/")) and " " not in s:
        return s
    return None


def subs_text() -> str:
    n = one("SELECT COUNT(*) FROM channels")
    head = "Hozircha kanal yo'q." if not n else f"Kanallar soni: <b>{n}</b>"
    return ("📣 <b>Majburiy obuna</b>\n\n" + head + "\n\n"
            "Foydalanuvchi «Hisobim» bo'limini ochganda shu kanallar ko'rsatiladi.\n"
            "🔗 Oddiy havola: obuna tekshirilmaydi.\n"
            "📝 Zayavka havola: zayavka tashlagani tekshiriladi, bir marta tashlagan odamga qayta ko'rsatilmaydi.")


def subs_kb() -> InlineKeyboardMarkup:
    rows = []
    for ch in db.execute("SELECT * FROM channels ORDER BY id").fetchall():
        icon = "📝" if ch["kind"] == "request" else "🔗"
        rows.append([InlineKeyboardButton(text=f"{icon} {ch['title']}", callback_data=f"sub:view:{ch['id']}")])
    rows.append([InlineKeyboardButton(text="➕ Kanal qo'shish", callback_data="sub:add")])
    rows.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sub_view(ch):
    is_req = ch["kind"] == "request"
    kind = "📝 Zayavka havola" if is_req else "🔗 Oddiy havola"
    passed = fmt(one("SELECT COUNT(*) FROM user_subs WHERE channel_id=?", ch["id"]))
    text = f"<b>{esc(ch['title'])}</b>\n{kind}\n{esc(ch['link'])}\n\n✅ O'tgan foydalanuvchilar: <b>{passed}</b>"
    rows = []
    if is_req:
        reqs = fmt(one("SELECT COUNT(*) FROM join_requests WHERE chat_id=?", ch["chat_id"]))
        auto_on = bool(ch["auto_approve"])
        state_txt = "yoqilgan" if auto_on else "o'chiq"
        text += f"\n📝 Zayavkalar: <b>{reqs}</b>\n🤖 Avto-qabul: <b>{state_txt}</b>"
        btn_txt = "🤖 Avto-qabulni o'chirish" if auto_on else "🤖 Avto-qabulni yoqish"
        rows.append([InlineKeyboardButton(text=btn_txt, callback_data=f"sub:auto:{ch['id']}")])
    rows.append([InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"sub:del:{ch['id']}")])
    rows.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:subs")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@admin.callback_query(F.data == "adm:subs")
async def adm_subs(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c, subs_text(), subs_kb())
    await c.answer()


@admin.callback_query(F.data.startswith("sub:view:"))
async def sub_view_cb(c: CallbackQuery):
    ch = db.execute("SELECT * FROM channels WHERE id=?", (int(c.data.split(":")[2]),)).fetchone()
    if not ch:
        return await c.answer("Topilmadi", show_alert=True)
    text, kb = sub_view(ch)
    await safe_edit(c, text, kb)
    await c.answer()


@admin.callback_query(F.data.startswith("sub:auto:"))
async def sub_auto(c: CallbackQuery):
    cid = int(c.data.split(":")[2])
    db.execute("UPDATE channels SET auto_approve=1-auto_approve WHERE id=?", (cid,))
    db.commit()
    ch = db.execute("SELECT * FROM channels WHERE id=?", (cid,)).fetchone()
    if ch:
        text, kb = sub_view(ch)
        await safe_edit(c, text, kb)
    await c.answer("Saqlandi")


@admin.callback_query(F.data.startswith("sub:del:"))
async def sub_del(c: CallbackQuery):
    cid = int(c.data.split(":")[2])
    db.execute("DELETE FROM channels WHERE id=?", (cid,))
    db.execute("DELETE FROM user_subs WHERE channel_id=?", (cid,))
    db.commit()
    await safe_edit(c, subs_text(), subs_kb())
    await c.answer("O'chirildi")


@admin.callback_query(F.data == "sub:add")
async def sub_add(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c, "Qanday havola qo'shamiz?\n\n"
                       "🔗 <b>Oddiy havola</b>: obuna tekshirilmaydi.\n"
                       "📝 <b>Zayavka havola</b>: foydalanuvchi zayavka tashlagani tekshiriladi "
                       "(bot kanalda admin bo'lishi kerak).",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🔗 Oddiy havola", callback_data="sub:kind:plain")],
                        [InlineKeyboardButton(text="📝 Zayavka havola", callback_data="sub:kind:request")],
                        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:subs")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("sub:kind:"))
async def sub_kind(c: CallbackQuery, state: FSMContext):
    kind = c.data.split(":")[2]
    if kind == "plain":
        await state.set_state(AddSub.link)
        await safe_edit(c, "🔗 Kanal havolasini yuboring (masalan: https://t.me/kanal_nomi).\nBekor qilish: /admin")
    else:
        await state.set_state(AddSub.chat)
        await safe_edit(c, "📝 Avval botni kanalga <b>admin</b> qiling («Foydalanuvchilarni taklif qilish» huquqi bilan).\n\n"
                           "Keyin kanaldan istalgan xabarni shu yerga <b>forward</b> qiling yoki "
                           "kanal @username / ID sini (-100...) yuboring.\nBekor qilish: /admin")
    await c.answer()


@admin.message(AddSub.link)
async def sub_link(m: Message, state: FSMContext):
    link = norm_link(m.text)
    if not link:
        return await m.answer("Havola noto'g'ri. https://t.me/... ko'rinishida yuboring.")
    await state.update_data(link=link)
    await state.set_state(AddSub.title)
    await m.answer("Kanal nomini yuboring (tugmada shunday ko'rinadi):")


@admin.message(AddSub.title)
async def sub_title(m: Message, state: FSMContext):
    title = (m.text or "").strip()
    if not title or len(title) > 40:
        return await m.answer("Nom 1-40 belgidan iborat bo'lsin.")
    data = await state.get_data()
    add_channel("plain", title, data["link"])
    await state.clear()
    await m.answer("✅ Kanal qo'shildi.")
    await m.answer(subs_text(), reply_markup=subs_kb())


@admin.message(AddSub.chat)
async def sub_chat(m: Message, state: FSMContext):
    target = None
    fo = getattr(m, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        target = fo.chat.id
    elif m.text and (m.text.startswith("@") or m.text.strip().lstrip("-").isdigit()):
        target = m.text.strip()
        if target.lstrip("-").isdigit():
            target = int(target)
    if target is None:
        return await m.answer("Kanaldan xabar forward qiling yoki @username / ID yuboring.")
    try:
        chat = await bot.get_chat(target)
        me_member = await bot.get_chat_member(chat.id, bot.id)
    except Exception:
        return await m.answer("Kanal topilmadi yoki bot kanalda yo'q. Botni kanalga admin qilib, qayta yuboring.")
    if me_member.status != "administrator":
        return await m.answer("Bot bu kanalda admin emas. Admin qilib, qayta yuboring.")
    await state.update_data(chat_id=chat.id, title=(chat.title or str(chat.id))[:40])
    await state.set_state(AddSub.reqlink)
    await m.answer(f"✅ Kanal: <b>{esc(chat.title)}</b>\n\n"
                   "Endi zayavka havolasini yuboring (kanalda «Zayavka bilan qo'shilish» yoqilgan havola).\n"
                   "Yoki <code>avto</code> deb yozing: bot o'zi zayavkali havola yaratadi.")


@admin.message(AddSub.reqlink)
async def sub_reqlink(m: Message, state: FSMContext):
    data = await state.get_data()
    txt = (m.text or "").strip()
    if txt.lower() in ("avto", "auto"):
        try:
            inv = await bot.create_chat_invite_link(data["chat_id"], name="MiniApp", creates_join_request=True)
            link = inv.invite_link
        except Exception:
            return await m.answer("Havola yaratib bo'lmadi. Botda «Foydalanuvchilarni taklif qilish» huquqi bormi?")
    else:
        link = norm_link(txt)
        if not link:
            return await m.answer("Havola noto'g'ri. https://t.me/+... yuboring yoki <code>avto</code> deb yozing.")
    add_channel("request", data["title"], link, data["chat_id"])
    await state.clear()
    await m.answer("✅ Kanal qo'shildi.")
    await m.answer(subs_text(), reply_markup=subs_kb())


# ---- yechib olish arizasi: kanal va do'st talabi
class SetWd(StatesGroup):
    chat = State()
    need = State()


async def wdch_text() -> str:
    chat_id = get_setting("wd_chat")
    if chat_id:
        try:
            title = esc((await bot.get_chat(chat_id)).title)
        except Exception:
            title = str(chat_id)
        ch = f"<b>{title}</b>"
    else:
        ch = "ulanmagan (arizalar botda, sizga keladi)"
    need = get_setting("need_friends")
    need_txt = f"<b>{need}</b> ta faol do'st" if need else "<b>o'chirilgan</b>"
    return ("📤 <b>Yechib olish arizasi</b>\n\n"
            f"📡 Ariza kanali: {ch}\n"
            f"👥 Har bir yechib olish uchun talab: {need_txt}\n\n"
            "Faol do'st: sizning havolangiz orqali kirgan va majburiy obuna kanallaridan o'tgan odam.\n"
            "⚠️ Arizada karta raqami bor, kanal yopiq (private) bo'lsin.")


def wdch_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📡 Kanalni ulash", callback_data="wdch:set")]]
    if get_setting("wd_chat"):
        rows.append([InlineKeyboardButton(text="🔌 Kanalni uzish", callback_data="wdch:off")])
    rows.append([InlineKeyboardButton(text="👥 Do'st talabini o'zgartirish", callback_data="wdch:need")])
    rows.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@admin.callback_query(F.data == "adm:wdch")
async def adm_wdch(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c, await wdch_text(), wdch_kb())
    await c.answer()


@admin.callback_query(F.data == "wdch:set")
async def wdch_set(c: CallbackQuery, state: FSMContext):
    await state.set_state(SetWd.chat)
    await safe_edit(c, "📡 Botni kanalga <b>admin</b> qiling (xabar yuborish huquqi bilan).\n\n"
                       "Keyin kanaldan istalgan xabarni shu yerga <b>forward</b> qiling yoki "
                       "kanal @username / ID sini (-100...) yuboring.\nBekor qilish: /admin")
    await c.answer()


@admin.callback_query(F.data == "wdch:off")
async def wdch_off(c: CallbackQuery):
    set_setting("wd_chat", 0)
    await safe_edit(c, await wdch_text(), wdch_kb())
    await c.answer("Uzildi")


@admin.callback_query(F.data == "wdch:need")
async def wdch_need(c: CallbackQuery, state: FSMContext):
    await state.set_state(SetWd.need)
    await safe_edit(c, f"Hozirgi talab: <b>{get_setting('need_friends')}</b> ta faol do'st.\n\n"
                       "Yangi sonni yuboring (0 = talab yo'q). Bekor qilish: /admin")
    await c.answer()


@admin.message(SetWd.need)
async def wdch_need_val(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not t.isdigit() or int(t) > 1000:
        return await m.answer("0 dan 1000 gacha raqam yuboring.")
    set_setting("need_friends", int(t))
    await state.clear()
    await m.answer("✅ Saqlandi.")
    await m.answer(await wdch_text(), reply_markup=wdch_kb())


@admin.message(SetWd.chat)
async def wdch_chat(m: Message, state: FSMContext):
    target = None
    fo = getattr(m, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        target = fo.chat.id
    elif m.text and (m.text.startswith("@") or m.text.strip().lstrip("-").isdigit()):
        target = m.text.strip()
        if target.lstrip("-").isdigit():
            target = int(target)
    if target is None:
        return await m.answer("Kanaldan xabar forward qiling yoki @username / ID yuboring.")
    try:
        chat = await bot.get_chat(target)
        me_member = await bot.get_chat_member(chat.id, bot.id)
        if me_member.status != "administrator":
            return await m.answer("Bot bu kanalda admin emas. Admin qilib, qayta yuboring.")
        await bot.send_message(chat.id, "✅ Yechib olish arizalari shu kanalga tushadi.")
    except Exception:
        return await m.answer("Kanalga xabar yuborib bo'lmadi. Bot kanalda admin va xabar yuborish huquqi bormi?")
    set_setting("wd_chat", chat.id)
    await state.clear()
    await m.answer("✅ Kanal ulandi.")
    await m.answer(await wdch_text(), reply_markup=wdch_kb())


# ================================================================ ZAXIRA NUSXA (yopiq kanalga avtomatik + /tiklash)
# Botni yopiq kanalga admin qilasiz → bot sizga «💾 Zaxira kanali qilib ulash» tugmasini yuboradi.
# Ulanishi bilan darhol to'liq zaxira, keyin har 6 soatda (admin panel → 💾 Zaxira) yangisi kanalga tushadi; eskilari qoladi.
# Zaxira: bazaning izchil nusxasi → .tar.gz (19 MB li qismlar: .001, .002 …) + ko'rish uchun Excel jadvali.
# Tiklash: /tiklash → zaxiraning barcha qismlarini forward qiling → «Tiklash» → bot qayta ishga tushib, bazani almashtiradi.
import io as _io
import re
import shutil
import tarfile
import tempfile
from aiogram.types import BufferedInputFile

BACKUP_NAME = "labirint"
BACKUP_PART = max(1, min(19, int(os.getenv("BACKUP_PART_MB", "19") or 19))) * 1024 * 1024  # bot 20 MB dan kattasini yuklab ololmaydi
BACKUP_HOURS = [1, 3, 6, 12, 24]
BACKUP_RUNNING = False
RESTORE_SESSIONS = {}  # {"dir", "sets": {base: {"total", "files": {idx: path}}}, "ready"}
bk = Router()


def _bget(key: str, default: str = "") -> str:
    r = db.execute("SELECT value FROM settings WHERE key=?", ("bk_" + key,)).fetchone()
    return r["value"] if r else default


def _bset(key: str, value) -> None:
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               ("bk_" + key, str(value)))
    db.commit()


def _bk_stamp(ts): return time.strftime("%Y-%m-%d_%H-%M", time.gmtime(ts + 5 * 3600))
def _bk_when(ts): return time.strftime("%d.%m.%Y %H:%M", time.gmtime(int(ts or 0) + 5 * 3600))
def _bk_num(n): return f"{int(n):,}".replace(",", " ")


def _bk_hours() -> int:
    try:
        h = int(_bget("hours", "6"))
    except ValueError:
        h = 6
    return h if h in BACKUP_HOURS else 6


def _bk_last():
    try:
        v = json.loads(_bget("last", "") or "null")
    except ValueError:
        v = None
    return v if isinstance(v, dict) else None


# ---------- Excel jadvali (.xlsx) — tiklash uchun emas, ko'rish uchun ----------
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_XL_STATUS = {"pending": "Kutilmoqda", "paid": "To‘landi", "rejected": "Rad etildi"}
_XL_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="2"><numFmt numFmtId="164" formatCode="#,##0"/><numFmt numFmtId="165" formatCode="dd.mm.yyyy hh:mm"/></numFmts>'
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>'
    '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF2F6FB0"/><bgColor indexed="64"/></patternFill></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="6">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment horizontal="left"/></xf>'
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment horizontal="left"/></xf>'
    '<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
# ustun turlari: t=matn, n=summa (1 250 000), i=ID (oddiy raqam), d=sana, s=matn (karta)
_XL_STYLE_ID = {"t": 0, "n": 2, "i": 3, "d": 4, "s": 5}


def _xl_col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _xl_esc(v):
    s = _XML_BAD.sub("", str(v))
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _xl_date(v):
    """Unix vaqt (soniya) → Excel sana raqami (Toshkent vaqti, UTC+5)."""
    try:
        t = int(v or 0)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    return (t + 5 * 3600) / 86400 + 25569


def _xl_sheet(z, name, cols, rows):
    """cols: [(sarlavha, tur, kenglik)]; rows: qiymatlar ro'yxati (generator) — faylga oqim bilan yoziladi."""
    with z.open(name, "w", force_zip64=True) as f:
        w = lambda s: f.write(s.encode("utf-8"))
        w('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
          '</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/><cols>')
        w("".join(f'<col min="{i + 1}" max="{i + 1}" width="{c[2]}" customWidth="1"/>' for i, c in enumerate(cols)))
        w('</cols><sheetData><row r="1" ht="32" customHeight="1">')
        w("".join(f'<c r="{_xl_col(i)}1" t="inlineStr" s="1"><is><t>{_xl_esc(c[0])}</t></is></c>' for i, c in enumerate(cols)))
        w("</row>")
        letters = [_xl_col(i) for i in range(len(cols))]
        n = 1
        buf = []
        for row in rows:
            n += 1
            cells = []
            for i, v in enumerate(row):
                kind = cols[i][1]
                ref = f"{letters[i]}{n}"
                if v is None or v == "":
                    continue
                if kind in ("n", "i"):
                    try:
                        cells.append(f'<c r="{ref}" s="{_XL_STYLE_ID[kind]}"><v>{int(v)}</v></c>')
                        continue
                    except (TypeError, ValueError):
                        pass
                elif kind == "d":
                    x = _xl_date(v)
                    if x is not None:
                        cells.append(f'<c r="{ref}" s="4"><v>{x:.10f}</v></c>')
                        continue
                cells.append(f'<c r="{ref}" t="inlineStr" s="{5 if kind == "s" else 0}"><is><t xml:space="preserve">{_xl_esc(v)}</t></is></c>')
            buf.append(f'<row r="{n}">{"".join(cells)}</row>')
            if len(buf) >= 2000:
                w("".join(buf))
                buf = []
        w("".join(buf))
        w(f'</sheetData><autoFilter ref="A1:{letters[-1]}{max(n, 2)}"/></worksheet>')
    return n - 1


def _xl_write(path, sheets):
    """sheets: [(varaq nomi, cols, rows)] → .xlsx (qo'shimcha kutubxonasiz)."""
    import zipfile
    ns = "http://schemas.openxmlformats.org"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   f'<Types xmlns="{ns}/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for i in range(len(sheets))) + '</Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   f'<Relationships xmlns="{ns}/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   f'<workbook xmlns="{ns}/spreadsheetml/2006/main" xmlns:r="{ns}/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{_xl_esc(s[0])}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, s in enumerate(sheets))
                   + '</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   f'<Relationships xmlns="{ns}/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i + 1}" Type="{ns}/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
                             for i in range(len(sheets)))
                   + f'<Relationship Id="rId{len(sheets) + 1}" Type="{ns}/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml", _XL_STYLES)
        counts = [_xl_sheet(z, f"xl/worksheets/sheet{i + 1}.xml", s[1], s[2]) for i, s in enumerate(sheets)]
    return counts




def _bk_excel(snap, work, ts):
    c = sqlite3.connect(snap)
    c.row_factory = sqlite3.Row
    try:
        uc = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        col = lambda n: n if n in uc else f"NULL AS {n}"

        def users():
            for r in c.execute(f"SELECT id,{col('name')},{col('username')},{col('balance')},{col('friends')},{col('solved')},{col('level')},"
                               f"{col('ref_by')},{col('created')},{col('last_seen')},{col('blocked')} FROM users ORDER BY rowid"):
                yield [r["id"], r["name"] or "", "@" + r["username"] if r["username"] else "", int(r["balance"] or 0), int(r["friends"] or 0),
                       int(r["solved"] or 0), int(r["level"] or 0), r["ref_by"] or "", r["created"] or None, r["last_seen"] or None,
                       "ha" if r["blocked"] else "yo‘q"]

        def pays():
            for r in c.execute("SELECT w.id,w.user_id,w.card,w.amount,w.status,w.created,u.name,u.username FROM withdrawals w "
                               "LEFT JOIN users u ON u.id=w.user_id ORDER BY w.id DESC"):
                yield [r["id"], r["user_id"], r["name"] or "", "@" + r["username"] if r["username"] else "", r["card"] or "",
                       int(r["amount"] or 0), _XL_STATUS.get(r["status"], r["status"]), r["created"] or None]

        path = os.path.join(work, f"{BACKUP_NAME}-royxat-{_bk_stamp(ts)}.xlsx")
        _xl_write(path, [
            ("Obunachilar", [("ID", "i", 13), ("Ism", "t", 24), ("Username", "t", 20), ("Balans (so‘m)", "n", 14), ("Do‘stlar", "i", 9),
                             ("Yechgan", "i", 9), ("Daraja", "i", 8), ("Kim taklif qilgan (ID)", "i", 14), ("Qo‘shilgan", "d", 17),
                             ("Oxirgi faollik", "d", 17), ("Botni bloklagan", "t", 11)], users()),
            ("To‘lovlar", [("№", "i", 7), ("Foydalanuvchi ID", "i", 13), ("Ism", "t", 24), ("Username", "t", 20), ("Karta", "s", 21),
                           ("Summa (so‘m)", "n", 14), ("Holat", "t", 13), ("So‘ralgan", "d", 17)], pays()),
        ])
    finally:
        c.close()
    return path


def _bk_build(work, ts):
    """Bazaning izchil nusxasi (SQLite backup API — bot ishlab turganda ham buzilmaydi) → .tar.gz → qismlar."""
    snap = os.path.join(work, "miniapp.db")
    src = sqlite3.connect(str(DB_PATH), timeout=60)
    dst = sqlite3.connect(snap)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    c = sqlite3.connect(snap)
    try:
        users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        c.close()
    man = json.dumps({"bot": BACKUP_NAME, "version": 1, "created_at": ts, "users": users, "file": "miniapp.db"},
                     ensure_ascii=False, indent=2).encode()
    arch = os.path.join(work, f"{BACKUP_NAME}-zaxira-{_bk_stamp(ts)}.tar.gz")
    with tarfile.open(arch, "w:gz", compresslevel=6) as t:
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(man)
        ti.mtime = ts
        t.addfile(ti, _io.BytesIO(man))
        t.add(snap, arcname="miniapp.db")
    try:
        xl = _bk_excel(snap, work, ts)
    except Exception as e:
        log.warning("Zaxira: Excel jadvali tayyorlanmadi: %s", e)
        xl = None
    os.remove(snap)
    size = os.path.getsize(arch)
    if size <= BACKUP_PART:
        return [arch], size, users, xl
    parts = []
    with open(arch, "rb") as f:
        i = 0
        while True:
            chunk = f.read(BACKUP_PART)
            if not chunk:
                break
            i += 1
            p = f"{arch}.{i:03d}"
            with open(p, "wb") as o:
                o.write(chunk)
            parts.append(p)
    os.remove(arch)
    return parts, size, users, xl


async def _bk_send(chat, path, caption):
    data = await asyncio.to_thread(lambda: open(path, "rb").read())
    for _ in range(4):
        try:
            return await bot.send_document(chat, BufferedInputFile(data, filename=os.path.basename(path)), caption=caption,
                                           request_timeout=300)
        except TelegramRetryAfter as e:
            await asyncio.sleep(int(e.retry_after) + 1)
    raise RuntimeError("Telegram juda tez deb rad etdi, keyinroq qayta urinib ko'ring")


class BackupError(Exception):
    pass


async def backup_run(reason="auto"):
    global BACKUP_RUNNING
    chat = _bget("chat")
    if BACKUP_RUNNING:
        raise BackupError("Zaxira olinmoqda, biroz kuting")
    if not chat:
        raise BackupError("Zaxira kanali ulanmagan")
    BACKUP_RUNNING = True
    ts = int(time.time())
    t0 = time.monotonic()
    work = tempfile.mkdtemp(prefix="zaxira-")
    try:
        parts, size, users, xl = await asyncio.to_thread(_bk_build, work, ts)
        n = len(parts)
        for i, p in enumerate(parts):
            head = (f"💾 <b>Zaxira: {BACKUP_NAME}</b>\n🕒 {_bk_when(ts)} (O'zbekiston vaqti)\n"
                    f"👥 {_bk_num(users)} foydalanuvchi · {size / 1048576:.1f} MB\n") if i == 0 else ""
            cap = head + (f"📦 Qism {i + 1}/{n}" if n > 1 else "📦 Bitta fayl")
            if i == 0:
                cap += "\n\nTiklash: botga /tiklash yozing va shu zaxiraning barcha qismlarini forward qiling."
            await _bk_send(chat, p, cap)
        note = ""
        if xl and os.path.getsize(xl) <= 49 * 1024 * 1024:
            try:
                await _bk_send(chat, xl, f"📊 <b>Excel jadvali</b> — {BACKUP_NAME}\nIchida 2 varaq: «Obunachilar» va «To‘lovlar». "
                                         "Telefonda ham, kompyuterda ham ochiladi.\n\nBu fayl tiklash uchun emas — tiklashda yuqoridagi zaxira arxivini forward qiling.")
            except Exception as e:
                note = f"Excel jadvali yuborilmadi: {e}"
        elif xl:
            note = "Excel jadvali juda katta (49 MB dan ortiq), yuborilmadi"
        last = {"at": ts, "ok": True, "users": users, "size": size, "parts": n, "reason": reason,
                "sec": round(time.monotonic() - t0), "note": note}
        _bset("last", json.dumps(last, ensure_ascii=False))
        log.info("Zaxira kanalga yuborildi: %s foydalanuvchi, %.1f MB, %s qism", users, size / 1048576, n)
        return last
    except Exception as e:
        msg = str(e) or type(e).__name__
        _bset("last", json.dumps({"at": ts, "ok": False, "error": msg, "reason": reason}, ensure_ascii=False))
        log.warning("Zaxira olinmadi: %s", msg)
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ <b>Zaxira olinmadi</b>\n{esc(msg)}\n\nBot zaxira kanalida admin ekanini tekshiring.")
        except Exception:
            pass
        raise BackupError(msg)
    finally:
        BACKUP_RUNNING = False
        shutil.rmtree(work, ignore_errors=True)


async def backup_loop():
    await asyncio.sleep(60)
    while True:
        try:
            if _bget("chat") and _bget("on", "1") == "1" and not BACKUP_RUNNING:
                last = _bk_last() or {}
                wait = 30 * 60 if last.get("ok") is False else _bk_hours() * 3600  # xato bo'lsa — 30 daqiqadan keyin qayta
                if time.time() - int(last.get("at") or 0) >= wait:
                    try:
                        await backup_run("auto")
                    except BackupError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Zaxira jadvali xatosi")
        await asyncio.sleep(60)


async def backup_link(chat_id):
    try:
        m = await bot.send_message(int(chat_id), f"✅ Bu kanal <b>{BACKUP_NAME}</b> botining zaxira kanali qilib ulandi.\n"
                                                 f"Har {_bk_hours()} soatda bu yerga bazaning to'liq zaxirasi tushadi.")
    except Exception as e:
        raise BackupError(f"Kanalga yozib bo'lmadi: {e}. Botni kanalga admin qilib qo'shing.")
    _bset("chat", str(m.chat.id))
    _bset("title", m.chat.title or "")
    _bset("on", "1")

    async def first():
        await asyncio.sleep(2)
        try:
            await backup_run("ulandi")  # birinchi to'liq zaxira darhol
        except BackupError:
            pass
    asyncio.create_task(first())


def backup_text() -> str:
    last, chat, on = _bk_last(), _bget("chat"), _bget("on", "1") == "1"
    if BACKUP_RUNNING:
        state = "⏳ Zaxira olinmoqda…"
    elif not chat:
        state = "🔴 Kanal ulanmagan"
    elif not on:
        state = "⏸ O'chirilgan"
    elif last and last.get("ok") is False:
        state = "⚠️ Oxirgi zaxira xato bo'ldi"
    else:
        state = "🟢 Ishlayapti"
    if last and last.get("ok"):
        lt = f"{_bk_when(last['at'])} · {_bk_num(last['users'])} foydalanuvchi · {last['size'] / 1048576:.1f} MB · {last['parts']} qism"
    elif last:
        lt = f"{_bk_when(last['at'])} · xato: {esc(last.get('error', ''))}"
    else:
        lt = "—"
    nxt = "—"
    if chat and on:
        nt = int(last["at"]) + _bk_hours() * 3600 if last and last.get("at") else int(time.time())
        nxt = "1 daqiqa ichida" if nt <= time.time() + 60 else _bk_when(nt)
    return (f"💾 <b>Zaxira nusxa</b> — {state}\n\n"
            f"Kanal: <b>{esc(_bget('title') or chat) if chat else 'ulanmagan'}</b>\n"
            f"Har <b>{_bk_hours()}</b> soatda\nOxirgi: {lt}\nKeyingi: {nxt}\n\n"
            + ("" if chat else "Ulash: yopiq kanal oching va botni unga <b>admin</b> qiling — bot «💾 Zaxira kanali qilib ulash» tugmasini yuboradi "
                              "(bot allaqachon admin bo'lsa — adminlikdan olib, qayta admin qiling).\n\n")
            + "Har zaxirada kanalga arxiv va Excel jadvali tushadi, eskilari qoladi.\n"
              "Tiklash: /tiklash → arxivning barcha qismlarini forward qiling.\n\n"
              "⚠️ Kanal yopiq bo'lsin: ichida obunachilar va karta raqamlari bor.")


def backup_kb() -> InlineKeyboardMarkup:
    chat, on, h = _bget("chat"), _bget("on", "1") == "1", _bk_hours()
    rows = []
    if chat:
        rows.append([InlineKeyboardButton(text="💾 Hozir zaxira olish", callback_data="bk:run")])
        rows.append([InlineKeyboardButton(text=("⏸ O'chirish" if on else "▶️ Yoqish"), callback_data="bk:toggle")])
        rows.append([InlineKeyboardButton(text=(f"• {x} soat •" if x == h else f"{x} soat"), callback_data=f"bk:h:{x}") for x in BACKUP_HOURS])
        rows.append([InlineKeyboardButton(text="✖ Kanalni uzish", callback_data="bk:unlink")])
    rows.append([InlineKeyboardButton(text="🔄 Yangilash", callback_data="bk:view"),
                 InlineKeyboardButton(text="⬅️ Orqaga", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@bk.my_chat_member(F.chat.type == "channel")
async def bk_my_chat_member(upd):
    chat = upd.chat
    st = getattr(upd.new_chat_member.status, "value", upd.new_chat_member.status)
    cur = _bget("chat")
    if st == "administrator":
        if cur and str(cur) == str(chat.id):
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💾 Zaxira kanali qilib ulash", callback_data=f"bk:link:{chat.id}")]])
        try:
            await bot.send_message(ADMIN_ID, f"🤖 Bot <b>{esc(chat.title or 'kanal')}</b> ga admin qilindi.\n\n"
                                             f"Shu kanalni <b>zaxira kanali</b> qilaymi? Darhol bazaning to'liq zaxirasi, keyin har {_bk_hours()} soatda "
                                             "yangisi shu kanalga tushadi.\n⚠️ Kanal yopiq bo'lsin: zaxirada obunachilar ma'lumotlari bor.\n\n"
                                             "<i>(Agar bu kanalni majburiy obuna yoki arizalar uchun qo'shgan bo'lsangiz — bu xabarga e'tibor bermang.)</i>",
                                   reply_markup=kb)
        except Exception:
            pass
    elif cur and str(cur) == str(chat.id):
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ Bot zaxira kanalidan (<b>{esc(chat.title or '')}</b>) chiqarildi yoki adminlikdan olindi. "
                                             "Zaxira yuborilmaydi — botni qayta admin qiling.")
        except Exception:
            pass


def _in_restore(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id == ADMIN_ID and RESTORE_SESSIONS)


@bk.message(Command("zaxira"), F.from_user.id == ADMIN_ID)
async def bk_cmd_backup(m: Message):
    await m.answer("💾 Zaxira olinmoqda…")
    try:
        r = await backup_run("qo'lda")
        await m.answer(f"✅ Zaxira kanalga yuborildi ({r['parts']} qism, {_bk_num(r['users'])} foydalanuvchi).")
    except BackupError as e:
        await m.answer(f"❌ {esc(str(e))}")


@bk.message(Command("tiklash"), F.from_user.id == ADMIN_ID)
async def bk_cmd_restore(m: Message):
    for ses in RESTORE_SESSIONS.values():
        shutil.rmtree(ses["dir"], ignore_errors=True)
    RESTORE_SESSIONS.clear()
    RESTORE_SESSIONS[ADMIN_ID] = {"dir": tempfile.mkdtemp(prefix="tiklash-"), "sets": {}, "ready": None}
    await m.answer("♻️ <b>Zaxiradan tiklash</b>\n\nZaxira kanalidan kerakli zaxiraning <b>barcha qismlarini</b> shu yerga forward qiling "
                   "(…tar.gz yoki …tar.gz.001, .002 …).\nHammasi kelgach, tiklashni tasdiqlashni so'rayman.\n\nBekor qilish: /bekor")


@bk.message(Command("bekor"), _in_restore)
async def bk_cmd_cancel(m: Message):
    for ses in RESTORE_SESSIONS.values():
        shutil.rmtree(ses["dir"], ignore_errors=True)
    RESTORE_SESSIONS.clear()
    await m.answer("Tiklash bekor qilindi.")


def _bk_part_info(name, caption):
    cap = re.search(r"Qism\s+(\d+)\s*/\s*(\d+)", caption or "", re.I)
    mm = re.fullmatch(r"(.+\.tar\.gz)\.(\d{3})", name or "")
    if mm:
        return mm.group(1), int(mm.group(2)), int(cap.group(2)) if cap else 0
    mm = re.fullmatch(r"(.+\.tar\.gz)", name or "")
    if mm:
        return mm.group(1), 1, 1
    return None


def _bk_prepare(ses_dir, files):
    arch = os.path.join(ses_dir, "zaxira.tar.gz")
    with open(arch, "wb") as o:
        for i in sorted(files):
            with open(files[i], "rb") as f:
                shutil.copyfileobj(f, o, 4 * 1024 * 1024)
    out = os.path.join(ses_dir, "ochilgan")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    with tarfile.open(arch, "r:gz") as t:
        members = {x.name: x for x in t.getmembers() if x.isfile()}
        if "manifest.json" not in members or "miniapp.db" not in members:
            raise ValueError("Bu arxiv shu botning zaxirasi emas")
        man = json.loads(t.extractfile(members["manifest.json"]).read().decode())
        if man.get("bot") != BACKUP_NAME:
            raise ValueError(f"Bu «{man.get('bot') or 'boshqa'}» botining zaxirasi, «{BACKUP_NAME}» niki emas")
        with t.extractfile(members["miniapp.db"]) as s_, open(os.path.join(out, "miniapp.db"), "wb") as d_:
            shutil.copyfileobj(s_, d_, 4 * 1024 * 1024)
    os.remove(arch)
    c = sqlite3.connect(os.path.join(out, "miniapp.db"))
    try:
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Zaxiradagi baza buzilgan")
        man["users"] = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        c.close()
    return os.path.join(out, "miniapp.db"), man


async def _bk_try_prepare(m: Message, ses, s):
    idx = sorted(s["files"])
    for i, n in enumerate(idx, 1):
        if n != i:
            return await m.answer(f"❌ {i}-qism yetishmayapti. Uni ham forward qiling.")
    try:
        dbp, man = await asyncio.to_thread(_bk_prepare, ses["dir"], s["files"])
    except Exception as e:
        return await m.answer(f"❌ Zaxirani ochib bo'lmadi: {esc(str(e))}")
    ses["ready"] = dbp
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Tiklash", callback_data="bk:restore"),
                                                InlineKeyboardButton(text="Bekor", callback_data="bk:cancel")]])
    await m.answer(f"♻️ <b>Zaxira tayyor</b>\n\nBot: {esc(str(man.get('bot', '')))}\n🕒 {_bk_when(man.get('created_at', 0))}\n"
                   f"👥 {_bk_num(man['users'])} foydalanuvchi\n\n"
                   "⚠️ Hozirgi baza shu zaxira bilan <b>almashtiriladi</b> (hozirgisi …tiklashdan-oldin nomi bilan saqlab qo'yiladi). "
                   "Bot qayta ishga tushadi.", reply_markup=kb)


@bk.message(F.document, _in_restore)
async def bk_restore_file(m: Message):
    ses = RESTORE_SESSIONS[ADMIN_ID]
    info = _bk_part_info(m.document.file_name, m.caption)
    if not info:
        return await m.answer("Bu zaxira fayli emas. Nomi …tar.gz yoki …tar.gz.001 bo'lishi kerak.")
    if (m.document.file_size or 0) > 20 * 1024 * 1024:
        return await m.answer("Fayl 20 MB dan katta — Telegram bot uni yuklab ololmaydi.")
    base, idx, total = info
    s = ses["sets"].setdefault(base, {"total": 0, "files": {}})
    ses["last"] = base
    if total:
        s["total"] = total
    dest = os.path.join(ses["dir"], f"{base}.{idx:03d}")
    try:
        await bot.download(m.document, destination=dest)
    except Exception as e:
        return await m.answer(f"❌ Faylni yuklab bo'lmadi: {esc(str(e))}")
    s["files"][idx] = dest
    have = len(s["files"])
    if s["total"] and have >= s["total"]:
        return await _bk_try_prepare(m, ses, s)
    kb = None if s["total"] else InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Hammasi yuborildi", callback_data="bk:ready")]])
    await m.answer(f"📥 {idx}-qism qabul qilindi ({have}{'/' + str(s['total']) if s['total'] else ''})."
                   + ("" if s["total"] else "\nHammasini yuborgach, pastdagi tugmani bosing."), reply_markup=kb)


@bk.callback_query(F.data.startswith("bk:"))
async def bk_callback(c: CallbackQuery):
    if not c.from_user or c.from_user.id != ADMIN_ID:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    data = c.data or ""
    mm = re.fullmatch(r"bk:link:(-?\d+)", data)
    if mm:
        try:
            await backup_link(mm.group(1))
            await c.answer("✅ Zaxira kanali ulandi. Birinchi to'liq zaxira hozir yuboriladi.", show_alert=True)
            try:
                await c.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        except BackupError as e:
            await c.answer(str(e)[:190], show_alert=True)
        return
    if data in ("bk:view", "bk:toggle", "bk:unlink", "bk:run") or data.startswith("bk:h:"):
        if data == "bk:toggle":
            _bset("on", "0" if _bget("on", "1") == "1" else "1")
        elif data == "bk:unlink":
            _bset("chat", "")
            _bset("title", "")
        elif data.startswith("bk:h:") and data[5:].isdigit() and int(data[5:]) in BACKUP_HOURS:
            _bset("hours", int(data[5:]))
        elif data == "bk:run":
            if BACKUP_RUNNING:
                return await c.answer("Zaxira olinmoqda, biroz kuting", show_alert=True)

            async def go():
                try:
                    await backup_run("qo'lda")
                except BackupError:
                    pass
            asyncio.create_task(go())
            await asyncio.sleep(0.05)
        await safe_edit(c, backup_text(), backup_kb())
        return await c.answer("Zaxira olinmoqda — tayyor bo'lgach kanalga tushadi" if data == "bk:run" else None)
    ses = RESTORE_SESSIONS.get(ADMIN_ID)
    if data == "bk:ready":
        if not ses or not ses["sets"]:
            return await c.answer("Tiklash boshlanmagan yoki fayl kelmadi. /tiklash yozing.", show_alert=True)
        await c.answer("Tekshirilmoqda…")
        return await _bk_try_prepare(c.message, ses, ses["sets"][ses.get("last") or list(ses["sets"])[-1]])
    if data == "bk:cancel":
        if ses:
            shutil.rmtree(ses["dir"], ignore_errors=True)
        RESTORE_SESSIONS.clear()
        return await c.answer("Bekor qilindi")
    if data == "bk:restore":
        if not ses or not ses.get("ready"):
            return await c.answer("Zaxira tayyor emas. /tiklash dan boshlang.", show_alert=True)
        await c.answer("Tiklanmoqda…")
        try:
            shutil.copyfile(ses["ready"], str(RESTORE_PENDING) + ".tmp")
            os.replace(str(RESTORE_PENDING) + ".tmp", RESTORE_PENDING)
        except Exception as e:
            return await c.message.answer(f"❌ Tiklab bo'lmadi: {esc(str(e))}")
        shutil.rmtree(ses["dir"], ignore_errors=True)
        RESTORE_SESSIONS.clear()
        await c.message.answer("✅ Zaxira qabul qilindi. Bot qayta ishga tushib, bazani tiklaydi — 1–2 daqiqadan keyin tekshiring.")
        log.warning("Tiklash tayyor — server qayta ishga tushirilmoqda")
        await asyncio.sleep(1.5)
        os._exit(1)  # Railway (ON_FAILURE) qayta ishga tushiradi; ishga tushganda baza almashtiriladi


dp.include_router(bk)  # zaxira buyruqlari — admin routeridan oldin
dp.include_router(admin)


@dp.callback_query(F.data.startswith("wd:"), F.from_user.id != ADMIN_ID)
async def wd_not_admin(c: CallbackQuery):
    """Ariza kanalidagi tugmalarni faqat admin bosa oladi."""
    await c.answer("Faqat admin", show_alert=True)


# ----------------------------------------------------------------- Web API (Mini App uchun)
def validate_init_data(init_data: str):
    """Telegram WebApp initData imzosini tekshiradi."""
    if not init_data:
        return None
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = data.pop("hash", None)
        if not recv_hash:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash):
            return None
        if time.time() - int(data.get("auth_date", "0")) > 3 * 86400:
            return None
        return json.loads(data["user"])
    except Exception:
        return None


def jerr(msg: str, status: int = 400):
    return web.json_response({"ok": False, "error": msg}, status=status)


def public_cfg() -> dict:
    return {"reward": get_setting("reward"), "ref_reward": get_setting("ref_reward"),
            "min_withdraw": get_setting("min_withdraw"),
            "need_friends": get_setting("need_friends"),
            "bot_username": BOT_USERNAME, "app_short": APP_SHORT}


async def read(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    tg_user = validate_init_data(data.get("initData", ""))
    if tg_user is None and DEV_MODE:
        tg_user = {"id": 1, "first_name": "Dev"}
    if not tg_user:
        return data, None
    name = f"{tg_user.get('first_name', '')} {tg_user.get('last_name', '')}".strip()
    return data, upsert_user(int(tg_user["id"]), tg_user.get("username"), name)


async def h_index(request):
    return web.FileResponse(WEBAPP_DIR / "index.html",
                            headers={"Cache-Control": "no-cache"})


async def h_config(request):
    return web.json_response({"ok": True, **public_cfg()})


async def h_me(request):
    _, u = await read(request)
    if not u:
        return jerr("auth", 401)
    wds = [{"card": r["card"][-4:], "amount": r["amount"], "status": r["status"]}
           for r in db.execute("SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 10", (u["id"],))]
    wds.reverse()
    gate = [gate_item(c) for c in await compute_gate(u["id"])]
    return web.json_response({"ok": True, "balance": u["balance"], "friends": u["friends"],
                              "withdrawals": wds, "gate": gate, "level": u["level"],
                              **public_cfg(), **friend_stats(u["id"])})


async def h_subcheck(request):
    _, u = await read(request)
    if not u:
        return jerr("auth", 401)
    gate = await compute_gate(u["id"], verify=True)
    return web.json_response({"ok": True, "gate": [gate_item(c) for c in gate]})


async def h_level(request):
    data, u = await read(request)
    if not u:
        return jerr("auth", 401)
    try:
        arrows = max(1, min(int(data.get("arrows", 0)), 300))
    except (TypeError, ValueError):
        return jerr("arrows")
    token = secrets.token_urlsafe(12)
    db.execute("UPDATE users SET lv_token=?, lv_left=?, lv_ts=0 WHERE id=?", (token, arrows, u["id"]))
    db.commit()
    return web.json_response({"ok": True, "token": token})


async def h_levelup(request):
    """Bosqich tugaganda: keyingi bosqichga o'tishni saqlaydi (har bir bosqich tokeni bilan faqat bir marta)."""
    data, u = await read(request)
    if not u:
        return jerr("auth", 401)
    if not u["lv_token"] or data.get("token") != u["lv_token"]:
        return jerr("level")
    cur = db.execute("UPDATE users SET level=level+1, lv_token=NULL WHERE id=? AND lv_token=?",
                     (u["id"], u["lv_token"]))
    db.commit()
    if cur.rowcount == 0:
        return jerr("level")
    return web.json_response({"ok": True, "level": get_user(u["id"])["level"]})


async def h_solve(request):
    data, u = await read(request)
    if not u:
        return jerr("auth", 401)
    if not u["lv_token"] or data.get("token") != u["lv_token"] or u["lv_left"] <= 0:
        return jerr("level")
    now = time.time()
    if now - u["lv_ts"] < 0.12:
        return jerr("tez")
    db.execute("UPDATE users SET balance=balance+?, solved=solved+1, lv_left=lv_left-1, lv_ts=? WHERE id=?",
               (get_setting("reward"), now, u["id"]))
    db.commit()
    return web.json_response({"ok": True, "balance": get_user(u["id"])["balance"]})


async def h_referral(request):
    data, u = await read(request)
    if not u:
        return jerr("auth", 401)
    inviter = str(data.get("inviter", ""))
    if inviter.isdigit() and try_referral(u["id"], int(inviter)):
        asyncio.create_task(notify_referral(int(inviter), u["name"] or "Do'st"))
    return web.json_response({"ok": True})


async def h_withdraw(request):
    data, u = await read(request)
    if not u:
        return jerr("auth", 401)
    unmet = await compute_gate(u["id"])
    if unmet:
        return web.json_response({"ok": False, "error": "Avval majburiy obunadan o'ting",
                                  "gate": [gate_item(c) for c in unmet]}, status=403)
    st = friend_stats(u["id"])
    need = st["need_friends"]
    if need > 0 and st["friends_free"] < need:
        return web.json_response({"ok": False, **st, "error":
                                  f"Pulni chiqarish uchun yana {need - st['friends_free']} ta faol do'st kerak"},
                                 status=403)
    card = "".join(ch for ch in str(data.get("card", "")) if ch.isdigit())
    try:
        amount = int(data.get("amount", 0))
    except (TypeError, ValueError):
        return jerr("Summa noto'g'ri")
    if len(card) != 16 or not luhn_ok(card):
        return jerr("Karta raqami noto'g'ri")
    min_wd = get_setting("min_withdraw")
    if amount < min_wd:
        return jerr(f"Minimal chiqarish {fmt(min_wd)} so'm")
    cur = db.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", (amount, u["id"], amount))
    if cur.rowcount == 0:
        db.commit()
        return jerr("Balansda mablag' yetarli emas")
    cur = db.execute("INSERT INTO withdrawals(user_id,card,amount,created,used) VALUES(?,?,?,?,?)",
                     (u["id"], card, amount, int(time.time()), need))
    db.execute("UPDATE users SET friends_used=friends_used+? WHERE id=?", (need, u["id"]))
    db.commit()
    row = db.execute("SELECT * FROM withdrawals WHERE id=?", (cur.lastrowid,)).fetchone()
    text = "🔔 Yangi so'rov!\n\n" + wd_text(row)
    dest = get_setting("wd_chat") or ADMIN_ID          # kanal ulangan bo'lsa kanalga, aks holda adminga
    sent = False
    if dest:
        try:
            await bot.send_message(dest, text, reply_markup=wd_kb(row["id"]))
            sent = True
        except Exception as e:
            log.warning("arizani kanalga yuborib bo'lmadi: %s", e)
    if not sent and ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, text, reply_markup=wd_kb(row["id"]))
        except Exception as e:
            log.warning("adminga yuborib bo'lmadi: %s", e)
    return web.json_response({"ok": True, "balance": get_user(u["id"])["balance"]})


# ================================================================ UMUMIY YUBORISH NAVBATI
# Reklama va eslatma hech qachon bir vaqtda yuborilmaydi (Telegram chegarasi ~30 xabar/soniya) — biri tugaguncha ikkinchisi kutadi.
SEND_LOCK = asyncio.Lock()
SEND_GAP = max(0.04, int(os.getenv("SEND_GAP_MS", "50") or 50) / 1000)   # ~20 xabar/soniya
SEND_CONC = max(1, int(os.getenv("SEND_CONCURRENCY", "40") or 40))
TZ = 5 * 3600  # O'zbekiston vaqti


def sget(key: str, default: str = "") -> str:
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def sset(key: str, value) -> None:
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    db.commit()


def local_now():
    t = time.gmtime(time.time() + TZ)
    return time.strftime("%Y-%m-%d", t), time.strftime("%H:%M", t), t.tm_hour * 60 + t.tm_min


async def paced_send(uids, send_one, progress=None):
    """uids ro'yxatiga parallel, lekin soniyasiga ~20 tadan oshmaydigan tezlikda yuboradi.
    send_one(uid) -> "sent" | "blocked" | "failed" | "skip". progress(stats) har ~3 soniyada chaqiriladi."""
    st = {"sent": 0, "blocked": 0, "failed": 0, "skipped": 0}
    sem = asyncio.Semaphore(SEND_CONC)
    pending = set()
    next_at = time.monotonic()
    last = time.monotonic()

    async def worker(uid):
        try:
            r = await send_one(uid)
        except Exception as e:  # noqa
            log.warning("yuborish %s: %s", uid, e)
            r = "failed"
        finally:
            sem.release()
        st[{"sent": "sent", "blocked": "blocked", "skip": "skipped"}.get(r, "failed")] += 1

    for uid in uids:
        wait = next_at - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        next_at = max(next_at, time.monotonic()) + SEND_GAP
        await sem.acquire()
        t = asyncio.create_task(worker(uid))
        pending.add(t)
        t.add_done_callback(pending.discard)
        if progress and time.monotonic() - last > 3:
            progress(st)
            last = time.monotonic()
    if pending:
        await asyncio.gather(*list(pending), return_exceptions=True)
    return st


async def tg_call(fn, *a, **k) -> str:
    """Bitta Telegram so'rovi: RetryAfter'da kutadi, bloklaganni aniqlaydi."""
    for attempt in range(4):
        try:
            await fn(*a, **k)
            return "sent"
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError:
            return "blocked"
        except TelegramBadRequest as e:
            s = str(e).lower()
            if "chat not found" in s or "user is deactivated" in s or "bot was blocked" in s:
                return "blocked"
            raise
    return "failed"


# ================================================================ YECHIB OLISH BILDIRISHNOMASI (eslatma)
# Admin belgilagan vaqtlarda (O'zbekiston vaqti) har bir obunachiga:
#   «💰 Balansingizda N so'm bor! Iltimos, pulingizni yechib oling» — «💳 Yechib olish» tugmasi bilan (ilovaning Hisobim oynasi).
# Balansi 0 bo'lganga admin yozgan bonus avtomatik beriladi (har kimga bir marta) va xabarda yangi balansi aytiladi.
# Bonus olib bo'lgan va balansi yana 0 bo'lganlarga xabar bormaydi.
# Tugma rangi navbat bilan: kunning 1-eslatmasi ko'k, 2-si qizil, 3-si yashil, keyin yana ko'k…
RM_PRESETS = {"3": ["10:00", "15:00", "20:00"], "5": ["09:00", "12:00", "15:00", "18:00", "21:00"]}
RM_STYLES = ["primary", "danger", "success"]
RM_LATE_MIN = 60
RM_STATE = {"running": False}
_style_ok = True


def rm_times() -> list:
    out = set()
    for x in sget("rm_times", "10:00,15:00,20:00").split(","):
        x = x.strip()
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", x):
            out.add(x)
    return sorted(out)


def rm_bonus() -> int:
    try:
        return max(0, int(sget("rm_bonus", "0") or 0))
    except ValueError:
        return 0


def rm_style(slot: str) -> str:
    ts = rm_times()
    return RM_STYLES[(ts.index(slot) if slot in ts else 0) % len(RM_STYLES)]


def rm_text(balance: int) -> str:
    return (f"💰 <b>Balansingizda {fmt(balance)} so'm bor!</b>\n\n"
            "Iltimos, pulingizni yechib oling. Buning uchun pastdagi tugmani bosing 👇")


def rm_kb(style=None) -> InlineKeyboardMarkup:
    app = WebAppInfo(url=f"{WEBAPP_URL}/#wallet")
    if style and _style_ok:
        try:
            return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Yechib olish", web_app=app, style=style)]])
        except Exception:  # aiogram eski versiyasi bo'lsa
            pass
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Yechib olish", web_app=app)]])


async def rm_send(uid: int, text: str, style) -> str:
    global _style_ok
    for _ in range(2):
        try:
            return await tg_call(bot.send_message, uid, text, reply_markup=rm_kb(style))
        except TelegramBadRequest as e:
            if style and _style_ok and "style" in str(e).lower():  # rangli tugma qabul qilinmadi — oddiy tugma bilan qayta
                _style_ok = False
                continue
            log.info("eslatma %s: %s", uid, e)
            return "failed"
        except Exception as e:  # noqa
            log.info("eslatma %s: %s", uid, e)
            return "failed"
    return "failed"


RM_COLS = ["total", "sent", "blocked", "failed", "skipped", "bonus_users", "bonus_sum", "late", "started", "done"]


def rm_save_stat(day: str, slot: str, st: dict):
    db.execute("INSERT INTO remind_slots(day,slot," + ",".join(RM_COLS) + ") VALUES(?,?," + ",".join("?" * len(RM_COLS)) + ") "
               "ON CONFLICT(day,slot) DO UPDATE SET " + ",".join(f"{c}=excluded.{c}" for c in RM_COLS),
               (day, slot, *[int(st.get(c) or 0) for c in RM_COLS]))
    db.commit()


async def rm_run(slot: str):
    if RM_STATE["running"] or not WEBAPP_URL:
        return None
    RM_STATE["running"] = True
    try:
        async with SEND_LOCK:  # reklama ketayotgan bo'lsa — tugashini kutadi
            day = local_now()[0]
            bonus = rm_bonus()
            style = rm_style(slot)
            uids = [r[0] for r in db.execute("SELECT id FROM users WHERE blocked=0 ORDER BY id")]
            st = {"total": len(uids), "bonus_users": 0, "bonus_sum": 0, "late": 0, "started": int(time.time()), "done": 0}
            rm_save_stat(day, slot, st)

            async def one_(uid):
                u = db.execute("SELECT balance, blocked, remind_bonus_given FROM users WHERE id=?", (uid,)).fetchone()
                if not u or u["blocked"]:
                    return "skip"
                bal, give = int(u["balance"] or 0), 0
                if bal <= 0:
                    if bonus <= 0 or u["remind_bonus_given"]:
                        return "skip"
                    give = bonus
                r = await rm_send(uid, rm_text(bal + give), style)
                if r == "sent" and give:  # bonus faqat xabar yetib borganda va faqat bir marta
                    cur = db.execute("UPDATE users SET balance=balance+?, remind_bonus_given=? WHERE id=? AND balance<=0 "
                                     "AND remind_bonus_given IS NULL", (give, int(time.time()), uid))
                    db.commit()
                    if cur.rowcount:
                        st["bonus_users"] += 1
                        st["bonus_sum"] += give
                elif r == "blocked":
                    db.execute("UPDATE users SET blocked=1 WHERE id=?", (uid,))
                    db.commit()
                return r

            res = await paced_send(uids, one_, lambda p: rm_save_stat(day, slot, {**st, **p}))
            st.update(res, done=int(time.time()))
            rm_save_stat(day, slot, st)
            log.info("[eslatma] %s: %s yuborildi, %s bloklagan, bonus %s ta", slot, st["sent"], st["blocked"], st["bonus_users"])
            return st
    finally:
        RM_STATE["running"] = False


async def rm_tick():
    if sget("rm_on", "0") != "1" or RM_STATE["running"]:
        return
    day, hm, now_min = local_now()
    past = [t for t in rm_times() if t <= hm]
    if not past:
        return
    slot = past[-1]
    mark = f"{day} {slot}"
    if sget("rm_last", "") >= mark:
        return
    sset("rm_last", mark)  # avval belgilanadi — server qayta ishga tushsa takrorlanmaydi
    if now_min - (int(slot[:2]) * 60 + int(slot[3:])) > RM_LATE_MIN and not BC_STATE.get("done_recent"):
        rm_save_stat(day, slot, {"late": 1})
        return
    await rm_run(slot)


async def rm_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await rm_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[eslatma] xato")
        await asyncio.sleep(30)


def rm_view() -> dict:
    day, hm, _ = local_now()
    planned = rm_times() if sget("rm_on", "0") == "1" else []
    rows = {r["slot"]: dict(r) for r in db.execute("SELECT * FROM remind_slots WHERE day=?", (day,))}
    slots = []
    order = sorted(set(planned) | set(rows))
    for i, t in enumerate(order):
        r = rows.get(t)
        if r and r["late"]:
            state = "late"
        elif r and r["done"]:
            state = "done"
        elif r:
            state = "sending"
        elif t <= hm:
            state = "missed"
        else:
            state = "wait"
        wd = 0
        if r and r["started"]:  # shu eslatmadan keyin (keyingisigacha) pul yechishga so'rov yuborganlar
            nxt = min([rows[x]["started"] for x in order[i + 1:] if x in rows and rows[x]["started"]] or [int(time.time()) + 1])
            wd = one("SELECT COUNT(DISTINCT user_id) FROM withdrawals WHERE created>=? AND created<?", r["started"], nxt)
        slots.append({"time": t, "state": state, "planned": t in planned, "withdrew": wd, "style": rm_style(t), **(r or {})})
    return {"on": sget("rm_on", "0") == "1", "times": rm_times(), "bonus": rm_bonus(), "presets": RM_PRESETS,
            "running": RM_STATE["running"], "slots": slots, "per_sec": round(1 / SEND_GAP),
            "audience": one("SELECT COUNT(*) FROM users WHERE blocked=0"),
            "zero_left": one("SELECT COUNT(*) FROM users WHERE blocked=0 AND balance<=0 AND remind_bonus_given IS NULL"),
            "bonus_total": one("SELECT COUNT(*) FROM users WHERE remind_bonus_given IS NOT NULL")}


def rm_save(b: dict):
    raw = b.get("times") or []
    if isinstance(raw, str):
        raw = re.split(r"[,\s;]+", raw)
    ts = set()
    for x in raw:
        x = str(x or "").strip()
        if not x:
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", x)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ValueError(f"Vaqt noto'g'ri: {x}")
        ts.add(f"{int(m.group(1)):02d}:{m.group(2)}")
    ts = sorted(ts)
    if len(ts) > 8:
        raise ValueError("Kuniga ko'pi bilan 8 ta vaqt")
    try:
        bonus = int(b.get("bonus") or 0)
    except (TypeError, ValueError):
        bonus = -1
    if not 0 <= bonus <= 100_000_000:
        raise ValueError("Bonus: 0 dan 100 000 000 gacha son")
    on = bool(b.get("on"))
    if on and not ts:
        raise ValueError("Kamida bitta vaqt kiriting yoki eslatmani o'chiring")
    if on and sget("rm_on", "0") != "1":  # yoqilgan zahoti o'tib ketgan vaqt uchun darhol yubormaslik
        day, hm, _ = local_now()
        past = [x for x in ts if x <= hm]
        if past:
            sset("rm_last", f"{day} {past[-1]}")
    sset("rm_on", "1" if on else "0")
    sset("rm_times", ",".join(ts))
    sset("rm_bonus", bonus)


# ================================================================ REKLAMA (tez, parallel)
BC_STATE = {"running": False}


async def run_broadcast(src_chat: int, src_msg: int, with_button: bool):
    """Reklama: admin xabari nusxalanadi. ~20 xabar/soniya (250 000 ga ~3.5 soat). Eslatma bilan bir vaqtda ketmaydi."""
    if BC_STATE.get("running"):
        try:
            await bot.send_message(src_chat, "⏳ Oldingi reklama hali yuborilmoqda. Tugagach qayta yuboring.")
        except Exception:
            pass
        return
    BC_STATE.clear()
    BC_STATE.update(running=True, waiting=SEND_LOCK.locked(), total=0, sent=0, blocked=0, failed=0, started=int(time.time()), done=0)
    try:
        async with SEND_LOCK:
            BC_STATE["waiting"] = False
            ids = [r[0] for r in db.execute("SELECT id FROM users WHERE blocked=0")]
            BC_STATE["total"] = len(ids)
            kb = play_kb() if with_button else None

            async def one_(uid):
                r = await tg_call(bot.copy_message, uid, src_chat, src_msg, reply_markup=kb)
                if r == "blocked":
                    db.execute("UPDATE users SET blocked=1 WHERE id=?", (uid,))
                    db.commit()
                return r

            res = await paced_send(ids, one_, lambda p: BC_STATE.update(p))
            BC_STATE.update(res, done=int(time.time()))
        await bot.send_message(src_chat, f"📢 Reklama yuborildi.\n✅ Yetkazildi: <b>{fmt(BC_STATE['sent'])}</b>\n"
                                         f"❌ Xato/bloklagan: <b>{fmt(BC_STATE['blocked'] + BC_STATE['failed'])}</b>")
    except Exception as e:  # noqa
        log.exception("reklama xatosi")
        BC_STATE["error"] = str(e)
    finally:
        BC_STATE["running"] = False
        BC_STATE["done_recent"] = True  # kutib qolgan eslatma «kechikdi» deb tashlanmasin

        async def _clear():
            await asyncio.sleep(RM_LATE_MIN * 60)
            BC_STATE.pop("done_recent", None)
        asyncio.create_task(_clear())


# ================================================================ WEB ADMIN PANEL (/admin)
# Bot ichida ochiladi: /admin → «🖥 Web admin panel». Telegram initData orqali faqat ADMIN_ID kira oladi.
def _adm_user(data: dict):
    u = validate_init_data(str(data.get("initData", "")))
    if u is None and DEV_MODE:
        u = {"id": ADMIN_ID}
    return u if u and int(u.get("id", 0)) == ADMIN_ID and ADMIN_ID else None


def _day_of(ts: int) -> str:
    return time.strftime("%d.%m", time.gmtime(ts + TZ))


def adm_stats() -> dict:
    now = int(time.time())
    day0 = (now + TZ) // 86400 * 86400 - TZ  # bugun 00:00 (Toshkent)
    t = {
        "users": one("SELECT COUNT(*) FROM users"),
        "today": one("SELECT COUNT(*) FROM users WHERE created>=?", day0),
        "active_day": one("SELECT COUNT(*) FROM users WHERE last_seen>?", now - 86400),
        "active_week": one("SELECT COUNT(*) FROM users WHERE last_seen>?", now - 7 * 86400),
        "blocked": one("SELECT COUNT(*) FROM users WHERE blocked=1"),
        "solved": one("SELECT COALESCE(SUM(solved),0) FROM users"),
        "refs": one("SELECT COALESCE(SUM(friends),0) FROM users"),
        "balance": one("SELECT COALESCE(SUM(balance),0) FROM users"),
        "pending_n": one("SELECT COUNT(*) FROM withdrawals WHERE status='pending'"),
        "pending_sum": one("SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status='pending'"),
        "paid_n": one("SELECT COUNT(*) FROM withdrawals WHERE status='paid'"),
        "paid_sum": one("SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status='paid'"),
    }
    first = day0 - 13 * 86400
    nu = {r[0]: r[1] for r in db.execute("SELECT (created+?)/86400, COUNT(*) FROM users WHERE created>=? GROUP BY 1", (TZ, first))}
    days = [(first + i * 86400 + TZ) // 86400 for i in range(14)]
    chart = [{"d": _day_of(d * 86400 - TZ + 3600), "n": nu.get(d, 0)} for d in days]
    buckets = []
    for label, lo, hi in (("0", None, 0), ("1 – 99 999", 1, 99_999), ("100 ming – 299 999", 100_000, 299_999),
                          ("300 ming – 999 999", 300_000, 999_999), ("1 mln va ko'p", 1_000_000, None)):
        cond, args = [], []
        if lo is not None:
            cond.append("balance>=?"); args.append(lo)
        if hi is not None:
            cond.append("balance<=?"); args.append(hi)
        buckets.append({"label": label, "n": one("SELECT COUNT(*) FROM users WHERE " + " AND ".join(cond), *args)})
    top = [dict(r) for r in db.execute("SELECT id, name, username, friends FROM users WHERE friends>0 ORDER BY friends DESC LIMIT 10")]
    return {"t": t, "chart": chart, "buckets": buckets, "top": top, "remind": rm_view()}


def _wd_row(r) -> dict:
    u = get_user(r["user_id"])
    st = friend_stats(r["user_id"])
    return {"id": r["id"], "user_id": r["user_id"], "name": (u["name"] if u else "") or "", "username": (u["username"] if u else "") or "",
            "card": r["card"], "amount": r["amount"], "status": r["status"], "created": r["created"],
            "friends": st["friends_total"], "active": st["friends_active"], "balance": u["balance"] if u else 0}


async def _wd_decide(wid: int, ok_: bool) -> dict:
    r = db.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
    if not r:
        raise ValueError("So'rov topilmadi")
    new_status = "paid" if ok_ else "rejected"
    cur = db.execute("UPDATE withdrawals SET status=? WHERE id=? AND status='pending'", (new_status, wid))
    if cur.rowcount == 0:
        db.commit()
        raise ValueError("Bu so'rov allaqachon hal qilingan")
    if new_status == "rejected":  # pul ham, do'stlar ham qaytariladi
        db.execute("UPDATE users SET balance=balance+?, friends_used=MAX(0, friends_used-?) WHERE id=?",
                   (r["amount"], r["used"], r["user_id"]))
    db.commit()
    try:
        if new_status == "paid":
            await bot.send_message(r["user_id"], f"✅ So'rovingiz bajarildi: <b>{fmt(r['amount'])} so'm</b> kartangizga o'tkazildi.")
        else:
            await bot.send_message(r["user_id"], f"❌ <b>{fmt(r['amount'])} so'm</b> chiqarish so'rovi rad etildi. Mablag' balansingizga qaytarildi.")
    except Exception:
        pass
    return _wd_row(db.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone())


async def _resolve_chat(target: str):
    target = (target or "").strip()
    if not target:
        raise ValueError("Kanal @username yoki ID (-100…) kiriting")
    if target.lstrip("-").isdigit():
        target = int(target)
    try:
        chat = await bot.get_chat(target)
        me = await bot.get_chat_member(chat.id, bot.id)
    except Exception:
        raise ValueError("Kanal topilmadi yoki bot kanalda yo'q. Botni kanalga admin qiling")
    if me.status != "administrator":
        raise ValueError("Bot bu kanalda admin emas. Admin qilib, qayta urinib ko'ring")
    return chat


def _subs() -> list:
    out = []
    for ch in db.execute("SELECT * FROM channels ORDER BY id").fetchall():
        d = dict(ch)
        d["passed"] = one("SELECT COUNT(*) FROM user_subs WHERE channel_id=?", ch["id"])
        d["requests"] = one("SELECT COUNT(*) FROM join_requests WHERE chat_id=?", ch["chat_id"]) if ch["kind"] == "request" else None
        out.append(d)
    return out


async def _wdch() -> dict:
    cid = get_setting("wd_chat")
    title = ""
    if cid:
        try:
            title = (await bot.get_chat(cid)).title or ""
        except Exception:
            title = str(cid)
    return {"chat_id": cid, "title": title, "need_friends": get_setting("need_friends")}


def _bk_view() -> dict:
    last, chat, on = _bk_last(), _bget("chat"), _bget("on", "1") == "1"
    nxt = 0
    if chat and on:
        nxt = int(last["at"]) + _bk_hours() * 3600 if last and last.get("at") else int(time.time())
    return {"chat_id": chat, "title": _bget("title"), "on": on, "hours": _bk_hours(), "hours_list": BACKUP_HOURS,
            "last": last, "next": nxt, "running": BACKUP_RUNNING}


async def h_admin_page(request):
    return web.FileResponse(WEBAPP_DIR / "admin.html", headers={"Cache-Control": "no-cache"})


async def h_admin_api(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not _adm_user(data):
        return jerr("Ruxsat yo'q. Panelni botdagi /admin → «Web admin panel» tugmasi orqali oching.", 403)
    a = str(data.get("action", ""))
    try:
        if a == "stats":
            return web.json_response({"ok": True, **adm_stats()})
        if a == "wd_list":
            status = data.get("status", "pending")
            q, args = "SELECT * FROM withdrawals", []
            if status in ("pending", "paid", "rejected"):
                q += " WHERE status=?"; args.append(status)
            q += " ORDER BY id " + ("ASC" if status == "pending" else "DESC") + " LIMIT 50"
            return web.json_response({"ok": True, "items": [_wd_row(r) for r in db.execute(q, args)],
                                      "pending": one("SELECT COUNT(*) FROM withdrawals WHERE status='pending'")})
        if a == "wd_decide":
            return web.json_response({"ok": True, "item": await _wd_decide(int(data.get("id", 0)), bool(data.get("ok")))})
        if a == "users":
            s = str(data.get("q", "")).strip().lstrip("@")
            cols = "id, name, username, balance, friends, solved, level, created, last_seen, blocked"
            if s:
                rows = db.execute(f"SELECT {cols} FROM users WHERE CAST(id AS TEXT)=? OR username LIKE ? OR name LIKE ? ORDER BY last_seen DESC LIMIT 50",
                                  (s, f"%{s}%", f"%{s}%"))
            else:
                rows = db.execute(f"SELECT {cols} FROM users ORDER BY created DESC LIMIT 50")
            return web.json_response({"ok": True, "items": [dict(r) for r in rows], "total": one("SELECT COUNT(*) FROM users")})
        if a == "user_balance":
            uid, bal = int(data.get("id", 0)), int(data.get("balance", -1))
            if bal < 0 or bal > 1_000_000_000 or not get_user(uid):
                raise ValueError("Qiymat noto'g'ri")
            db.execute("UPDATE users SET balance=? WHERE id=?", (bal, uid))
            db.commit()
            return web.json_response({"ok": True})
        if a == "settings":
            return web.json_response({"ok": True, "s": {k: get_setting(k) for k in ("reward", "ref_reward", "min_withdraw", "need_friends")}})
        if a == "settings_save":
            for k, (lo, hi) in {"reward": (0, 10**7), "ref_reward": (0, 10**8), "min_withdraw": (1, 10**9), "need_friends": (0, 1000)}.items():
                if k in data:
                    v = int(data[k])
                    if not lo <= v <= hi:
                        raise ValueError(f"{k}: {lo} dan {hi} gacha")
                    set_setting(k, v)
            return web.json_response({"ok": True})
        if a == "subs":
            return web.json_response({"ok": True, "items": _subs()})
        if a == "sub_add_plain":
            link, title = norm_link(data.get("link")), str(data.get("title", "")).strip()
            if not link:
                raise ValueError("Havola noto'g'ri. https://t.me/... ko'rinishida yozing")
            if not 1 <= len(title) <= 40:
                raise ValueError("Nom 1-40 belgidan iborat bo'lsin")
            add_channel("plain", title, link)
            return web.json_response({"ok": True, "items": _subs()})
        if a == "sub_add_request":
            chat = await _resolve_chat(str(data.get("chat", "")))
            raw = str(data.get("link", "")).strip()
            if not raw or raw.lower() in ("avto", "auto"):
                try:
                    link = (await bot.create_chat_invite_link(chat.id, name="MiniApp", creates_join_request=True)).invite_link
                except Exception:
                    raise ValueError("Havola yaratib bo'lmadi. Botda «Foydalanuvchilarni taklif qilish» huquqi bormi?")
            else:
                link = norm_link(raw)
                if not link:
                    raise ValueError("Havola noto'g'ri (https://t.me/+…) yoki bo'sh qoldiring — bot o'zi yaratadi")
            title = (str(data.get("title", "")).strip() or chat.title or str(chat.id))[:40]
            add_channel("request", title, link, chat.id)
            return web.json_response({"ok": True, "items": _subs()})
        if a == "sub_del":
            cid = int(data.get("id", 0))
            db.execute("DELETE FROM channels WHERE id=?", (cid,))
            db.execute("DELETE FROM user_subs WHERE channel_id=?", (cid,))
            db.commit()
            return web.json_response({"ok": True, "items": _subs()})
        if a == "sub_auto":
            db.execute("UPDATE channels SET auto_approve=1-auto_approve WHERE id=?", (int(data.get("id", 0)),))
            db.commit()
            return web.json_response({"ok": True, "items": _subs()})
        if a == "wdch":
            return web.json_response({"ok": True, **await _wdch()})
        if a == "wdch_set":
            chat = await _resolve_chat(str(data.get("chat", "")))
            try:
                await bot.send_message(chat.id, "✅ Yechib olish arizalari shu kanalga tushadi.")
            except Exception:
                raise ValueError("Kanalga xabar yuborib bo'lmadi. Botda xabar yuborish huquqi bormi?")
            set_setting("wd_chat", chat.id)
            return web.json_response({"ok": True, **await _wdch()})
        if a == "wdch_off":
            set_setting("wd_chat", 0)
            return web.json_response({"ok": True, **await _wdch()})
        if a == "remind":
            return web.json_response({"ok": True, **rm_view()})
        if a == "remind_save":
            rm_save(data)
            return web.json_response({"ok": True, **rm_view()})
        if a == "remind_test":
            if not WEBAPP_URL:
                raise ValueError("WEBAPP_URL sozlanmagan")
            u = get_user(ADMIN_ID)
            bal = int(u["balance"]) if u else 0
            shown = bal if bal > 0 else bal + rm_bonus()
            note = "\n\n<i>🧪 Sinov xabari" + ("" if bal > 0 else f" — balansingiz 0, obunachiga bonus ({fmt(rm_bonus())} so'm) qo'shilgan balans ko'rsatiladi") + ".</i>"
            if await rm_send(ADMIN_ID, rm_text(shown) + note, RM_STYLES[0]) != "sent":
                raise ValueError("Sinov xabari yuborilmadi. Botga /start bosganingizni tekshiring")
            return web.json_response({"ok": True})
        if a == "bc_state":
            return web.json_response({"ok": True, "bc": {k: v for k, v in BC_STATE.items() if k != "done_recent"},
                                      "audience": one("SELECT COUNT(*) FROM users WHERE blocked=0"), "per_sec": round(1 / SEND_GAP)})
        if a == "backup":
            return web.json_response({"ok": True, **_bk_view()})
        if a == "backup_save":
            if "hours" in data:
                if int(data["hours"]) not in BACKUP_HOURS:
                    raise ValueError("Oraliq noto'g'ri")
                _bset("hours", int(data["hours"]))
            if "on" in data:
                _bset("on", "1" if data["on"] else "0")
            return web.json_response({"ok": True, **_bk_view()})
        if a == "backup_link":
            chat = str(data.get("chat", "")).strip()
            if not re.fullmatch(r"-?\d+", chat):
                raise ValueError("Kanal ID sini kiriting (masalan: -1001234567890)")
            await backup_link(chat)
            return web.json_response({"ok": True, **_bk_view()})
        if a == "backup_unlink":
            _bset("chat", "")
            _bset("title", "")
            return web.json_response({"ok": True, **_bk_view()})
        if a == "backup_run":
            if not _bget("chat"):
                raise ValueError("Zaxira kanali ulanmagan")
            if BACKUP_RUNNING:
                raise ValueError("Zaxira olinmoqda, biroz kuting")

            async def go():
                try:
                    await backup_run("qo'lda")
                except BackupError:
                    pass
            asyncio.create_task(go())
            await asyncio.sleep(0.05)
            return web.json_response({"ok": True, **_bk_view()})
        return jerr("Noma'lum amal")
    except (ValueError, BackupError) as e:
        return jerr(str(e))


async def h_admin_bc(request):
    """Reklama yuborish (matn + ixtiyoriy rasm/video/fayl). Avval adminga yuboriladi — keyin hammaga nusxalanadi."""
    form = await request.post()
    if not _adm_user({"initData": form.get("initData", "")}):
        return jerr("Ruxsat yo'q", 403)
    if BC_STATE.get("running"):
        return jerr("Oldingi reklama hali yuborilmoqda")
    text = str(form.get("text", "")).strip()
    with_button = str(form.get("button", "1")) == "1"
    f = form.get("file")
    if len(text) > (1024 if f is not None and hasattr(f, "file") else 4096):
        return jerr("Matn juda uzun (media bilan 1024, matn 4096 belgigacha)")
    try:
        if f is not None and hasattr(f, "file"):
            data = f.file.read()
            name = f.filename or "fayl"
            ct = (f.content_type or "").lower()
            inp = BufferedInputFile(data, filename=name)
            if ct.startswith("image/") and not name.lower().endswith(".gif"):
                msg = await bot.send_photo(ADMIN_ID, inp, caption=text or None)
            elif ct.startswith("video/"):
                msg = await bot.send_video(ADMIN_ID, inp, caption=text or None, supports_streaming=True)
            elif name.lower().endswith(".gif"):
                msg = await bot.send_animation(ADMIN_ID, inp, caption=text or None)
            else:
                msg = await bot.send_document(ADMIN_ID, inp, caption=text or None)
        elif text:
            msg = await bot.send_message(ADMIN_ID, text)
        else:
            return jerr("Matn yoki fayl kiriting")
    except TelegramBadRequest as e:
        return jerr(f"Telegram xabarni qabul qilmadi: {e}")
    await bot.send_message(ADMIN_ID, "👆 Shu reklama hammaga yuborilmoqda (web admin paneldan).", reply_to_message_id=msg.message_id)
    asyncio.create_task(run_broadcast(ADMIN_ID, msg.message_id, with_button))
    await asyncio.sleep(0.05)
    return web.json_response({"ok": True})


# ----------------------------------------------------------------- Ishga tushirish
async def _fix_menu_button(bot, url, chat_ids=()):
    """Pastki menyu tugmasi eski manzilda (masalan Railway) qolib ketgan bo'lsa — matni saqlanib,
    manzili shu serverniki bilan almashtiriladi. Tugma bo'lmasa yoki manzil to'g'ri bo'lsa — hech narsa qilinmaydi."""
    from urllib.parse import urlsplit, urlunsplit
    from aiogram.types import MenuButtonWebApp, WebAppInfo
    new = urlsplit((url or "").strip())
    if new.scheme != "https" or not new.netloc:
        return
    for chat_id in [None, *[c for c in chat_ids if c]]:
        try:
            cur = await bot.get_chat_menu_button(chat_id=chat_id)
            web = getattr(cur, "web_app", None)
            if getattr(cur, "type", "") != "web_app" or not web or urlsplit(web.url).netloc == new.netloc:
                continue
            old = urlsplit(web.url)
            p = old.path if new.path in ("", "/") else new.path
            fixed = urlunsplit((new.scheme, new.netloc, p or "/", old.query, old.fragment))
            await bot.set_chat_menu_button(chat_id=chat_id, menu_button=MenuButtonWebApp(text=cur.text, web_app=WebAppInfo(url=fixed)))
            print(f"[menu] menyu tugmasi yangilandi: {web.url} -> {fixed}", flush=True)
        except Exception as e:
            print(f"[menu] menyu tugmasini yangilab bo'lmadi: {e}", flush=True)


async def main():
    global BOT_USERNAME
    init_db()
    # Avval veb-server ochiladi (Render port ochilishini kutadi), keyin Telegram'ga ulaniladi.
    # Telegram bir lahza javob bermasa yoki token xato bo'lsa — dastur yiqilmaydi, qayta urinadi.
    runner = await start_web()
    for attempt in range(1, 10**9):
        try:
            me = await bot.get_me()
            break
        except Exception as e:
            hint = (" — Telegram bu tokenni tanimadi: @BotFather'dan hozirgi tokenni qayta nusxalab, Render → Environment → "
                    "BOT_TOKEN ga qo'ying" if "Unauthorized" in str(e) else "")
            log.error("Telegram'ga ulanib bo'lmadi (%s-urinish): %s%s", attempt, e, hint)
            await asyncio.sleep(min(60, 5 * attempt))
    BOT_USERNAME = me.username
    log.info("bot: @%s ishga tushdi", BOT_USERNAME)
    if not WEBAPP_URL.startswith("https://"):
        log.warning("WEBAPP_URL https:// bilan boshlanishi kerak (hozir: %r)", WEBAPP_URL)
    if not ADMIN_ID:
        log.warning("ADMIN_ID .env da yo'q: /admin ishlamaydi")

    try:
        await bot.set_my_commands([BotCommand(command="start", description="Boshlash")])
        if ADMIN_ID:
            await bot.set_my_commands(
                [BotCommand(command="start", description="Boshlash"),
                 BotCommand(command="admin", description="Admin panel"),
                 BotCommand(command="zaxira", description="Zaxira olish"),
                 BotCommand(command="tiklash", description="Zaxiradan tiklash")],
                scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    except Exception as e:
        log.warning("buyruqlar o'rnatilmadi: %s", e)

    await bot.delete_webhook(drop_pending_updates=True)
    backup_task = asyncio.create_task(backup_loop())  # har N soatda zaxira kanalga
    remind_task = asyncio.create_task(rm_loop())      # yechib olish bildirishnomasi
    try:
        await _fix_menu_button(bot, WEBAPP_URL, [ADMIN_ID])
        await dp.start_polling(bot)
    finally:
        backup_task.cancel()
        remind_task.cancel()
        await runner.cleanup()
        await bot.session.close()


async def start_web():
    app = web.Application(client_max_size=55 * 1024 * 1024)
    app.router.add_get("/", h_index)
    app.router.add_get("/admin", h_admin_page)        # web admin panel
    app.router.add_post("/admin/api", h_admin_api)
    app.router.add_post("/admin/bc", h_admin_bc)
    app.router.add_get("/config", h_config)
    for path, h in (("/me", h_me), ("/level", h_level), ("/solve", h_solve),
                    ("/referral", h_referral), ("/withdraw", h_withdraw),
                    ("/subcheck", h_subcheck), ("/levelup", h_levelup)):
        app.router.add_post(path, h)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    log.info("Server: http://%s:%s | baza: %s", HOST, PORT, DB_PATH)
    return runner


if __name__ == "__main__":
    asyncio.run(main())
