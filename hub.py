"""Спільна база ботів на телефоні: статистика використання і звернення в підтримку.

Один файл SQLite (за замовчуванням /root/bots/.hub/hub.db) пишуть усі боти, створені з
шаблону, а читає адмін-бот. Тека .hub починається з крапки, тому runner її ігнорує.
Цей файл копіюється в кожен новий бот разом із шаблоном, тож він має бути самодостатнім
(лише stdlib). Помилки бази не повинні ламати бота: функції запису їх ковтають.
"""
import contextlib
import logging
import os
import sqlite3
import time

log = logging.getLogger("hub")

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    bot TEXT NOT NULL, day TEXT NOT NULL, user_id INTEGER NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bot, day, user_id)
);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    bot TEXT NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER, user_name TEXT,
    text TEXT NOT NULL, created INTEGER NOT NULL,
    forwarded INTEGER NOT NULL DEFAULT 0, answered INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ticket_msgs (
    admin_chat INTEGER NOT NULL, msg_id INTEGER NOT NULL, ticket_id INTEGER NOT NULL,
    PRIMARY KEY (admin_chat, msg_id)
);
"""


def db_path() -> str:
    return os.environ.get("HUB_DB") or os.path.join(
        os.environ.get("BOTS_DIR", "/root/bots"), ".hub", "hub.db")


@contextlib.contextmanager
def connect():
    """З'єднання на одну операцію: commit у кінці (rollback при помилці), потім close."""
    path = db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=5)
    try:
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA)
        with con:
            yield con
    finally:
        con.close()


def _day(offset_days: int = 0) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - offset_days * 86400))


def record(bot: str, user_id: int) -> None:
    """Рахує одне повідомлення користувача для статистики."""
    try:
        with connect() as con:
            con.execute(
                "INSERT INTO usage (bot, day, user_id, messages) VALUES (?, ?, ?, 1) "
                "ON CONFLICT (bot, day, user_id) DO UPDATE SET messages = messages + 1",
                (bot, _day(), user_id))
    except sqlite3.Error as e:
        log.warning("hub.record: %s", e)


def add_ticket(bot: str, chat_id: int, user_id: int | None, user_name: str, text: str) -> int | None:
    try:
        with connect() as con:
            cur = con.execute(
                "INSERT INTO tickets (bot, chat_id, user_id, user_name, text, created) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (bot, chat_id, user_id, user_name, text, int(time.time())))
            return cur.lastrowid
    except sqlite3.Error as e:
        log.error("hub.add_ticket: %s", e)
        return None


def pending_tickets() -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute("SELECT * FROM tickets WHERE forwarded = 0 ORDER BY id").fetchall()


def mark_forwarded(ticket_id: int, msgs: list[tuple[int, int]]) -> None:
    """msgs: (chat_id адміна, message_id) пересланих повідомлень."""
    with connect() as con:
        con.execute("UPDATE tickets SET forwarded = 1 WHERE id = ?", (ticket_id,))
        con.executemany("INSERT OR REPLACE INTO ticket_msgs VALUES (?, ?, ?)",
                        [(c, m, ticket_id) for c, m in msgs])


def ticket_by_admin_msg(admin_chat: int, msg_id: int) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute(
            "SELECT t.* FROM ticket_msgs m JOIN tickets t ON t.id = m.ticket_id "
            "WHERE m.admin_chat = ? AND m.msg_id = ?", (admin_chat, msg_id)).fetchone()


def mark_answered(ticket_id: int) -> None:
    with connect() as con:
        con.execute("UPDATE tickets SET answered = 1 WHERE id = ?", (ticket_id,))


def usage_stats(bot: str) -> dict:
    """Користувачі й повідомлення: сьогодні, за 7 днів (включно з сьогодні) і загалом."""
    today, week = _day(), _day(6)
    q = ("SELECT COUNT(DISTINCT user_id) AS users, COALESCE(SUM(messages), 0) AS msgs "
         "FROM usage WHERE bot = ? AND day >= ?")
    with connect() as con:
        t = con.execute(q, (bot, today)).fetchone()
        w = con.execute(q, (bot, week)).fetchone()
        a = con.execute(q, (bot, "")).fetchone()
        open_t = con.execute("SELECT COUNT(*) FROM tickets WHERE bot = ? AND answered = 0",
                             (bot,)).fetchone()[0]
    return {"users_today": t["users"], "msgs_today": t["msgs"],
            "users_7d": w["users"], "msgs_7d": w["msgs"],
            "users_total": a["users"], "msgs_total": a["msgs"], "open_tickets": open_t}
