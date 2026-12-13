"""Хранилище (sqlite3): выбор пользователя, заметки к парам, настройки уведомлений."""
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

DB_PATH = "users.db"


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db() -> None:
    with _db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY, role TEXT NOT NULL, entity_ids TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS user_settings (
                chat_id INTEGER PRIMARY KEY,
                notify INTEGER NOT NULL DEFAULT 1,
                remind_days TEXT NOT NULL DEFAULT '3,1',
                remind_hour INTEGER NOT NULL DEFAULT 9);
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                entity TEXT NOT NULL,
                date TEXT NOT NULL,
                lesson INTEGER NOT NULL,
                subject TEXT NOT NULL,
                text TEXT NOT NULL,
                remind INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                UNIQUE(chat_id, entity, date, lesson));
            CREATE TABLE IF NOT EXISTS notes_sent (
                note_id INTEGER NOT NULL, days_before INTEGER NOT NULL,
                PRIMARY KEY(note_id, days_before));
            """
        )


# ---------- выбор группы / преподавателя ----------
def save_choice(chat_id: int, role: str, entity_ids: str) -> None:
    with _db() as c:
        c.execute(
            "INSERT INTO users(chat_id, role, entity_ids) VALUES(?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET role=excluded.role, entity_ids=excluded.entity_ids",
            (chat_id, role, entity_ids),
        )


def load_choice(chat_id: int) -> Optional[tuple[str, str]]:
    with _db() as c:
        row = c.execute("SELECT role, entity_ids FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    return (row["role"], row["entity_ids"]) if row else None


def delete_choice(chat_id: int) -> None:
    with _db() as c:
        c.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))


# ---------- настройки уведомлений ----------
@dataclass
class Settings:
    notify: bool = True
    days: tuple = (3, 1)
    hour: int = 9


def get_settings(chat_id: int) -> Settings:
    with _db() as c:
        row = c.execute("SELECT * FROM user_settings WHERE chat_id=?", (chat_id,)).fetchone()
    return _settings(row) if row else Settings()


def _settings(row: sqlite3.Row) -> Settings:
    days = tuple(int(x) for x in row["remind_days"].split(",") if x.strip().isdigit())
    return Settings(bool(row["notify"]), days, int(row["remind_hour"]))


def save_settings(chat_id: int, s: Settings) -> None:
    with _db() as c:
        c.execute(
            "INSERT INTO user_settings(chat_id, notify, remind_days, remind_hour) VALUES(?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET notify=excluded.notify, "
            "remind_days=excluded.remind_days, remind_hour=excluded.remind_hour",
            (chat_id, int(s.notify), ",".join(map(str, sorted(s.days, reverse=True))), s.hour),
        )


# ---------- заметки ----------
@dataclass
class Note:
    id: int
    chat_id: int
    entity: str
    date: str       # YYYY-MM-DD
    lesson: int
    subject: str
    text: str
    remind: bool
    created_at: float


def _note(row: sqlite3.Row) -> Note:
    return Note(row["id"], row["chat_id"], row["entity"], row["date"], row["lesson"],
                row["subject"], row["text"], bool(row["remind"]), row["created_at"])


def save_note(chat_id: int, entity: str, date: str, lesson: int, subject: str, text: str) -> None:
    """Создаёт заметку или обновляет текст существующей (флаг напоминаний и время создания не меняются)."""
    with _db() as c:
        c.execute(
            "INSERT INTO notes(chat_id, entity, date, lesson, subject, text, remind, created_at) "
            "VALUES(?,?,?,?,?,?,1,?) "
            "ON CONFLICT(chat_id, entity, date, lesson) DO UPDATE SET text=excluded.text, subject=excluded.subject",
            (chat_id, entity, date, lesson, subject, text, time.time()),
        )


def get_note(chat_id: int, entity: str, date: str, lesson: int) -> Optional[Note]:
    with _db() as c:
        row = c.execute(
            "SELECT * FROM notes WHERE chat_id=? AND entity=? AND date=? AND lesson=?",
            (chat_id, entity, date, lesson),
        ).fetchone()
    return _note(row) if row else None


def notes_for_day(chat_id: int, entity: str, date: str) -> dict[int, Note]:
    with _db() as c:
        rows = c.execute(
            "SELECT * FROM notes WHERE chat_id=? AND entity=? AND date=?", (chat_id, entity, date)
        ).fetchall()
    return {r["lesson"]: _note(r) for r in rows}


def upcoming_notes(chat_id: int, entity: str, from_date: str, limit: int = 15) -> list[Note]:
    with _db() as c:
        rows = c.execute(
            "SELECT * FROM notes WHERE chat_id=? AND entity=? AND date>=? ORDER BY date, lesson LIMIT ?",
            (chat_id, entity, from_date, limit),
        ).fetchall()
    return [_note(r) for r in rows]


def toggle_remind(note_id: int) -> None:
    with _db() as c:
        c.execute("UPDATE notes SET remind = 1 - remind WHERE id=?", (note_id,))


def delete_note(note_id: int) -> None:
    with _db() as c:
        c.execute("DELETE FROM notes_sent WHERE note_id=?", (note_id,))
        c.execute("DELETE FROM notes WHERE id=?", (note_id,))


def cleanup_old(before_date: str) -> None:
    with _db() as c:
        c.execute("DELETE FROM notes_sent WHERE note_id IN (SELECT id FROM notes WHERE date<?)", (before_date,))
        c.execute("DELETE FROM notes WHERE date<?", (before_date,))


# ---------- для рассылки напоминаний ----------
def active_notes(from_date: str) -> list[tuple[Note, Settings]]:
    with _db() as c:
        rows = c.execute(
            "SELECT n.*, COALESCE(s.notify,1) AS s_notify, COALESCE(s.remind_days,'3,1') AS remind_days, "
            "COALESCE(s.remind_hour,9) AS remind_hour FROM notes n "
            "LEFT JOIN user_settings s ON s.chat_id=n.chat_id WHERE n.remind=1 AND n.date>=?",
            (from_date,),
        ).fetchall()
    out = []
    for r in rows:
        days = tuple(int(x) for x in r["remind_days"].split(",") if x.strip().isdigit())
        out.append((_note(r), Settings(bool(r["s_notify"]), days, int(r["remind_hour"]))))
    return out


def sent_days(note_id: int) -> set[int]:
    with _db() as c:
        rows = c.execute("SELECT days_before FROM notes_sent WHERE note_id=?", (note_id,)).fetchall()
    return {r["days_before"] for r in rows}


def mark_sent(note_id: int, days_before: int) -> None:
    with _db() as c:
        c.execute("INSERT OR IGNORE INTO notes_sent(note_id, days_before) VALUES(?,?)", (note_id, days_before))