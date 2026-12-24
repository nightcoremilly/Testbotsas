"""
Телеграм-бот: анонимный чат с админом, профиль, админ-панель, промокоды.

Установка:  pip install "aiogram>=3.7,<4" aiosqlite python-dotenv
Запуск:     python bot.py

Файл .env рядом с bot.py:
    BOT_TOKEN=токен_от_BotFather
    ADMIN_IDS=111111111,222222222
    CHANNEL_ID=-1001234567890
"""
BOT_TOKEN="9119027403:AAH23-kD_r8mBiUeyHfgSIHuw_SJ8mSrYr4"
ADMIN_IDS=[8085402061]
CHANNEL_ID=[]

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
DB_PATH = Path(__file__).with_name("bot.db")
PAGE = 8

BTN_CHAT = "💬 Написать админу"
BTN_PROFILE = "👤 Профиль"
BTN_PROMO = "🎟 Промокод"
BTN_STOP = "⛔ Завершить диалог"
BTN_ADMIN = "🛠 Админ-панель"

router = Router()
router.message.filter(F.chat.type == "private")
db: aiosqlite.Connection
promo_lock = asyncio.Lock()


class Form(StatesGroup):
    promo = State()      # пользователь вводит промокод
    new_promo = State()  # админ создаёт промокод


# ---------- База данных ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT, name TEXT, created TEXT,
    sent INTEGER DEFAULT 0, received INTEGER DEFAULT 0, banned INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dialogs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, admin_id INTEGER,
    status TEXT DEFAULT 'waiting', created TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_per_user ON dialogs(user_id) WHERE status!='closed';
CREATE TABLE IF NOT EXISTS promos(
    code TEXT PRIMARY KEY, max_uses INTEGER, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS activations(
    user_id INTEGER, code TEXT, link TEXT, created TEXT, PRIMARY KEY(user_id, code));
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


async def one(sql, *args):
    async with db.execute(sql, args) as cur:
        return await cur.fetchone()


async def many(sql, *args):
    async with db.execute(sql, args) as cur:
        return await cur.fetchall()


async def run(sql, *args) -> int:
    cur = await db.execute(sql, args)
    await db.commit()
    return cur.rowcount


async def open_dialog(uid):
    """Открытый диалог, где uid — клиент или админ."""
    return await one(
        "SELECT * FROM dialogs WHERE status!='closed' AND (user_id=? OR admin_id=?)", uid, uid)


# ---------- Клавиатуры и тексты ----------

def menu(uid: int) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=BTN_CHAT)],
            [KeyboardButton(text=BTN_PROFILE), KeyboardButton(text=BTN_PROMO)],
            [KeyboardButton(text=BTN_STOP)]]
    if uid in ADMINS:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def inline(*buttons, width=1):
    kb = InlineKeyboardBuilder()
    for text, data in buttons:
        kb.button(text=text, callback_data=data)
    kb.adjust(width)
    return kb.as_markup()


async def profile_text(uid: int) -> str:
    u = await one("SELECT * FROM users WHERE id=?", uid)
    d = await one("SELECT COUNT(*) c FROM dialogs WHERE user_id=? AND admin_id IS NOT NULL", uid)
    p = await one("SELECT COUNT(*) c FROM activations WHERE user_id=?", uid)
    return (f"👤 <b>{escape(u['name'])}</b>\n"
            f"ID: <code>{u['id']}</code>\n"
            f"В боте с: {u['created']} UTC\n\n"
            f"📊 Диалогов: {d['c']}\n"
            f"📤 Отправлено сообщений: {u['sent']}\n"
            f"📥 Получено сообщений: {u['received']}\n"
            f"🎟 Активировано промокодов: {p['c']}")


# ---------- Мидлварь: регистрация и бан ----------

class UserMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if not user or user.is_bot or (chat and chat.type != "private"):
            return
        await run(
            "INSERT INTO users(id, username, name, created) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
            user.id, user.username, user.full_name, now())
        row = await one("SELECT banned FROM users WHERE id=?", user.id)
        if row["banned"] and user.id not in ADMINS:
            return
        return await handler(event, data)


# ---------- Пользовательская часть ----------

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Привет! Выбирай, что нужно 👇", reply_markup=menu(m.from_user.id))


@router.message(F.text == BTN_PROFILE)
async def profile(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(await profile_text(m.from_user.id))


@router.message(F.text == BTN_CHAT)
async def request_chat(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    uid = m.from_user.id
    if await open_dialog(uid):
        return await m.answer("У тебя уже есть открытый диалог или заявка.")
    try:
        cur = await db.execute("INSERT INTO dialogs(user_id, created) VALUES(?,?)", (uid, now()))
    except sqlite3.IntegrityError:  # двойное нажатие
        return await m.answer("У тебя уже есть заявка.")
    await db.commit()
    await m.answer("⏳ Ищу свободного админа. Как только подключится, напишу.")
    for admin in ADMINS - {uid}:
        try:
            await bot.send_message(admin, f"🔔 Новая заявка #{cur.lastrowid}",
                                   reply_markup=inline(("✅ Взять", f"take:{cur.lastrowid}")))
        except TelegramAPIError:
            logging.warning("Админ %s ещё не нажал /start", admin)


@router.message(F.text == BTN_STOP)
async def stop(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    uid = m.from_user.id
    d = await open_dialog(uid)
    if not d:
        return await m.answer("Активного диалога нет.")
    await run("UPDATE dialogs SET status='closed' WHERE id=?", d["id"])
    await m.answer("Диалог завершён.", reply_markup=menu(uid))
    other = d["admin_id"] if uid == d["user_id"] else d["user_id"]
    if other:
        try:
            await bot.send_message(other, "Собеседник завершил диалог.")
        except TelegramAPIError:
            pass


@router.message(F.text == BTN_PROMO)
async def ask_promo(m: Message, state: FSMContext):
    await state.set_state(Form.promo)
    await m.answer("Введи промокод (/cancel — отмена):")


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=menu(m.from_user.id))


async def make_link(bot: Bot) -> str:
    link = await bot.create_chat_invite_link(
        CHANNEL_ID, member_limit=1,
        expire_date=datetime.now(timezone.utc) + timedelta(hours=1))
    return link.invite_link


async def redeem(bot: Bot, uid: int, code: str) -> str:
    async with promo_lock:  # чтобы лимит не пробили одновременными запросами
        promo = await one("SELECT * FROM promos WHERE code=?", code)
        if not promo:
            return "❌ Такого промокода нет."
        old = await one("SELECT link FROM activations WHERE user_id=? AND code=?", uid, code)
        if not old and promo["used"] >= promo["max_uses"]:
            return "❌ Промокод уже разобрали."
        try:
            if old:
                member = await bot.get_chat_member(CHANNEL_ID, uid)
                if member.status in ("member", "administrator", "creator"):
                    return "Ты уже в канале 🙂"
                if member.status == "kicked":
                    return "❌ Доступ в канал для тебя закрыт."
                try:
                    await bot.revoke_chat_invite_link(CHANNEL_ID, old["link"])
                except TelegramAPIError:
                    pass
            link = await make_link(bot)
        except TelegramAPIError:
            logging.exception("Не вышло создать ссылку")
            return "⚠️ Не получилось выдать ссылку, напиши админу."
        if old:
            await run("UPDATE activations SET link=? WHERE user_id=? AND code=?", link, uid, code)
        else:
            await db.execute("UPDATE promos SET used=used+1 WHERE code=?", (code,))
            await run("INSERT INTO activations VALUES(?,?,?,?)", uid, code, link, now())
        return f"✅ Твоя ссылка (одноразовая, живёт 1 час):\n{link}"


@router.message(Form.promo, F.text)
async def use_promo(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await m.answer(await redeem(bot, m.from_user.id, m.text.strip().upper()))


# ---------- Админ-панель ----------

def panel():
    return inline(("👥 Пользователи", "users:0"), ("⏳ Ожидающие заявки", "queue"),
                  ("📊 Статистика", "stats"), ("🎟 Промокоды", "promos"))


@router.message(Command("admin"), F.from_user.id.in_(ADMINS))
@router.message(F.text == BTN_ADMIN, F.from_user.id.in_(ADMINS))
async def admin_menu(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 Админ-панель", reply_markup=panel())


@router.callback_query(~F.from_user.id.in_(ADMINS))
async def not_admin(c: CallbackQuery):
    await c.answer("Нет доступа", show_alert=True)


@router.callback_query(F.data == "panel")
async def back(c: CallbackQuery):
    await c.message.edit_text("🛠 Админ-панель", reply_markup=panel())
    await c.answer()


@router.callback_query(F.data.startswith("users:"))
async def users(c: CallbackQuery):
    page = int(c.data.split(":")[1])
    total = (await one("SELECT COUNT(*) c FROM users"))["c"]
    rows = await many("SELECT * FROM users ORDER BY created DESC, id LIMIT ? OFFSET ?",
                      PAGE, page * PAGE)
    kb = InlineKeyboardBuilder()
    for u in rows:
        mark = "🚫 " if u["banned"] else ""
        kb.button(text=f"{mark}{u['name']} ({u['id']})", callback_data=f"user:{u['id']}:{page}")
    if page > 0:
        kb.button(text="◀️", callback_data=f"users:{page - 1}")
    if (page + 1) * PAGE < total:
        kb.button(text="▶️", callback_data=f"users:{page + 1}")
    kb.button(text="⬅️ В меню", callback_data="panel")
    kb.adjust(1)
    await c.message.edit_text(f"👥 Всего пользователей: {total}", reply_markup=kb.as_markup())
    await c.answer()


async def show_user(c: CallbackQuery, uid: int, page: str):
    u = await one("SELECT * FROM users WHERE id=?", uid)
    text = await profile_text(uid)
    if u["username"]:
        text += f"\n\n@{u['username']}"
    ban = "✅ Разбанить" if u["banned"] else "🚫 Забанить"
    await c.message.edit_text(text, reply_markup=inline(
        (ban, f"ban:{uid}:{page}"), ("⬅️ Назад", f"users:{page}")))


@router.callback_query(F.data.startswith("user:"))
async def user_card(c: CallbackQuery):
    _, uid, page = c.data.split(":")
    await show_user(c, int(uid), page)
    await c.answer()


@router.callback_query(F.data.startswith("ban:"))
async def toggle_ban(c: CallbackQuery):
    _, uid, page = c.data.split(":")
    uid = int(uid)
    if uid in ADMINS:
        return await c.answer("Админа забанить нельзя", show_alert=True)
    await run("UPDATE users SET banned=1-banned WHERE id=?", uid)
    if (await one("SELECT banned FROM users WHERE id=?", uid))["banned"]:
        await run("UPDATE dialogs SET status='closed' WHERE user_id=?", uid)
    await show_user(c, uid, page)
    await c.answer("Готово")


@router.callback_query(F.data == "queue")
async def queue(c: CallbackQuery):
    rows = await many("SELECT id, created FROM dialogs WHERE status='waiting' ORDER BY id LIMIT 20")
    buttons = [(f"Взять #{r['id']} ({r['created']})", f"take:{r['id']}") for r in rows]
    await c.message.edit_text("⏳ Заявки:" if rows else "Заявок нет.",
                              reply_markup=inline(*buttons, ("⬅️ Назад", "panel")))
    await c.answer()


@router.callback_query(F.data.startswith("take:"))
async def take(c: CallbackQuery, bot: Bot):
    did, admin = int(c.data.split(":")[1]), c.from_user.id
    if await open_dialog(admin):
        return await c.answer("Сначала заверши свой текущий диалог", show_alert=True)
    ok = await run("UPDATE dialogs SET status='active', admin_id=? "
                   "WHERE id=? AND status='waiting' AND user_id!=?", admin, did, admin)
    if not ok:
        return await c.answer("Заявку уже забрали или отменили", show_alert=True)
    d = await one("SELECT user_id FROM dialogs WHERE id=?", did)
    await c.message.edit_text(f"Ты в диалоге #{did} с пользователем <code>{d['user_id']}</code>. "
                              "Просто пиши сюда.")
    try:
        await bot.send_message(d["user_id"], "✅ Админ подключился, пиши!")
    except TelegramAPIError:
        await run("UPDATE dialogs SET status='closed' WHERE id=?", did)
        await c.message.answer("Пользователь заблокировал бота, диалог закрыт.")
    await c.answer()


@router.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    s = await one("""SELECT
        (SELECT COUNT(*) FROM users) users,
        (SELECT COALESCE(SUM(sent),0) FROM users) msgs,
        (SELECT COUNT(*) FROM dialogs WHERE admin_id IS NOT NULL) dialogs,
        (SELECT COUNT(*) FROM dialogs WHERE status='active') active,
        (SELECT COUNT(*) FROM activations) promos""")
    await c.message.edit_text(
        f"📊 Пользователей: {s['users']}\nСообщений переслано: {s['msgs']}\n"
        f"Диалогов: {s['dialogs']} (сейчас активно: {s['active']})\nАктиваций промо: {s['promos']}",
        reply_markup=inline(("⬅️ Назад", "panel")))
    await c.answer()


@router.callback_query(F.data == "promos")
async def promos(c: CallbackQuery):
    rows = await many("SELECT * FROM promos ORDER BY code LIMIT 30")
    text = "\n".join(f"<code>{escape(r['code'])}</code> — {r['used']}/{r['max_uses']}" for r in rows)
    buttons = [(f"🗑 {r['code']}", f"del:{r['code']}") for r in rows]
    await c.message.edit_text(text or "Промокодов пока нет.", reply_markup=inline(
        ("➕ Создать", "newpromo"), *buttons, ("⬅️ Назад", "panel")))
    await c.answer()


@router.callback_query(F.data.startswith("del:"))
async def delete_promo(c: CallbackQuery):
    code = c.data.split(":", 1)[1]
    await db.execute("DELETE FROM activations WHERE code=?", (code,))
    await run("DELETE FROM promos WHERE code=?", code)
    await promos(c)


@router.callback_query(F.data == "newpromo")
async def new_promo(c: CallbackQuery, state: FSMContext):
    await state.set_state(Form.new_promo)
    await c.message.answer("Пришли: <code>КОД ЛИМИТ</code>, например <code>VIP2027 10</code>")
    await c.answer()


@router.message(Form.new_promo, F.text, F.from_user.id.in_(ADMINS))
async def save_promo(m: Message, state: FSMContext):
    parts = m.text.upper().split()
    if (len(parts) != 2 or len(parts[0]) > 20 or ":" in parts[0]
            or not parts[1].isdecimal() or not 0 < int(parts[1]) <= 1_000_000):
        return await m.answer("Формат: КОД ЛИМИТ (код до 20 символов, без «:»). /cancel — отмена")
    ok = await run("INSERT OR IGNORE INTO promos(code, max_uses) VALUES(?,?)",
                   parts[0], int(parts[1]))
    if not ok:
        return await m.answer("Такой код уже есть, придумай другой.")
    await state.clear()
    await m.answer("✅ Промокод создан.", reply_markup=panel())


# ---------- Пересылка сообщений (всегда в самом низу) ----------

@router.message(StateFilter(None))
async def relay(m: Message, bot: Bot):
    if m.text and m.text.startswith("/"):
        return await m.answer("Неизвестная команда.")
    uid = m.from_user.id
    d = await open_dialog(uid)
    if not d:
        return await m.answer("Выбери действие в меню 👇", reply_markup=menu(uid))
    if d["status"] == "waiting":
        return await m.answer("⏳ Админ ещё не подключился, подожди.")
    target = d["admin_id"] if uid == d["user_id"] else d["user_id"]
    try:
        # copy_message не показывает отправителя, админы остаются анонимными
        await bot.copy_message(target, m.chat.id, m.message_id)
    except TelegramAPIError:
        return await m.answer("⚠️ Сообщение не доставлено.")
    await db.execute("UPDATE users SET sent=sent+1 WHERE id=?", (uid,))
    await run("UPDATE users SET received=received+1 WHERE id=?", target)


async def main():
    global db
    logging.basicConfig(level=logging.INFO)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript(SCHEMA)
    try:
        await run("CREATE UNIQUE INDEX IF NOT EXISTS one_per_admin "
                  "ON dialogs(admin_id) WHERE status='active'")
    except sqlite3.IntegrityError:
        logging.warning("У админа несколько активных чатов: запускай app.py")
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.message.outer_middleware(UserMiddleware())
    dp.callback_query.outer_middleware(UserMiddleware())
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
