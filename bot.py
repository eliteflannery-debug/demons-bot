import os
import time
import json
import hmac
import hashlib
import asyncio
import random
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
WEBAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")

CLICK_COOLDOWN = 0.09         # сек между кликами
AUTOCLICK_DURATION = 300      # 5 минут
AUTOCLICK_CPS = 10            # кликов/сек для автокликера
BONUS_COOLDOWN = 300          # 5 минут
MAX_OFFLINE = 8 * 3600        # 8 часов
RATE_WINDOW = 1.0
RATE_MAX = 10                 # макс 10 запросов/сек на юзера
# =========================================

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ================= БД =================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid INTEGER PRIMARY KEY,
    coins REAL NOT NULL DEFAULT 0,
    per_click INTEGER NOT NULL DEFAULT 1,
    offline_rate REAL NOT NULL DEFAULT 0,
    autoclick_start REAL NOT NULL DEFAULT 0,
    autoclick_until REAL NOT NULL DEFAULT 0,
    autoclick_paid_until REAL NOT NULL DEFAULT 0,
    offline_paid_until REAL NOT NULL DEFAULT 0,
    last_bonus_claim REAL NOT NULL DEFAULT 0,
    last_click_ts REAL NOT NULL DEFAULT 0,
    last_active REAL NOT NULL DEFAULT 0,
    upgrade_per_click INTEGER NOT NULL DEFAULT 1,
    upgrade_autoclick INTEGER NOT NULL DEFAULT 0,
    upgrade_offline INTEGER NOT NULL DEFAULT 0
);
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()

async def ensure_user(uid: int, now: float):
    """Создаёт юзера если нет. Возвращает строку как dict."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """INSERT OR IGNORE INTO users
               (uid, last_active, offline_paid_until)
               VALUES (?, ?, ?)""",
            (uid, now, now),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE uid = ?", (uid,))
        row = await cur.fetchone()
        return dict(row)

# ================= ВАЛИДАЦИЯ INIT DATA =================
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
from collections import defaultdict, deque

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
    """Периодическая чистка, чтобы не текла память."""
    now = time.monotonic()
    for uid in list(_rate_buckets.keys()):
        q = _rate_buckets[uid]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if not q:
            del _rate_buckets[uid]

# ================= НАЧИСЛЕНИЕ =================
def accrue(u: dict, now: float) -> dict:
    """
    Чистая функция: считает пассивный доход по состоянию u на момент now.
    Возвращает НОВЫЙ dict с обновлёнными полями. Не пишет в БД.
    """
    coins = float(u["coins"])
    per_click = int(u["per_click"])
    offline_rate = float(u["offline_rate"])

    ac_start = float(u["autoclick_start"])
    ac_until = float(u["autoclick_until"])
    ac_paid = float(u["autoclick_paid_until"])
    off_paid = float(u["offline_paid_until"])
    last_active = float(u["last_active"])

    # --- 1) АВТОКЛИКЕР (интервал [ac_start, ac_until]) ---
    if ac_until > 0:
        from_ts = max(ac_paid, ac_start)
        to_ts = min(now, ac_until)
        if to_ts > from_ts:
            coins += per_click * AUTOCLICK_CPS * (to_ts - from_ts)
            ac_paid = to_ts
        if now >= ac_until:
            # автокликер закончился — сбрасываем ТОЛЬКО paid_until/start/until ПОСЛЕ расчёта оффлайна
            pass

    # --- 2) ОФФЛАЙН (интервал [max(off_paid, last_active - MAX_OFFLINE), now]) ---
    if offline_rate > 0:
        from_ts = max(off_paid, last_active - MAX_OFFLINE)
        to_ts = now
        if to_ts > from_ts:
            overlap = 0.0
            if ac_until > 0 and ac_until > from_ts and ac_start < to_ts:
                overlap = max(0.0, min(to_ts, ac_until) - max(from_ts, ac_start))
            effective = (to_ts - from_ts) - overlap
            if effective > 0:
                coins += offline_rate * effective
            off_paid = to_ts

    # --- 3) Сброс закончившегося автокликера ПОСЛЕ расчёта оффлайна ---
    if ac_until > 0 and now >= ac_until:
        ac_start = 0.0
        ac_until = 0.0
        ac_paid = 0.0

    return {
        "coins": coins,
        "per_click": per_click,
        "offline_rate": offline_rate,
        "autoclick_start": ac_start,
        "autoclick_until": ac_until,
        "autoclick_paid_until": ac_paid,
        "offline_paid_until": off_paid,
        "last_active": now,
    }

# ================= HTTP API =================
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
               autoclick_paid_until=?, offline_paid_until=?, last_active=?
               WHERE uid=?""",
            (updated["coins"], updated["autoclick_start"], updated["autoclick_until"],
             updated["autoclick_paid_until"], updated["offline_paid_until"],
             updated["last_active"], user["id"]),
        )
        await db.commit()

    bonus_ready = (now - float(u["last_bonus_claim"])) >= BONUS_COOLDOWN
    bonus_in = max(0, int(BONUS_COOLDOWN - (now - float(u["last_bonus_claim"]))))
    ac_active = updated["autoclick_until"] > now
    ac_left = max(0, int(updated["autoclick_until"] - now)) if ac_active else 0

    return web.json_response({
        "coins": int(updated["coins"]),
        "per_click": updated["per_click"],
        "offline_rate": updated["offline_rate"],
        "autoclick_active": ac_active,
        "autoclick_left": ac_left,
        "bonus_ready": bonus_ready,
        "bonus_in": bonus_in,
        "upgrades": {
            "per_click": int(u["upgrade_per_click"]),
            "autoclick": int(u["upgrade_autoclick"]),
            "offline": int(u["upgrade_offline"]),
        },
    })

async def api_click(request):
    user, err = auth_request(request)
    if err: return err

    now = time.time()
    u = await ensure_user(user["id"], now)

    # антифрод: серверное время
    if now - float(u["last_click_ts"]) < CLICK_COOLDOWN:
        return web.json_response({"error": "too fast"}, status=429)

    updated = accrue(u, now)
    updated["coins"] += int(u["per_click"])

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, autoclick_start=?, autoclick_until=?,
               autoclick_paid_until=?, offline_paid_until=?,
               last_active=?, last_click_ts=?
               WHERE uid=?""",
            (updated["coins"], updated["autoclick_start"], updated["autoclick_until"],
             updated["autoclick_paid_until"], updated["offline_paid_until"],
             updated["last_active"], now, user["id"]),
        )
        await db.commit()

    return web.json_response({
        "coins": int(updated["coins"]),
        "per_click": updated["per_click"],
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
        # автокликер: если уже активен — продлеваем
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
                 "text": f"⛏️ Оффлайн-майнинг: {offline_rate:.1f} монет/сек"}

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE users SET
               coins=?, per_click=?, offline_rate=?,
               autoclick_start=?, autoclick_until=?, autoclick_paid_until=?,
               offline_paid_until=?, last_active=?, last_bonus_claim=?,
               upgrade_per_click=?, upgrade_autoclick=?, upgrade_offline=?
               WHERE uid=?""",
            (updated["coins"], per_click, offline_rate,
             ac_start, ac_until, ac_paid,
             updated["offline_paid_until"], updated["last_active"], now,
             up_pc, up_ac, up_off, user["id"]),
        )
        await db.commit()

    return web.json_response({
        "bonus": bonus,
        "coins": int(updated["coins"]),
    })

# --- отдача статики ---
async def serve_webapp(request):
    path = request.match_info.get("path", "index.html") or "index.html"
    full = os.path.join(WEBAPP_DIR, path)
    if not os.path.isfile(full):
        return web.Response(status=404, text="not found")
    with open(full, "rb") as f:
        data = f.read()
    content_type = "text/html"
    if path.endswith(".js"): content_type = "application/javascript"
    elif path.endswith(".css"): content_type = "text/css"
    return web.Response(
        body=data,
        content_type=content_type,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

async def on_startup(app):
    await init_db()
    # периодическая чистка rate buckets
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
    app.router.add_get("/webapp/{path:.*}", serve_webapp)
    app.router.add_get("/webapp/", serve_webapp)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app

# ================= TELEGRAM BOT =================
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
    print(f"📱 WebApp: {WEBAPP_URL}")
    print(f"🤖 Бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())