"""Логика напоминаний (без aiogram — можно тестировать отдельно)."""
import datetime as dt
from html import escape
from typing import Optional

from schedule import DAY_NAMES
from storage import Note, Settings


def plural_days(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def when_text(days_left: int) -> str:
    if days_left == 0:
        return "Сегодня"
    if days_left == 1:
        return "Завтра"
    return f"Через {days_left} {plural_days(days_left)}"


def reminder_text(note: Note, days_left: int) -> str:
    d = dt.date.fromisoformat(note.date)
    return (
        f"🔔 <b>{when_text(days_left)}:</b> «{escape(note.text)}»\n"
        f"📚 {escape(note.subject)} · {d:%d.%m} ({DAY_NAMES[d.weekday()].lower()}), {note.lesson} пара"
    )


def due_days(note: Note, s: Settings, now: dt.datetime, sent: set) -> Optional[int]:
    """Сколько дней осталось, если именно сейчас надо отправить напоминание; иначе None."""
    if not s.notify or not note.remind:
        return None
    today = now.date()
    days_left = (dt.date.fromisoformat(note.date) - today).days
    if days_left < 0 or days_left not in s.days or days_left in sent:
        return None
    if now.hour < s.hour:
        return None
    scheduled = dt.datetime.combine(today, dt.time(s.hour), tzinfo=now.tzinfo)
    if note.created_at > scheduled.timestamp():  # заметку создали уже после момента напоминания
        return None
    return days_left
