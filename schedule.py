"""Модуль получения, поиска и форматирования расписания КИПО.

Не зависит от aiogram, поэтому его можно тестировать отдельно от бота.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

from data import GROUPS_LIST, TEACHERS_LIST

PUB_ID = "35ddcc86-1bc0-4f83-ae44-ad3abbeaf4ca"
API_BASE = "https://schedule.mstimetables.ru/api/publications"
CACHE_TTL = 600  # секунд
VERIFY_SSL = False  # как в исходном коде; поставь True, если сертификат сайта у тебя проходит проверку

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Moscow")
except Exception:  # на Windows без tzdata
    TZ = dt.timezone(dt.timedelta(hours=3))

DAY_NAMES = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]


def today() -> dt.date:
    return dt.datetime.now(TZ).date()


# ---------- Единая структура данных ----------
@dataclass
class Lesson:
    weekday: int
    number: int
    start: str
    end: str
    subject: str
    cabinet: str = "—"
    building: str = ""
    teachers: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)

    @classmethod
    def from_api(cls, raw: dict) -> "Lesson":
        cab = raw.get("cabinet") or {}
        building = (cab.get("building") or {}).get("name") or ""
        teachers = [t["fio"] for t in raw.get("teachers") or [] if isinstance(t, dict) and t.get("fio")]
        groups = [
            g["group"]["name"]
            for g in raw.get("unionGroups") or []
            if isinstance(g, dict) and isinstance(g.get("group"), dict) and g["group"].get("name")
        ]
        try:
            number = int(raw.get("lesson") or 0)
        except (TypeError, ValueError):
            number = 0
        return cls(
            weekday=int(raw.get("weekday") or 0),
            number=number,
            start=str(raw.get("startTime") or ""),
            end=str(raw.get("endTime") or ""),
            subject=str((raw.get("subject") or {}).get("name") or "Предмет"),
            cabinet=str(cab.get("name") or "—"),
            building=str(building),
            teachers=teachers,
            groups=groups,
        )

    def key(self) -> tuple:
        return (self.number, self.start, self.subject, self.cabinet)


# ---------- Поиск групп и преподавателей ----------
def norm(text: str) -> str:
    text = text.lower().replace("ё", "е").replace("*", "")
    text = re.sub(r"[\s\u00a0]+", " ", text).strip()
    return text


@dataclass
class Entity:
    """Группа или преподаватель. У преподавателя может быть несколько id (дубли/«звёздочки»)."""
    role: str            # "student" | "teacher"
    name: str
    ids: list[int]

    @property
    def ids_str(self) -> str:
        return ",".join(map(str, self.ids))


def _build_groups() -> list[Entity]:
    return [Entity("student", g["name"], [g["id"]]) for g in GROUPS_LIST if not g["name"].startswith("Мероприятие")]


def _build_teachers() -> list[Entity]:
    merged: dict[str, Entity] = {}
    for t in TEACHERS_LIST:
        fio = t["fio"].replace("*", " ").strip()
        fio = re.sub(r"\s+", " ", fio)
        key = norm(fio)
        if key in merged:
            merged[key].ids.append(t["id"])
        else:
            merged[key] = Entity("teacher", fio, [t["id"]])
    return list(merged.values())


GROUPS = _build_groups()
TEACHERS = _build_teachers()


def search(role: str, query: str, limit: int = 10) -> list[Entity]:
    """Точное совпадение имеет приоритет, затем поиск по вхождению."""
    q = norm(query)
    if not q:
        return []
    pool = GROUPS if role == "student" else TEACHERS
    exact = [e for e in pool if norm(e.name) == q]
    if exact:
        return exact
    if role == "student":  # «26 рис1 9» -> «26-рис1-9»
        q_alt = re.sub(r"[\s_]+", "-", q)
        exact = [e for e in pool if norm(e.name) == q_alt]
        if exact:
            return exact
    found = [e for e in pool if q in norm(e.name)]
    if not found and role == "student":
        found = [e for e in pool if q.replace(" ", "-") in norm(e.name)]
    return found[:limit]


def get_entity(role: str, ids_str: str) -> Optional[Entity]:
    ids = [int(x) for x in ids_str.split(",") if x.strip().isdigit()]
    pool = GROUPS if role == "student" else TEACHERS
    for e in pool:
        if e.ids == ids:
            return e
    return None


# ---------- Загрузка с сайта ----------
_cache: dict[tuple, tuple[float, list[Lesson]]] = {}
_session: Optional[aiohttp.ClientSession] = None


def clear_cache() -> None:
    _cache.clear()


async def close_session() -> None:
    global _session
    if _session and not _session.closed:
        await _session.close()
    _session = None


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(family=socket.AF_INET, ssl=VERIFY_SSL),
            timeout=aiohttp.ClientTimeout(total=15),
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "application/json",
            },
        )
    return _session


async def _fetch_one(role: str, entity_id: int, date: dt.date) -> Optional[list[Lesson]]:
    key = (role, entity_id, date)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    if role == "student":
        url, payload = f"{API_BASE}/group/lessons", {"publicationId": PUB_ID, "groupId": str(entity_id)}
    else:
        url, payload = f"{API_BASE}/teacher/lessons", {"publicationId": PUB_ID, "teacherId": str(entity_id)}
    payload["date"] = date.isoformat()

    for attempt in range(3):
        try:
            async with _get_session().post(url, json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    lessons = [Lesson.from_api(x) for x in (data or {}).get("lessons", []) if isinstance(x, dict)]
                    _cache[key] = (time.time(), lessons)
                    return lessons
                logging.warning("API %s -> HTTP %s", url, resp.status)
        except Exception as e:  # сеть, таймаут, битый JSON
            logging.warning("API error (попытка %d): %r", attempt + 1, e)
        await asyncio.sleep(0.7 * (attempt + 1))
    return None


async def get_day(entity: Entity, date: dt.date) -> Optional[list[Lesson]]:
    """Пары сущности на конкретную дату. None — сайт недоступен."""
    weekday = date.isoweekday()
    if weekday == 7:  # воскресенье: в расписании не бывает
        return []
    results = await asyncio.gather(*[_fetch_one(entity.role, i, date) for i in entity.ids])
    if all(r is None for r in results):
        return None
    unique: dict[tuple, Lesson] = {}
    for res in results:
        for les in res or []:
            if les.weekday != weekday:
                continue
            if les.key() in unique:  # дубль из «звёздочной» записи — объединяем
                old = unique[les.key()]
                old.groups = sorted(set(old.groups) | set(les.groups))
                old.teachers = sorted(set(old.teachers) | set(les.teachers))
            else:
                unique[les.key()] = les
    return sorted(unique.values(), key=lambda l: (l.number, l.start))


# ---------- Форматирование ----------
def format_day(entity: Entity, date: dt.date, lessons: list[Lesson], notes: Optional[dict] = None) -> list[str]:
    """Возвращает список сообщений (каждое ≤ 4096 символов).

    notes: {номер пары: (текст заметки, напоминать ли)} — показываются под парой.
    """
    e = html.escape
    header = (
        f"📌 <b>Расписание: {e(entity.name)}</b>\n"
        f"📅 <b>{DAY_NAMES[date.weekday()]}, {date.strftime('%d.%m.%Y')}</b>\n\n"
    )
    if not lessons:
        return [header + "🏖 <b>Пар нет (отдыхаем).</b>"]

    blocks = []
    for l in lessons:
        b = f"<b>{l.number}. {e(l.subject)}</b>\n"
        if l.start or l.end:
            b += f"⏰ {e(l.start)} – {e(l.end)}\n"
        if l.building:
            b += f"🏢 Корпус: {e(l.building)}\n"
        b += f"📍 Аудитория: {e(l.cabinet)}\n"
        if entity.role == "student":
            b += f"👨‍🏫 {e(', '.join(l.teachers) or '—')}\n"
        else:
            b += f"👥 Группы: {e(', '.join(l.groups) or '—')}\n"
        if notes and l.number in notes:
            text, remind = notes[l.number]
            b += f"📝 <i>{e(text)}</i>{' 🔔' if remind else ''}\n"
        blocks.append(b)

    messages, cur = [], header
    for b in blocks:
        if len(cur) + len(b) + 1 > 3900:
            messages.append(cur.rstrip())
            cur = ""
        cur += b + "\n"
    messages.append(cur.rstrip())
    messages[-1] += "\n\n💡 <i>Нажмите на номер пары ниже, чтобы добавить заметку (ДЗ, КР, экзамен…)</i>"
    return messages
