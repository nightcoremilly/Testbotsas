"""
Мини-приложение поверх bot.py. Запускать ТОЛЬКО app.py (bot.py, app.py, index.html в одной папке).
pip install "aiogram>=3.7,<4" aiosqlite python-dotenv
В .env добавить: WEBAPP_URL=https://твой-адрес
"""
import asyncio
import json
from html import escape
import logging
import os
import sqlite3
import time
import uuid
from datetime import date, datetime
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, MenuButtonWebApp, Message,
                           ReplyKeyboardMarkup, ReplyKeyboardRemove, WebAppInfo)
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

import bot as core

URL = os.environ["WEBAPP_URL"]
MEDIA = Path(__file__).with_name("media")
MAX_SIZE = 50 * 1024 * 1024
EXTRA = """
DROP INDEX IF EXISTS one_per_admin;
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT, dialog_id INTEGER, sender INTEGER, text TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS reviews(
    dialog_id INTEGER PRIMARY KEY, admin_id INTEGER, stars INTEGER, text TEXT, created TEXT);
"""
OPEN = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="📱 Открыть приложение", web_app=WebAppInfo(url=URL))]])


async def notify(tg: Bot, uid: int, text: str):
    try:
        await tg.send_message(uid, text, reply_markup=OPEN)
    except TelegramAPIError:
        pass


# ---------- Бот: всё про чаты ведёт в приложение ----------

override = Router()
override.message.filter(F.chat.type == "private")


class Reg(StatesGroup):
    nick = State()
    gender = State()
    birth = State()


GENDERS = ("Мужской", "Женский", "Не указывать")


class Fail(Exception):
    pass


def check_nick(v):
    v = " ".join(str(v).split())
    if not 2 <= len(v) <= 32 or v.startswith("/"):
        raise Fail("Имя: от 2 до 32 символов")
    return v


def check_birth(v: date):
    if not 5 <= (date.today() - v).days / 365.25 <= 120:
        raise Fail("Проверь дату рождения")
    return v.isoformat()


async def registered(uid):
    return await core.one("SELECT 1 FROM users WHERE id=? AND birth IS NOT NULL", uid)


async def unregistered(m: Message):
    return not await registered(m.from_user.id)


async def begin(m: Message, state: FSMContext):
    await state.set_state(Reg.nick)
    hint = " Это имя увидят пользователи." if m.from_user.id in core.ADMINS else ""
    await m.answer("📝 Регистрация. Как тебя называть? Имя или псевдоним." + hint,
                   reply_markup=ReplyKeyboardRemove())


@override.message(CommandStart())
async def start(m: Message, state: FSMContext):
    if await registered(m.from_user.id):
        return await core.start(m, state)
    await begin(m, state)


@override.message(Command("edit"))
async def edit(m: Message, state: FSMContext):
    await begin(m, state)


@override.message(StateFilter(None), unregistered)
async def need_reg(m: Message, state: FSMContext):
    await begin(m, state)


@override.message(StateFilter(Reg), Command("cancel"))
async def reg_cancel(m: Message, state: FSMContext):
    if not await registered(m.from_user.id):
        return await m.answer("Сначала нужно закончить регистрацию.")
    await state.clear()
    await m.answer("Отменено.", reply_markup=core.menu(m.from_user.id))


@override.message(Reg.nick, F.text)
async def reg_nick(m: Message, state: FSMContext):
    try:
        await state.update_data(nick=check_nick(m.text))
    except Fail as e:
        return await m.answer(str(e))
    await state.set_state(Reg.gender)
    await m.answer("Твой пол?", reply_markup=ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=g) for g in GENDERS]], resize_keyboard=True))


@override.message(Reg.gender, F.text.in_(GENDERS))
async def reg_gender(m: Message, state: FSMContext):
    await state.update_data(gender=m.text)
    await state.set_state(Reg.birth)
    await m.answer("Дата рождения в формате ДД.ММ.ГГГГ", reply_markup=ReplyKeyboardRemove())


@override.message(Reg.gender)
async def wrong_gender(m: Message):
    await m.answer("Выбери пол кнопкой 👇")


@override.message(Reg.birth, F.text)
async def reg_birth(m: Message, state: FSMContext):
    try:
        birth = check_birth(datetime.strptime(m.text.strip(), "%d.%m.%Y").date())
    except (ValueError, Fail):
        return await m.answer("Не понял дату. Пример: 25.04.2000")
    data = await state.get_data()
    await core.run("UPDATE users SET nick=?, gender=?, birth=? WHERE id=?",
                   data["nick"], data["gender"], birth, m.from_user.id)
    await state.clear()
    await m.answer("✅ Готово! Изменить анкету: /edit", reply_markup=core.menu(m.from_user.id))


base_profile = core.profile_text


async def profile_text(uid):
    u = await core.one("SELECT * FROM users WHERE id=?", uid)
    extra = (f"\n\n🏷 {escape(u['nick'])}\n⚧ {u['gender']}\n🎂 {u['birth']}"
             if u["birth"] else "")
    return await base_profile(uid) + extra


core.profile_text = profile_text


@override.message(F.text.in_({core.BTN_CHAT, core.BTN_STOP}))
async def to_app(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Чаты теперь в приложении 👇", reply_markup=OPEN)


@override.callback_query(F.from_user.id.in_(core.ADMINS),
                         F.data.startswith("take:") | (F.data == "queue"))
async def old_buttons(c: CallbackQuery):
    await c.message.answer("Заявки теперь в приложении 👇", reply_markup=OPEN)
    await c.answer()


fallback = Router()
fallback.message.filter(F.chat.type == "private")


@fallback.message(StateFilter(None))
async def anything(m: Message):
    await m.answer("Открой приложение или выбери пункт меню.", reply_markup=OPEN)


# ---------- API ----------

async def admin_names():
    names = {}
    for i, a in enumerate(sorted(core.ADMINS), 1):
        u = await core.one("SELECT nick FROM users WHERE id=?", a)
        names[a] = (u and u["nick"]) or f"Админ {i}"
    return names


async def admin_cards(uid):
    names, cards = await admin_names(), []
    for key, a in enumerate(sorted(core.ADMINS)):  # пользователям не отдаём Telegram ID
        r = await core.one("SELECT ROUND(AVG(stars),1) avg, COUNT(*) n FROM reviews WHERE admin_id=?", a)
        texts = await core.many("SELECT stars, text FROM reviews WHERE admin_id=? AND text!='' "
                                "ORDER BY created DESC LIMIT 3", a)
        if a != uid:
            cards.append({"key": key, "name": names[a], "avg": r["avg"], "n": r["n"],
                          "reviews": [dict(t) for t in texts]})
    return cards


def public(d, uid, names):
    d = dict(d)
    d["admin_name"] = names.get(d["admin_id"] or d["wanted"])
    if uid not in core.ADMINS:
        d["admin_id"] = -1 if d["admin_id"] else None
        d.pop("wanted")
    return d


async def get_chat(cid, uid):
    d = await core.one("SELECT * FROM dialogs WHERE id=?", cid)
    if not d or (uid != d["user_id"] and uid not in core.ADMINS):
        raise Fail("Чат не найден")
    return d


async def post_message(tg: Bot, uid: int, d, text: str, mime=None, file=None):
    if uid not in (d["user_id"], d["admin_id"]) or d["status"] != "active":
        raise Fail("Писать можно только в активный чат")
    other = d["admin_id"] if uid == d["user_id"] else d["user_id"]
    await core.db.execute("UPDATE users SET sent=sent+1 WHERE id=?", (uid,))
    await core.db.execute("UPDATE users SET received=received+1 WHERE id=?", (other,))
    await core.run(
        "INSERT INTO messages(dialog_id, sender, text, created, mime, file) VALUES(?,?,?,?,?,?)",
        d["id"], uid, text, core.now(), mime, file)
    if time.time() - app_seen.get((other, d["id"]), 0) > 15:  # не спамим открытый чат
        await notify(tg, other, f"💬 Новое сообщение в чате #{d['id']}")


async def act(action: str, uid: int, p: dict, tg: Bot):
    is_admin = uid in core.ADMINS
    if action == "register":
        if p.get("gender") not in GENDERS:
            raise Fail("Выбери пол")
        nick = check_nick(p.get("nick", ""))
        try:
            born = date.fromisoformat(str(p.get("birth")))
        except ValueError:
            raise Fail("Укажи дату рождения")
        birth = check_birth(born)
        await core.run("UPDATE users SET nick=?, gender=?, birth=? WHERE id=?",
                       nick, p["gender"], birth, uid)
        return {}
    if action != "state" and not await registered(uid):
        raise Fail("Сначала заполни анкету")
    if action == "state":
        u = await core.one("SELECT * FROM users WHERE id=?", uid)
        where, args = ("1", ()) if is_admin else ("d.user_id=?", (uid,))
        chats = await core.many(
            f"""SELECT d.*, COALESCE(u.nick, u.name) name,
              (SELECT text FROM messages WHERE dialog_id=d.id ORDER BY id DESC LIMIT 1) last
              FROM dialogs d JOIN users u ON u.id=d.user_id WHERE {where}
              ORDER BY d.status='closed', d.id DESC LIMIT 100""", *args)
        names = await admin_names()
        total = await core.one("SELECT COUNT(*) c FROM dialogs WHERE user_id=?", uid)
        return {"me": {**dict(u), "dialogs": total["c"]}, "admin": is_admin,
                "chats": [public(c, uid, names) for c in chats],
                "admins": await admin_cards(uid)}
    if action == "new":
        if await core.one("SELECT 1 FROM dialogs WHERE user_id=? AND status!='closed'", uid):
            raise Fail("У тебя уже есть открытый чат")
        wanted = None
        if p.get("admin") is not None:
            key = int(p["admin"])
            if not 0 <= key < len(core.ADMINS) or sorted(core.ADMINS)[key] == uid:
                raise Fail("Админ не найден")
            wanted = sorted(core.ADMINS)[key]
        try:
            cur = await core.db.execute(
                "INSERT INTO dialogs(user_id, created, wanted) VALUES(?,?,?)",
                (uid, core.now(), wanted))
        except sqlite3.IntegrityError:
            raise Fail("У тебя уже есть открытый чат")
        await core.db.commit()
        for a in ({wanted} if wanted else core.ADMINS - {uid}):
            await notify(tg, a, f"🔔 Новая заявка #{cur.lastrowid}")
        return {"id": cur.lastrowid}
    if action == "promo":
        return {"text": await core.redeem(tg, uid, str(p.get("code", "")).strip().upper())}
    if action in ("admin", "ban"):
        if not is_admin:
            raise Fail("Нет доступа")
        if action == "ban":
            target = int(p["id"])
            if target in core.ADMINS:
                raise Fail("Админа забанить нельзя")
            await core.run("UPDATE users SET banned=1-banned WHERE id=?", target)
            await core.run("UPDATE dialogs SET status='closed' WHERE user_id=? AND "
                           "(SELECT banned FROM users WHERE id=?)=1", target, target)
        users = await core.many("SELECT * FROM users ORDER BY created DESC")
        ratings = await core.many(
            """SELECT r.admin_id, u.name, u.nick, ROUND(AVG(stars),1) avg, COUNT(*) n
               FROM reviews r LEFT JOIN users u ON u.id=r.admin_id GROUP BY r.admin_id""")
        reviews = await core.many("SELECT * FROM reviews ORDER BY created DESC LIMIT 50")
        return {"users": [dict(x) for x in users], "ratings": [dict(x) for x in ratings],
                "reviews": [dict(x) for x in reviews]}

    d = await get_chat(int(p["id"]), uid)
    cid, owner, admin, status = d["id"], d["user_id"], d["admin_id"], d["status"]
    if action == "chat":
        msgs = await core.many("SELECT * FROM messages WHERE dialog_id=? AND id>? ORDER BY id",
                               cid, int(p.get("after", 0)))
        review = await core.one("SELECT stars, text FROM reviews WHERE dialog_id=?", cid)
        names = await admin_names()
        client = await core.one("SELECT COALESCE(nick, name) n FROM users WHERE id=?", owner)
        return {"chat": {**public(d, uid, names), "name": client["n"]},
                "messages": [{**dict(m), "sender": m["sender"] if is_admin or m["sender"] == uid else 0}
                             for m in msgs],
                "review": dict(review) if review else None}
    if action == "take":
        if d["wanted"] in core.ADMINS and d["wanted"] != uid:
            raise Fail("Пользователь выбрал другого админа")
        if not is_admin or not await core.run(
                "UPDATE dialogs SET status='active', admin_id=? "
                "WHERE id=? AND status='waiting' AND user_id!=?", uid, cid, uid):
            raise Fail("Заявку уже забрали")
        await notify(tg, owner, f"✅ {escape((await admin_names())[uid])} подключился к чату")
        return {}
    if action == "review":
        stars = int(p["stars"])
        if uid != owner or status != "closed" or not admin or not 1 <= stars <= 5:
            raise Fail("Отзыв оставить нельзя")
        if not await core.run("INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?)",
                              cid, admin, stars, str(p.get("text", ""))[:1000], core.now()):
            raise Fail("Отзыв уже оставлен")
        await notify(tg, admin, f"⭐ Новый отзыв: {stars}/5")
        return {}
    if uid not in (owner, admin) or status == "closed":
        raise Fail("Нет доступа к чату")
    other = admin if uid == owner else owner
    if action == "send":
        text = str(p.get("text", "")).strip()[:4000]
        if not text:
            raise Fail("Пустое сообщение")
        await post_message(tg, uid, d, text)
    elif action == "close":
        await core.run("UPDATE dialogs SET status='closed' WHERE id=?", cid)
        if other:  # если админа ещё не было, уведомлять некого
            await notify(tg, other,
                         "Чат завершён" + (". Оцени админа в приложении ⭐" if other == owner else ""))
    else:
        raise Fail("Неизвестное действие")
    return {}


app_seen: dict = {}


def deny(cls, text):
    return cls(text=json.dumps({"error": text}), content_type="application/json")


async def authorize(req: web.Request) -> int:
    try:
        auth = safe_parse_webapp_init_data(core.TOKEN, req.headers.get("X-Init-Data", ""))
        if time.time() - auth.auth_date.timestamp() > 86400:
            raise ValueError
        user = auth.user
        if not user:
            raise ValueError
    except ValueError:
        raise deny(web.HTTPUnauthorized, "Открой приложение заново из Telegram")
    await core.run(
        "INSERT INTO users(id, username, name, created) VALUES(?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
        user.id, user.username, f"{user.first_name} {user.last_name or ''}".strip(), core.now())
    row = await core.one("SELECT banned FROM users WHERE id=?", user.id)
    if row["banned"] and user.id not in core.ADMINS:
        raise deny(web.HTTPForbidden, "Ты заблокирован")
    return user.id


async def upload(req: web.Request):
    uid = await authorize(req)
    mime = req.content_type
    if not mime.startswith(("video/", "audio/")):
        return web.json_response({"error": "Только видео и аудио"}, status=400)
    try:
        d = await get_chat(int(req.match_info["id"]), uid)
        if uid not in (d["user_id"], d["admin_id"]) or d["status"] != "active":
            raise Fail("Писать можно только в активный чат")
        data = await req.read()
        if not data:
            raise Fail("Пустой файл")
        name = uuid.uuid4().hex
        (MEDIA / name).write_bytes(data)
        d = await get_chat(d["id"], uid)  # чат могли закрыть, пока грузился файл
        label = "🎥 Видео" if mime.startswith("video/") else "🎤 Голосовое"
        try:
            await post_message(req.app["tg"], uid, d, label, mime, name)
        except Fail:
            (MEDIA / name).unlink()
            raise
    except Fail as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({})


async def media(req: web.Request):
    uid = await authorize(req)
    m = await core.one("SELECT * FROM messages WHERE id=? AND file IS NOT NULL",
                       int(req.match_info["id"]))
    try:
        if not m:
            raise Fail("Файл не найден")
        await get_chat(m["dialog_id"], uid)
    except Fail as e:
        return web.json_response({"error": str(e)}, status=404)
    return web.FileResponse(MEDIA / m["file"], headers={
        "Content-Type": m["mime"], "X-Content-Type-Options": "nosniff"})


async def api(req: web.Request):
    uid, tg = await authorize(req), req.app["tg"]
    try:
        p = await req.json()
        if not isinstance(p, dict):
            raise ValueError
        action = req.match_info["action"]
        if action == "chat":
            app_seen[(uid, int(p["id"]))] = time.time()
        return web.json_response(await act(action, uid, p, tg))
    except Fail as e:
        return web.json_response({"error": str(e)}, status=400)
    except (KeyError, ValueError, TypeError):
        return web.json_response({"error": "Неверный запрос"}, status=400)


async def index(_):
    return web.FileResponse(Path(__file__).with_name("index.html"))


async def on_error(event):
    if "message is not modified" not in str(event.exception):
        logging.error("Ошибка в обработчике", exc_info=event.exception)
    return True


async def main():
    if not URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL в .env должен начинаться с https://")
    logging.basicConfig(level=logging.INFO)
    core.db = await aiosqlite.connect(core.DB_PATH)
    core.db.row_factory = aiosqlite.Row
    await core.db.executescript(core.SCHEMA + EXTRA)
    columns = [c["name"] for c in await core.many("PRAGMA table_info(messages)")]
    for col in ("mime", "file"):  # обновляем базу от прошлой версии
        if col not in columns:
            await core.run(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
    for table, col in (("users", "nick"), ("users", "gender"), ("users", "birth"),
                       ("dialogs", "wanted")):
        if col not in [c["name"] for c in await core.many(f"PRAGMA table_info({table})")]:
            await core.run(f"ALTER TABLE {table} ADD COLUMN {col} "
                           + ("INTEGER" if col == "wanted" else "TEXT"))
    MEDIA.mkdir(exist_ok=True)
    tg = Bot(core.TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.errors.register(on_error)
    dp.message.outer_middleware(core.UserMiddleware())
    dp.callback_query.outer_middleware(core.UserMiddleware())
    core.router.message.handlers.pop()  # убираем старую пересылку relay
    dp.include_routers(override, core.router, fallback)

    app = web.Application(client_max_size=MAX_SIZE)
    app["tg"] = tg
    app.router.add_get("/", index)
    app.router.add_post("/api/upload/{id:\\d+}", upload)
    app.router.add_get("/api/media/{id:\\d+}", media)
    app.router.add_post("/api/{action}", api)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await tg.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Чаты", web_app=WebAppInfo(url=URL)))
    try:
        await dp.start_polling(tg)
    finally:
        await runner.cleanup()
        await core.db.close()


if __name__ == "__main__":
    asyncio.run(main())
