"""Telegram-бот расписания КИПО (aiogram 3.x).

Запуск:  pip install -r requirements.txt  ->  положить токен в .env (BOT_TOKEN=...)  ->  python main.py
"""
import asyncio
import datetime as dt
import html
import logging
import math
import os
import re
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup, TelegramObject)

import reminders
import schedule as sch
import storage


# ---------- НАСТРОЙКИ ----------
def load_env(path: str = ".env") -> None:
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    sys.exit("Не задан BOT_TOKEN. Создай файл .env со строкой BOT_TOKEN=токен_от_BotFather")

# Если Telegram заблокирован, а VPN не системный: PROXY_URL=socks5://127.0.0.1:10808 в .env
PROXY_URL = os.getenv("PROXY_URL")
PHOTO_URL = "https://kipo-ug.ru/upload/s3/447/8/447814b7e21a221469e38f9754f7a605.jpg"
FLOOD_LIMIT, FLOOD_WINDOW = 10, 30   # не более 10 действий за 30 секунд
NOTE_MAX = 120                       # максимум символов в заметке
GROUPS_PER_PAGE = 24                 # групп на одной странице меню

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
dp = Dispatcher()


# ---------- АНТИФЛУД ----------
class ThrottlingMiddleware(BaseMiddleware):
    def __init__(self) -> None:
        self.stamps: Dict[int, list] = {}

    async def __call__(self, handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: Dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        if not user:
            return await handler(event, data)
        now = time.time()
        stamps = [t for t in self.stamps.get(user.id, []) if now - t < FLOOD_WINDOW]
        if len(stamps) >= FLOOD_LIMIT:
            self.stamps[user.id] = stamps
            text = f"⚠️ Слишком часто! Подождите {FLOOD_WINDOW} секунд."
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            elif isinstance(event, Message):
                await event.answer(text)
            return
        stamps.append(now)
        self.stamps[user.id] = stamps
        return await handler(event, data)


dp.message.middleware(ThrottlingMiddleware())
dp.callback_query.middleware(ThrottlingMiddleware())


class Form(StatesGroup):
    waiting_input = State()  # ждём название группы / фамилию преподавателя
    waiting_note = State()   # ждём текст заметки к паре


# ---------- КЛАВИАТУРЫ ----------
BTN_STUDENT, BTN_TEACHER = "👨‍🎓 Я студент", "👨‍🏫 Я преподаватель"
BTN_TODAY, BTN_TOMORROW = "📅 Сегодня", "📅 Завтра"
BTN_OTHER, BTN_NOTES = "📆 Другой день", "📝 Мои заметки"
BTN_SAVE, BTN_NOTIFY = "💾 Сохранить свою группу", "🔔 Уведомления"
BTN_CHANGE, BTN_BACK = "🔄 Сменить роль / поиск", "🔙 Назад"


def role_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_STUDENT)], [KeyboardButton(text=BTN_TEACHER)]],
                               resize_keyboard=True, input_field_placeholder="Выберите вашу роль...")


def back_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_BACK)]], resize_keyboard=True)


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_TODAY), KeyboardButton(text=BTN_TOMORROW)],
                  [KeyboardButton(text=BTN_OTHER), KeyboardButton(text=BTN_NOTES)],
                  [KeyboardButton(text=BTN_SAVE), KeyboardButton(text=BTN_NOTIFY)],
                  [KeyboardButton(text=BTN_CHANGE)]],
        resize_keyboard=True)


def days_kb(date: dt.date, lessons: Optional[list] = None, noted: frozenset = frozenset()) -> InlineKeyboardMarkup:
    """Кнопки пар (для заметок), дни недели и переключение недель."""
    rows = []
    nums = sorted({l.number for l in lessons or [] if l.number > 0})
    btns = [InlineKeyboardButton(text=f"{'📌' if n in noted else '📝'} {n}",
                                 callback_data=f"n:{date.isoformat()}:{n}") for n in nums]
    for i in range(0, len(btns), 4):
        rows.append(btns[i:i + 4])
    monday = date - dt.timedelta(days=date.weekday())
    week = []
    for i in range(6):
        d = monday + dt.timedelta(days=i)
        mark = "•" if d == date else ""
        week.append(InlineKeyboardButton(text=f"{mark}{sch.DAY_SHORT[i]} {d.day}{mark}",
                                         callback_data=f"d:{d.isoformat()}"))
    rows += [week[:3], week[3:], [
        InlineKeyboardButton(text="◀ Неделя", callback_data=f"d:{(date - dt.timedelta(days=7)).isoformat()}"),
        InlineKeyboardButton(text="Сегодня", callback_data=f"d:{sch.today().isoformat()}"),
        InlineKeyboardButton(text="Неделя ▶", callback_data=f"d:{(date + dt.timedelta(days=7)).isoformat()}"),
    ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- ОБЩАЯ ЛОГИКА ----------
def current_entity(chat_id: int) -> Optional[sch.Entity]:
    saved = storage.load_choice(chat_id)
    return sch.get_entity(*saved) if saved else None


def ekey(entity: sch.Entity) -> str:
    return f"{entity.role}:{entity.ids_str}"


async def safe_edit(message: Message, text: str, kb: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        await message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def send_day(message: Message, entity: sch.Entity, date: dt.date, edit: bool = False) -> None:
    lessons = await sch.get_day(entity, date)
    if lessons is None:
        chunks = ["😔 Не удалось получить данные с сервера КИПО. Попробуйте чуть позже."]
        kb = days_kb(date)
    else:
        notes = storage.notes_for_day(message.chat.id, ekey(entity), date.isoformat())
        view = {n: (x.text, x.remind) for n, x in notes.items()}
        chunks = sch.format_day(entity, date, lessons, view)
        kb = days_kb(date, lessons, frozenset(notes))
    if edit and len(chunks) == 1:
        return await safe_edit(message, chunks[0], kb)
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, reply_markup=kb if i == len(chunks) - 1 else None)


async def need_choice(message: Message) -> None:
    await message.answer("Сначала выберите, кто вы:", reply_markup=role_kb())


async def show_for_offset(message: Message, offset: int) -> None:
    entity = current_entity(message.chat.id)
    if not entity:
        return await need_choice(message)
    await send_day(message, entity, sch.today() + dt.timedelta(days=offset))


async def finish_choice(message: Message, entity: sch.Entity) -> None:
    storage.save_choice(message.chat.id, entity.role, entity.ids_str)
    kind = "Группа" if entity.role == "student" else "Преподаватель"
    await message.answer(f"✅ {kind}: <b>{html.escape(entity.name)}</b> — запомнил.", reply_markup=main_kb())
    await send_day(message, entity, sch.today())


async def apply_query(message: Message, state: FSMContext, role: str, query: str) -> None:
    results = sch.search(role, query)
    if not results:
        hint = "Пример: 26-РИС1-9" if role == "student" else "Введите фамилию, например: Иванова"
        await message.answer(f"Ничего не найдено. Проверьте правильность ввода.\n{hint}", reply_markup=back_kb())
        await state.set_state(Form.waiting_input)
        await state.update_data(role=role)
        return
    if len(results) == 1:
        await state.clear()
        return await finish_choice(message, results[0])
    buttons = [[InlineKeyboardButton(text=e.name, callback_data=f"p:{role[0]}:{e.ids_str}")] for e in results]
    await message.answer("Нашлось несколько вариантов, выберите нужный:",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await state.set_state(Form.waiting_input)
    await state.update_data(role=role)


async def ask_input(message: Message, state: FSMContext, role: str) -> None:
    await state.set_state(Form.waiting_input)
    await state.update_data(role=role)
    if role == "student":
        await message.answer("Напиши номер своей группы (пример: 26-РИС1-9 или 25-ЗУ-11):", reply_markup=back_kb())
    else:
        await message.answer("Введите вашу фамилию:", reply_markup=back_kb())


# ---------- МЕНЮ ВЫБОРА ГРУППЫ ПО ГОДАМ ----------
def groups_by_year() -> Dict[str, list]:
    result: Dict[str, list] = {}
    for g in sch.GROUPS:
        m = re.match(r"^(\d{2})-", g.name)
        result.setdefault(m.group(1) if m else "xx", []).append(g)
    for lst in result.values():
        lst.sort(key=lambda e: e.name)
    return result


BY_YEAR = groups_by_year()


def years_kb() -> InlineKeyboardMarkup:
    years = sorted(y for y in BY_YEAR if y != "xx") + (["xx"] if "xx" in BY_YEAR else [])
    btns = [InlineKeyboardButton(text=("Другие" if y == "xx" else f"🎓 {y} год"), callback_data=f"yr:{y}:0")
            for y in years]
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    rows.append([InlineKeyboardButton(text="⌨️ Ввести вручную", callback_data="man")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def groups_kb(year: str, page: int) -> InlineKeyboardMarkup:
    items = BY_YEAR.get(year, [])
    pages = max(1, math.ceil(len(items) / GROUPS_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * GROUPS_PER_PAGE:(page + 1) * GROUPS_PER_PAGE]
    btns = [InlineKeyboardButton(text=e.name, callback_data=f"p:s:{e.ids_str}") for e in chunk]
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀", callback_data=f"yr:{year}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶", callback_data=f"yr:{year}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="⬅️ К годам", callback_data="yrs"),
                 InlineKeyboardButton(text="⌨️ Вручную", callback_data="man")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


YEARS_TEXT = ("🎓 <b>Выберите год набора</b> — это первые цифры вашей группы "
              "(например, у 25-РИС1-9 это <b>25</b>):")


async def show_years(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(YEARS_TEXT, reply_markup=years_kb())


# ---------- ЗАМЕТКИ ----------
def parse_dn(data: str) -> Optional[tuple]:
    """'n:2026-12-09:2' -> (date, 2)"""
    try:
        _, d, n = data.split(":", 2)
        return dt.date.fromisoformat(d), int(n)
    except ValueError:
        return None


async def lesson_subject(entity: sch.Entity, date: dt.date, num: int) -> Optional[str]:
    lessons = await sch.get_day(entity, date)
    for l in lessons or []:
        if l.number == num:
            return l.subject
    return None


async def render_card(chat_id: int, entity: sch.Entity, date: dt.date, num: int) -> Optional[tuple]:
    note = storage.get_note(chat_id, ekey(entity), date.isoformat(), num)
    subject = note.subject if note else await lesson_subject(entity, date, num)
    if not subject:
        return None
    e = html.escape
    text = f"📌 <b>{e(subject)}</b>\n📅 {sch.DAY_NAMES[date.weekday()]}, {date:%d.%m.%Y} · {num} пара\n\n"
    rows = []
    if note:
        text += f"📝 {e(note.text)}\n\n🔔 Напоминания: {'включены' if note.remind else 'выключены'}"
        rows.append([InlineKeyboardButton(text="✏️ Изменить заметку", callback_data=f"ne:{date.isoformat()}:{num}")])
        rows.append([
            InlineKeyboardButton(text="🔕 Выкл. напоминания" if note.remind else "🔔 Вкл. напоминания",
                                 callback_data=f"nr:{date.isoformat()}:{num}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"nd:{date.isoformat()}:{num}")])
    else:
        text += "Заметки пока нет."
        rows.append([InlineKeyboardButton(text="➕ Добавить заметку", callback_data=f"ne:{date.isoformat()}:{num}")])
    rows.append([InlineKeyboardButton(text="⬅️ К расписанию", callback_data=f"d:{date.isoformat()}")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def remind_summary(s: storage.Settings) -> str:
    if not s.notify or not s.days:
        return ""
    parts = ", ".join(DAY_LABEL[d] for d in sorted(s.days, reverse=True))
    return f"\n🔔 Напомню: {parts} в {s.hour:02d}:00 (МСК)."


# ---------- НАСТРОЙКИ УВЕДОМЛЕНИЙ ----------
DAY_LABEL = {7: "за 7 дней", 3: "за 3 дня", 1: "за 1 день", 0: "в день события"}
HOURS = (7, 9, 12, 18)


def settings_text(s: storage.Settings) -> str:
    days = ", ".join(DAY_LABEL[d] for d in sorted(s.days, reverse=True)) or "ничего не выбрано"
    return (f"🔔 <b>Уведомления о заметках:</b> {'включены' if s.notify else 'выключены'}\n"
            f"Напоминаю: {days}\nВремя: {s.hour:02d}:00 (МСК)\n\n"
            "Напоминания приходят по заметкам, у которых включён 🔔 (по умолчанию он включён).")


def settings_kb(s: storage.Settings) -> InlineKeyboardMarkup:
    def mark(on: bool) -> str:
        return "✅" if on else "⬜"
    rows = [[InlineKeyboardButton(text="🔕 Выключить всё" if s.notify else "🔔 Включить", callback_data="s:on")]]
    toggles = [InlineKeyboardButton(text=f"{mark(d in s.days)} {DAY_LABEL[d]}", callback_data=f"s:d:{d}")
               for d in (7, 3, 1, 0)]
    rows += [toggles[:2], toggles[2:]]
    rows.append([InlineKeyboardButton(text=f"{'•' if h == s.hour else ''}{h:02d}:00{'•' if h == s.hour else ''}",
                                      callback_data=f"s:h:{h}") for h in HOURS])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- КОМАНДЫ ----------
@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    entity = current_entity(message.chat.id)
    name = html.escape(message.from_user.first_name or "студент")
    if entity:
        await message.answer(f"👋 С возвращением, {name}!\nВаш выбор: <b>{html.escape(entity.name)}</b>",
                             reply_markup=main_kb())
        return await send_day(message, entity, sch.today())
    text = f"👋 Привет, {name}! Ты попал в бота — расписание КИПО.\n\nВыбери на кнопку ниже, кто ты:"
    try:
        await message.answer_photo(photo=PHOTO_URL, caption=text, reply_markup=role_kb())
    except Exception:
        await message.answer(text, reply_markup=role_kb())


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>Что умеет бот:</b>\n"
        "• расписание группы или преподавателя на любой день\n"
        "• 📝 заметки к парам (ДЗ, КР, экзамен…) — нажмите на номер пары под расписанием\n"
        "• 🔔 напоминания о заметках заранее (настраиваются в /settings)\n\n"
        "<b>Команды:</b>\n"
        "/group [группа] — выбрать группу (без параметра — меню по годам)\n"
        "/teacher [фамилия] — выбрать преподавателя\n"
        "/today, /tomorrow — сегодня, завтра\n"
        "/day [день] — например <code>/day среда</code>\n"
        "/notes — ближайшие заметки\n"
        "/settings — настройки уведомлений\n"
        "/update — сбросить кэш и загрузить свежие данные\n"
        "/cancel — отменить ввод заметки\n"
        "/me — что сейчас выбрано")


@dp.message(Command("group"))
async def cmd_group(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    if command.args:
        return await apply_query(message, state, "student", command.args)
    await show_years(message, state)


@dp.message(Command("teacher"))
async def cmd_teacher(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    if command.args:
        return await apply_query(message, state, "teacher", command.args)
    await ask_input(message, state, "teacher")


@dp.message(Command("today"))
async def cmd_today(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_for_offset(message, 0)


@dp.message(Command("tomorrow"))
async def cmd_tomorrow(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_for_offset(message, 1)


def date_for_day_name(text: str) -> Optional[dt.date]:
    names = [n.lower() for n in sch.DAY_NAMES]
    t = text.strip().lower()
    if t not in names:
        return None
    today = sch.today()
    monday = today - dt.timedelta(days=today.weekday())
    if today.isoweekday() == 7:  # в воскресенье «понедельник» — уже следующий
        monday += dt.timedelta(days=7)
    return monday + dt.timedelta(days=names.index(t))


@dp.message(Command("day"))
async def cmd_day(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    entity = current_entity(message.chat.id)
    if not entity:
        return await need_choice(message)
    date = date_for_day_name(command.args or "")
    if not date:
        return await message.answer("Выберите день:", reply_markup=days_kb(sch.today()))
    await send_day(message, entity, date)


@dp.message(Command("update"))
async def cmd_update(message: Message, state: FSMContext) -> None:
    await state.clear()
    sch.clear_cache()
    entity = current_entity(message.chat.id)
    await message.answer("🔄 Кэш сброшен, данные будут загружены заново.")
    if entity:
        await send_day(message, entity, sch.today())


@dp.message(Command("me"))
async def cmd_me(message: Message) -> None:
    entity = current_entity(message.chat.id)
    if not entity:
        return await need_choice(message)
    kind = "Группа" if entity.role == "student" else "Преподаватель"
    await message.answer(f"{kind}: <b>{html.escape(entity.name)}</b>")


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_kb() if current_entity(message.chat.id) else role_kb())


async def show_notes(message: Message, state: FSMContext) -> None:
    await state.clear()
    entity = current_entity(message.chat.id)
    if not entity:
        return await need_choice(message)
    notes = storage.upcoming_notes(message.chat.id, ekey(entity), sch.today().isoformat())
    if not notes:
        return await message.answer("📝 Ближайших заметок нет.\n\nОткройте расписание и нажмите на номер пары "
                                    "под ним, чтобы добавить заметку (ДЗ, КР, экзамен…).")
    e = html.escape
    lines = ["📝 <b>Ближайшие заметки:</b>\n"]
    btns = []
    for n in notes:
        d = dt.date.fromisoformat(n.date)
        lines.append(f"<b>{d:%d.%m} ({sch.DAY_SHORT[d.weekday()] if d.weekday() < 6 else 'Вс'}), {n.lesson} пара · "
                     f"{e(n.subject)}</b>\n{e(n.text)}{' 🔔' if n.remind else ''}\n")
        btns.append(InlineKeyboardButton(text=f"{d:%d.%m} · {n.lesson} пара", callback_data=f"n:{n.date}:{n.lesson}"))
    kb = InlineKeyboardMarkup(inline_keyboard=[btns[i:i + 2] for i in range(0, len(btns), 2)])
    await message.answer("\n".join(lines), reply_markup=kb)


@dp.message(Command("notes"))
async def cmd_notes(message: Message, state: FSMContext) -> None:
    await show_notes(message, state)


async def show_settings(message: Message, state: FSMContext) -> None:
    await state.clear()
    s = storage.get_settings(message.chat.id)
    await message.answer(settings_text(s), reply_markup=settings_kb(s))


@dp.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext) -> None:
    await show_settings(message, state)


# ---------- КНОПКИ МЕНЮ ----------
@dp.message(F.text == BTN_STUDENT)
async def btn_student(message: Message, state: FSMContext) -> None:
    await show_years(message, state)


@dp.message(F.text == BTN_SAVE)
async def btn_save(message: Message, state: FSMContext) -> None:
    await show_years(message, state)


@dp.message(F.text == BTN_TEACHER)
async def btn_teacher(message: Message, state: FSMContext) -> None:
    await ask_input(message, state, "teacher")


@dp.message(F.text == BTN_TODAY)
async def btn_today(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_for_offset(message, 0)


@dp.message(F.text == BTN_TOMORROW)
async def btn_tomorrow(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_for_offset(message, 1)


@dp.message(F.text == BTN_OTHER)
async def btn_other(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not current_entity(message.chat.id):
        return await need_choice(message)
    await message.answer("Выберите день:", reply_markup=days_kb(sch.today()))


@dp.message(F.text == BTN_NOTES)
async def btn_notes(message: Message, state: FSMContext) -> None:
    await show_notes(message, state)


@dp.message(F.text == BTN_NOTIFY)
async def btn_notify(message: Message, state: FSMContext) -> None:
    await show_settings(message, state)


@dp.message(F.text == BTN_CHANGE)
async def btn_change(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Кто вы?", reply_markup=role_kb())


@dp.message(F.text == BTN_BACK)
async def btn_back(message: Message, state: FSMContext) -> None:
    await cmd_start(message, state)


# ---------- ВВОД ТЕКСТА В СОСТОЯНИЯХ ----------
@dp.message(Form.waiting_input, F.text)
async def process_input(message: Message, state: FSMContext) -> None:
    role = (await state.get_data()).get("role", "student")
    await apply_query(message, state, role, message.text)


@dp.message(Form.waiting_note, F.text)
async def process_note(message: Message, state: FSMContext) -> None:
    entity = current_entity(message.chat.id)
    data = await state.get_data()
    if not entity or "date" not in data:
        await state.clear()
        return await message.answer("Что-то пошло не так, попробуйте ещё раз с расписания.", reply_markup=main_kb())
    text = re.sub(r"\s+", " ", message.text).strip()
    if len(text) > NOTE_MAX:
        return await message.answer(f"Слишком длинно: {len(text)} из {NOTE_MAX} символов. Сократите, пожалуйста, "
                                    "и отправьте ещё раз (или /cancel).")
    date = dt.date.fromisoformat(data["date"])
    storage.save_note(message.chat.id, ekey(entity), data["date"], int(data["num"]), data["subject"], text)
    await state.clear()
    extra = remind_summary(storage.get_settings(message.chat.id)) if date > sch.today() else ""
    await message.answer(f"✅ Заметка сохранена.{extra}", reply_markup=main_kb())
    await send_day(message, entity, date)


# ---------- ТЕКСТ БЕЗ СОСТОЯНИЯ: название дня недели ----------
@dp.message(F.text)
async def fallback_text(message: Message) -> None:
    entity = current_entity(message.chat.id)
    if not entity:
        return await need_choice(message)
    date = date_for_day_name(message.text)
    if date:
        return await send_day(message, entity, date)
    await message.answer("Не понял 🤔 Используйте кнопки меню или /help.", reply_markup=main_kb())


# ---------- INLINE-КНОПКИ ----------
@dp.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


@dp.callback_query(F.data.startswith("d:"))
async def cb_day(call: CallbackQuery) -> None:
    entity = current_entity(call.message.chat.id)
    if not entity:
        return await call.answer("Сначала выберите группу или преподавателя", show_alert=True)
    try:
        date = dt.date.fromisoformat(call.data[2:])
    except ValueError:
        return await call.answer()
    await call.answer()
    await send_day(call.message, entity, date, edit=True)


@dp.callback_query(F.data.startswith("p:"))
async def cb_pick(call: CallbackQuery, state: FSMContext) -> None:
    _, r, ids = call.data.split(":", 2)
    role = "student" if r == "s" else "teacher"
    entity = sch.get_entity(role, ids)
    if not entity:
        return await call.answer("Вариант устарел, попробуйте поиск заново", show_alert=True)
    await call.answer()
    await state.clear()
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await finish_choice(call.message, entity)


@dp.callback_query(F.data.startswith("yr:"))
async def cb_year(call: CallbackQuery) -> None:
    try:
        _, year, page = call.data.split(":")
        page = int(page)
    except ValueError:
        return await call.answer()
    if year not in BY_YEAR:
        return await call.answer("Такого года нет", show_alert=True)
    await call.answer()
    title = "Другие" if year == "xx" else f"{year} год"
    await safe_edit(call.message, f"🎓 <b>{title}</b> — выберите свою группу:", groups_kb(year, page))


@dp.callback_query(F.data == "yrs")
async def cb_years(call: CallbackQuery) -> None:
    await call.answer()
    await safe_edit(call.message, YEARS_TEXT, years_kb())


@dp.callback_query(F.data == "man")
async def cb_manual(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await ask_input(call.message, state, "student")


# --- заметки ---
@dp.callback_query(F.data.startswith("n:"))
async def cb_note_open(call: CallbackQuery) -> None:
    entity = current_entity(call.message.chat.id)
    parsed = parse_dn(call.data)
    if not entity or not parsed:
        return await call.answer("Сначала выберите группу или преподавателя", show_alert=True)
    card = await render_card(call.message.chat.id, entity, *parsed)
    if not card:
        return await call.answer("Не удалось найти эту пару (расписание могло измениться)", show_alert=True)
    await call.answer()
    await safe_edit(call.message, *card)


@dp.callback_query(F.data.startswith("ne:"))
async def cb_note_edit(call: CallbackQuery, state: FSMContext) -> None:
    entity = current_entity(call.message.chat.id)
    parsed = parse_dn(call.data)
    if not entity or not parsed:
        return await call.answer()
    date, num = parsed
    note = storage.get_note(call.message.chat.id, ekey(entity), date.isoformat(), num)
    subject = note.subject if note else await lesson_subject(entity, date, num)
    if not subject:
        return await call.answer("Не удалось найти эту пару", show_alert=True)
    await call.answer()
    await state.set_state(Form.waiting_note)
    await state.update_data(date=date.isoformat(), num=num, subject=subject)
    prompt = (f"✏️ Напишите заметку к паре «{html.escape(subject)}» ({date:%d.%m}, {num} пара) — "
              f"любой текст до {NOTE_MAX} символов.")
    if note:
        prompt += f"\n\nСейчас: {html.escape(note.text)}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖ Отмена", callback_data="nc")]])
    await call.message.answer(prompt, reply_markup=kb)


@dp.callback_query(F.data == "nc")
async def cb_note_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.answer()
    await safe_edit(call.message, "Отменено.")


@dp.callback_query(F.data.startswith("nr:"))
async def cb_note_remind(call: CallbackQuery) -> None:
    entity = current_entity(call.message.chat.id)
    parsed = parse_dn(call.data)
    if not entity or not parsed:
        return await call.answer()
    note = storage.get_note(call.message.chat.id, ekey(entity), parsed[0].isoformat(), parsed[1])
    if note:
        storage.toggle_remind(note.id)
    card = await render_card(call.message.chat.id, entity, *parsed)
    await call.answer()
    if card:
        await safe_edit(call.message, *card)


@dp.callback_query(F.data.startswith("nd:"))
async def cb_note_delete(call: CallbackQuery) -> None:
    entity = current_entity(call.message.chat.id)
    parsed = parse_dn(call.data)
    if not entity or not parsed:
        return await call.answer()
    note = storage.get_note(call.message.chat.id, ekey(entity), parsed[0].isoformat(), parsed[1])
    if note:
        storage.delete_note(note.id)
    await call.answer("Заметка удалена")
    await send_day(call.message, entity, parsed[0], edit=True)


# --- настройки уведомлений ---
@dp.callback_query(F.data.startswith("s:"))
async def cb_settings(call: CallbackQuery) -> None:
    chat_id = call.message.chat.id
    s = storage.get_settings(chat_id)
    parts = call.data.split(":")
    try:
        if parts[1] == "on":
            s.notify = not s.notify
        elif parts[1] == "d":
            d = int(parts[2])
            days = set(s.days)
            days.symmetric_difference_update({d})
            s.days = tuple(sorted(days, reverse=True))
        elif parts[1] == "h":
            s.hour = int(parts[2])
    except (ValueError, IndexError):
        return await call.answer()
    storage.save_settings(chat_id, s)
    await call.answer()
    await safe_edit(call.message, settings_text(s), settings_kb(s))


# ---------- ФОНОВАЯ РАССЫЛКА НАПОМИНАНИЙ ----------
async def send_due_reminders(bot: Bot) -> None:
    now = dt.datetime.now(sch.TZ)
    for note, s in storage.active_notes(now.date().isoformat()):
        days_left = reminders.due_days(note, s, now, storage.sent_days(note.id))
        if days_left is None:
            continue
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📅 Открыть день", callback_data=f"d:{note.date}")]])
        try:
            await bot.send_message(note.chat_id, reminders.reminder_text(note, days_left), reply_markup=kb)
            storage.mark_sent(note.id, days_left)
        except TelegramForbiddenError:  # пользователь заблокировал бота — больше не пытаемся
            storage.mark_sent(note.id, days_left)
        except Exception as e:  # сеть и т.п. — повторим на следующей минуте
            logging.warning("Не удалось отправить напоминание: %r", e)
        await asyncio.sleep(0.05)


async def reminder_loop(bot: Bot) -> None:
    last_cleanup = None
    while True:
        try:
            today = sch.today()
            if last_cleanup != today:  # раз в сутки удаляем заметки старше 90 дней
                storage.cleanup_old((today - dt.timedelta(days=90)).isoformat())
                last_cleanup = today
            await send_due_reminders(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка в цикле напоминаний")
        await asyncio.sleep(60)


# ---------- ЗАПУСК ----------
async def main() -> None:
    storage.init_db()
    session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else AiohttpSession()
    if os.getenv("TG_INSECURE_SSL") == "1":  # только для теста: что-то на пути подменяет сертификат Telegram
        session._connector_init["ssl"] = False
        logging.warning("Проверка SSL для Telegram отключена (TG_INSECURE_SSL=1)")
    bot = Bot(token=BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands([
        BotCommand(command="today", description="Расписание на сегодня"),
        BotCommand(command="tomorrow", description="Расписание на завтра"),
        BotCommand(command="day", description="Расписание на день недели"),
        BotCommand(command="notes", description="Мои заметки"),
        BotCommand(command="settings", description="Уведомления"),
        BotCommand(command="group", description="Выбрать группу"),
        BotCommand(command="teacher", description="Выбрать преподавателя"),
        BotCommand(command="update", description="Обновить данные"),
        BotCommand(command="help", description="Справка"),
    ])
    reminder_task = asyncio.create_task(reminder_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        await sch.close_session()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
