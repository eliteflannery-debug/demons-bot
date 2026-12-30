import os
import time
import json
import hmac
import hashlib
import asyncio
import random
from collections import defaultdict, deque
from urllib.parse import parse_qsl

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart

# ================= CONFIG =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_NEW_TOKEN_HERE")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://your-domain.com/webapp/")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", 8080))
DB_PATH = os.getenv("DB_PATH", "data.db")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML = os.path.join(BASE_DIR, "index.html")

CLICK_COOLDOWN = 0.09
AUTOCLICK_DURATION = 300          # 5 минут
AUTOCLICK_TICK = 0.5              # клик каждые 0.5 сек
AUTOCLICK_COST = 1000
AUTOCLICK_PER_CLICK_FACTOR = 0.5  # 0.5 монеты за клик (умножается на per_click)
BONUS_COOLDOWN = 300
MAX_OFFLINE = 8 * 3600
RATE_WINDOW = 1.0
RATE_MAX = 15

# Кривая улучшения клика: цена и прибавка
# level 0 -> per_click 1
# price(level) = 50 * (level+1) * 1.6^level  (округление)
def click_upgrade_price(level: int) -> int:
    return int(50 * (level + 1) * (1.6 ** level))

def click_upgrade_reward(level: int) -> int:
    # +1, +2, +3 ... но с ростом: +1 на каждом уровне, но за большие деньги
    # Сделаем: прибавка = 1 + level//5  (каждые 5 уровней +2)
    return 1 + (level // 5)

# =========================================

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ================= БД =================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid INTEGER PRIMARY KEY,
    coins REAL NOT NULL DEFAULT 0,
    per_click INTEGER NOT NULL DEFAULT 1,
    offline_rate REAL NOT NULL DEFAULT 0.05,
    autoclick_start REAL NOT NULL DEFAULT 0,
    autoclick_until REAL NOT NULL DEFAULT 0,
    autoclick_paid_until REAL NOT NULL DEFAULT 0,
    offline_paid_until REAL NOT NULL DEFAULT 0,
    last_bonus_claim REAL NOT NULL DEFAULT 0,
    last_click_ts REAL NOT NULL DEFAULT 0,
    last_active REAL NOT NULL DEFAULT 0,
    upgrade_per_click INTEGER NOT NULL DEFAULT 0,
    upgrade_autoclick INTEGER NOT NULL DEFAULT 0,
    upgrade_offline INTEGER NOT NULL DEFAULT 0,
    offline_pending REAL NOT NULL DEFAULT 0
);
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        # миграции для старых БД
        cur = await db.execute("PRAGMA table_info(users)")
        cols = {r[1] for r in await cur.fetchall()}
        if "offline_pending" not in cols:
            await db.execute("ALTER TABLE users ADD COLUMN offline_pending REAL NOT NULL DEFAULT 0")
        await db.commit()

async def ensure_user(uid: int, now: float):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """INSERT OR IGNORE INTO users
               (uid, last_active, offline_paid_until, offline_rate)
               VALUES (?, ?, ?, ?)""",
            (uid, now, now, 0.05),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE uid = ?", (uid,))
        row = await cur.fetchone()
        return dict(row)

# ================= ВАЛИДАЦИЯ =================
def validate_init_data(init_data: str):
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        auth_date = int(parsed.get("auth_date", 0))
        now = time.time()
        if auth_date > now + 300 or now - auth_date > 86400:
            return None
        return json.loads(parsed["user"])
    except Exception:
        return None

# ================= RATE LIMIT =================
_rate_buckets: dict[int, deque] = defaultdict(deque)

def check_rate(uid: int) -> bool:
    now = time.monotonic()
    q = _rate_buckets[uid]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_MAX:
        return False
    q.append(now)
    return True

def cleanup_rate_buckets():
    now = time.monotonic()
    for uid in list(_rate_buckets.keys()):
        q = _rate_buckets[uid]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if not q:
            del _rate_buckets[uid]

# ================= НАЧИСЛЕНИЕ =================
def accrue(u: dict, now: float) -> dict:
    coins = float(u["coins"])
    per_click = int(u["per_click"])
    offline_rate = float(u["offline_rate"])

    ac_start = float(u["autoclick_start"])
    ac_until = float(u["autoclick_until"])
    ac_paid = float(u["autoclick_paid_until"])
    off_paid = float(u["offline_paid_until"])
    last_active = float(u["last_active"])

    # 1) Автокликер: 1 клик каждые AUTOCLICK_TICK, доход = per_click * 0.5 за клик
    #    => скорость = (per_click * 0.5) / AUTOCLICK_TICK
    if ac_until > 0:
        from_ts = max(ac_paid, ac_start)
        to_ts = min(now, ac_until)
        if to_ts > from_ts:
            ticks = (to_ts - from_ts) / AUTOCLICK_TICK
            coins += ticks * (per_click * AUTOCLICK_PER_CLICK_FACTOR)
            ac_paid = to_ts

    # 2) Оффлайн: начисляется в offline_pending, а не сразу в coins
    offline_earned = 0.0
    if offline_rate > 0:
        from_ts = max(off_paid, last_active - MAX_OFFLINE)
        to_ts = now
        if to_ts > from_ts:
            overlap = 0.0
            if ac_until > 0 and ac_until > from_ts and ac_start < to_ts:
                overlap = max(0.0, min(to_ts, ac_until) - max(from_ts, ac_start))
            effective = (to_ts - from_ts) - overlap
            if effective > 0:
                offline_earned = offline_rate * effective
            off_paid = to_ts

    # 3) Сброс автокликера
    if ac_until > 0 and now >= ac_until:
        ac_start = 0.0
        ac_until = 0.0
        ac_paid = 0.0

    pending = float(u.get("offline_pending", 0.0)) + offline_earned

    return {
        "coins": coins,
        "per_click": per_click,
        "offline_rate": offline_rate,
        "autoclick_start": ac_start,
        "autoclick_until": ac_until,
        "autoclick_paid_until": ac_paid,
        "offline_paid_until": off_paid,
        "last_active": now,
        "offline_pending": pending,
    }

# ================= API =================
def auth_request(request: web.Request):
    init_data = request.headers.get("X-Init-Data", "")
    user = validate_init_data(init_data)
    if not user:
        return None, web.json_response({"error": "unauthorized"}, status=401)
    if not check_rate(user["id"]):
        return None, web.json_response({"error": "rate limited"}, status=429)
    return user, None

async def api_state(request):
    user, err = auth_request(request)
    if err: return err

    now = time.time()
    u = await ensure_user(user["id"], now)
    updated = accrue(u, now)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, autoclick_start=?, autoclick_until=?,
               autoclick_paid_until=?, offline_paid_until=?, last_active=?,
               offline_pending=?
               WHERE uid=?""",
            (updated["coins"], updated["autoclick_start"], updated["autoclick_until"],
             updated["autoclick_paid_until"], updated["offline_paid_until"],
             updated["last_active"], updated["offline_pending"], user["id"]),
        )
        await db.commit()

    bonus_ready = (now - float(u["last_bonus_claim"])) >= BONUS_COOLDOWN
    bonus_in = max(0, int(BONUS_COOLDOWN - (now - float(u["last_bonus_claim"]))))
    ac_active = updated["autoclick_until"] > now
    ac_left = max(0, int(updated["autoclick_until"] - now)) if ac_active else 0

    up_pc = int(u["upgrade_per_click"])
    next_click_price = click_upgrade_price(up_pc)
    next_click_reward = click_upgrade_reward(up_pc)

    return web.json_response({
        "coins": int(updated["coins"]),
        "per_click": updated["per_click"],
        "offline_rate": updated["offline_rate"],
        "autoclick_active": ac_active,
        "autoclick_left": ac_left,
        "bonus_ready": bonus_ready,
        "bonus_in": bonus_in,
        "offline_pending": int(updated["offline_pending"]),
        "upgrades": {
            "per_click": up_pc,
            "autoclick": int(u["upgrade_autoclick"]),
            "offline": int(u["upgrade_offline"]),
            "next_click_price": next_click_price,
            "next_click_reward": next_click_reward,
            "autoclick_cost": AUTOCLICK_COST,
        },
    })

async def api_click(request):
    user, err = auth_request(request)
    if err: return err

    now = time.time()
    u = await ensure_user(user["id"], now)

    if now - float(u["last_click_ts"]) < CLICK_COOLDOWN:
        return web.json_response({"error": "too fast"}, status=429)

    updated = accrue(u, now)
    updated["coins"] += int(u["per_click"])

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, autoclick_start=?, autoclick_until=?,
               autoclick_paid_until=?, offline_paid_until=?,
               last_active=?, last_click_ts=?, offline_pending=?
               WHERE uid=?""",
            (updated["coins"], updated["autoclick_start"], updated["autoclick_until"],
             updated["autoclick_paid_until"], updated["offline_paid_until"],
             updated["last_active"], now, updated["offline_pending"], user["id"]),
        )
        await db.commit()

    return web.json_response({
        "coins": int(updated["coins"]),
        "per_click": updated["per_click"],
        "offline_pending": int(updated["offline_pending"]),
    })

async def api_bonus(request):
    user, err = auth_request(request)
    if err: return err

    now = time.time()
    u = await ensure_user(user["id"], now)

    if now - float(u["last_bonus_claim"]) < BONUS_COOLDOWN:
        wait = int(BONUS_COOLDOWN - (now - float(u["last_bonus_claim"])))
        return web.json_response({"error": "not ready", "wait": wait}, status=400)

    updated = accrue(u, now)

    per_click = updated["per_click"]
    offline_rate = updated["offline_rate"]
    ac_start = updated["autoclick_start"]
    ac_until = updated["autoclick_until"]
    ac_paid = updated["autoclick_paid_until"]
    up_pc = int(u["upgrade_per_click"])
    up_ac = int(u["upgrade_autoclick"])
    up_off = int(u["upgrade_offline"])

    roll = random.random()
    if roll < 0.35:
        if ac_until > now:
            ac_until += AUTOCLICK_DURATION
        else:
            ac_start = now
            ac_until = now + AUTOCLICK_DURATION
            ac_paid = now
        up_ac += 1
        bonus = {"type": "autoclick", "duration": AUTOCLICK_DURATION,
                 "text": "🔥 Автокликер на 5 минут!"}
    elif roll < 0.85:
        per_click += 1
        up_pc += 1
        bonus = {"type": "per_click", "value": per_click,
                 "text": f"⚔️ +1 к клику! Теперь {per_click} Демпелей/клик"}
    else:
        offline_rate = round(offline_rate + 0.1, 2)
        up_off += 1
        bonus = {"type": "offline", "rate": offline_rate,
                 "text": f"⛏️ Оффлайн-майнинг: {offline_rate:.2f} монет/сек"}

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, per_click=?, offline_rate=?,
               autoclick_start=?, autoclick_until=?, autoclick_paid_until=?,
               offline_paid_until=?, last_active=?, last_bonus_claim=?,
               upgrade_per_click=?, upgrade_autoclick=?, upgrade_offline=?,
               offline_pending=?
               WHERE uid=?""",
            (updated["coins"], per_click, offline_rate,
             ac_start, ac_until, ac_paid,
             updated["offline_paid_until"], updated["last_active"], now,
             up_pc, up_ac, up_off, updated["offline_pending"], user["id"]),
        )
        await db.commit()

    return web.json_response({
        "bonus": bonus,
        "coins": int(updated["coins"]),
    })

async def api_upgrade(request):
    """Покупка улучшений: клик или автокликер."""
    user, err = auth_request(request)
    if err: return err

    data = await request.json()
    kind = data.get("kind")

    now = time.time()
    u = await ensure_user(user["id"], now)
    updated = accrue(u, now)

    coins = updated["coins"]
    per_click = updated["per_click"]
    ac_start = updated["autoclick_start"]
    ac_until = updated["autoclick_until"]
    ac_paid = updated["autoclick_paid_until"]
    up_pc = int(u["upgrade_per_click"])
    up_ac = int(u["upgrade_autoclick"])

    if kind == "click":
        price = click_upgrade_price(up_pc)
        if coins < price:
            return web.json_response({"error": "not enough", "price": price}, status=400)
        reward = click_upgrade_reward(up_pc)
        coins -= price
        per_click += reward
        up_pc += 1
    elif kind == "autoclick":
        price = AUTOCLICK_COST
        if coins < price:
            return web.json_response({"error": "not enough", "price": price}, status=400)
        coins -= price
        if ac_until > now:
            ac_until += AUTOCLICK_DURATION
        else:
            ac_start = now
            ac_until = now + AUTOCLICK_DURATION
            ac_paid = now
        up_ac += 1
    else:
        return web.json_response({"error": "bad kind"}, status=400)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, per_click=?,
               autoclick_start=?, autoclick_until=?, autoclick_paid_until=?,
               offline_paid_until=?, last_active=?,
               upgrade_per_click=?, upgrade_autoclick=?,
               offline_pending=?
               WHERE uid=?""",
            (coins, per_click,
             ac_start, ac_until, ac_paid,
             updated["offline_paid_until"], updated["last_active"],
             up_pc, up_ac, updated["offline_pending"], user["id"]),
        )
        await db.commit()

    return web.json_response({
        "coins": int(coins),
        "per_click": per_click,
        "autoclick_active": ac_until > now,
        "autoclick_left": max(0, int(ac_until - now)) if ac_until > now else 0,
        "upgrades": {
            "per_click": up_pc,
            "next_click_price": click_upgrade_price(up_pc),
            "next_click_reward": click_upgrade_reward(up_pc),
        },
    })

async def api_claim_offline(request):
    """Забрать оффлайн-заработок."""
    user, err = auth_request(request)
    if err: return err

    now = time.time()
    u = await ensure_user(user["id"], now)
    updated = accrue(u, now)

    pending = updated["offline_pending"]
    if pending <= 0:
        return web.json_response({"error": "nothing", "coins": int(updated["coins"])}, status=400)

    updated["coins"] += pending
    updated["offline_pending"] = 0.0

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, offline_pending=?, autoclick_start=?, autoclick_until=?,
               autoclick_paid_until=?, offline_paid_until=?, last_active=?
               WHERE uid=?""",
            (updated["coins"], 0.0, updated["autoclick_start"], updated["autoclick_until"],
             updated["autoclick_paid_until"], updated["offline_paid_until"],
             updated["last_active"], user["id"]),
        )
        await db.commit()

    return web.json_response({
        "claimed": int(pending),
        "coins": int(updated["coins"]),
    })

# ================= ОТДАЧА index.html =================
async def serve_index(request):
    if not os.path.isfile(INDEX_HTML):
        return web.Response(status=404, text="index.html not found")
    with open(INDEX_HTML, "rb") as f:
        data = f.read()
    return web.Response(
        body=data,
        content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

async def health(request):
    return web.Response(text="ok")

async def on_startup(app):
    await init_db()
    print(f"✅ index.html найден: {os.path.isfile(INDEX_HTML)} ({INDEX_HTML})")
    async def cleaner():
        while True:
            await asyncio.sleep(60)
            cleanup_rate_buckets()
    app["_cleaner"] = asyncio.create_task(cleaner())

async def on_shutdown(app):
    t = app.get("_cleaner")
    if t: t.cancel()

def create_app():
    app = web.Application()
    app.router.add_post("/api/state", api_state)
    app.router.add_post("/api/click", api_click)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/upgrade", api_upgrade)
    app.router.add_post("/api/claim_offline", api_claim_offline)
    app.router.add_get("/", serve_index)
    app.router.add_get("/webapp", serve_index)
    app.router.add_get("/webapp/", serve_index)
    app.router.add_get("/webapp/index.html", serve_index)
    app.router.add_get("/index.html", serve_index)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app

# ================= TELEGRAM =================
@dp.message(CommandStart())
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👹 Играть в Демонят",
                             web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer(
        "Привет! Нажми кнопку ниже, чтобы начать фармить Демпели 👹",
        reply_markup=kb,
    )

# ================= ЗАПУСК =================
async def main():
    app = create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, HOST, PORT)
    await site.start()
    print(f"🚀 HTTP сервер на http://{HOST}:{PORT}")
    print(f"📱 WebApp URL: {WEBAPP_URL}")
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())