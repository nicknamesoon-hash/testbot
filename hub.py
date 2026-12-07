"""Спільна база ботів на телефоні: статистика, звернення в підтримку, бани, доступ до адмін-бота.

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
CREATE TABLE IF NOT EXISTS users (
    bot TEXT NOT NULL, user_id INTEGER NOT NULL, name TEXT, last_seen INTEGER,
    PRIMARY KEY (bot, user_id)
);
CREATE TABLE IF NOT EXISTS bans (
    bot TEXT NOT NULL, user_id INTEGER NOT NULL, created INTEGER, by INTEGER,
    PRIMARY KEY (bot, user_id)
);
CREATE TABLE IF NOT EXISTS bots (bot TEXT PRIMARY KEY, title TEXT, username TEXT);
CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, name TEXT, added INTEGER);
CREATE TABLE IF NOT EXISTS access_requests (user_id INTEGER PRIMARY KEY, name TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS bot_admins (
    bot TEXT NOT NULL, user_id INTEGER NOT NULL, name TEXT, added INTEGER, by INTEGER,
    PRIMARY KEY (bot, user_id)
);
CREATE TABLE IF NOT EXISTS bot_ticket_msgs (
    bot TEXT NOT NULL, admin_chat INTEGER NOT NULL, msg_id INTEGER NOT NULL, ticket_id INTEGER NOT NULL,
    PRIMARY KEY (bot, admin_chat, msg_id)
);
"""
# Колонки, додані пізніше. CREATE TABLE IF NOT EXISTS не додає їх до вже створених таблиць.
MIGRATIONS = [
    "ALTER TABLE tickets ADD COLUMN file_id TEXT",    # file_id вкладення (у боті-джерелі)
    "ALTER TABLE tickets ADD COLUMN file_type TEXT",  # photo / document / voice / video / audio
    # 1 — звернення для власника (головний адмін-бот), 0 — його ведуть адміни самого бота.
    # За замовчуванням 1: старі копії шаблону про адмінів ботів не знають.
    "ALTER TABLE tickets ADD COLUMN to_owner INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE tickets ADD COLUMN escalated_by TEXT",  # хто з адмінів бота передав власнику
    "ALTER TABLE tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'new'",  # див. STATUSES
    "ALTER TABLE tickets ADD COLUMN from_admin INTEGER NOT NULL DEFAULT 0",  # написав адмін бота
    # Коротке сповіщення власнику про звернення, яке ведуть адміни бота. Уже наявні звернення
    # позначаються сповіщеними, щоб після оновлення не прийшла лавина старих сповіщень.
    ("ALTER TABLE tickets ADD COLUMN owner_notified INTEGER NOT NULL DEFAULT 0",
     "UPDATE tickets SET owner_notified = 1"),
]
STATUSES = {"new": "🆕 Новий", "work": "🛠 В роботі", "done": "✅ Вирішено", "ignored": "🙈 Ігнор"}
OPEN_STATUSES = ("new", "work")
ALL = "*"  # bans.bot для бану в усій мережі ботів
# Схему лише доповнюй: старі копії hub.py вже лежать у створених ботах.

_ready: set[str] = set()  # бази, для яких схему вже перевірено в цьому процесі


def db_path() -> str:
    return os.environ.get("HUB_DB") or os.path.join(
        os.environ.get("BOTS_DIR", "/root/bots"), ".hub", "hub.db")


def _prepare(con: sqlite3.Connection, path: str) -> None:
    """Раз на процес: WAL (кілька ботів пишуть одночасно, читачі не блокують), схема, міграції."""
    if path in _ready:
        return
    try:
        con.execute("PRAGMA journal_mode=WAL")  # зберігається у файлі бази
    except sqlite3.OperationalError as e:
        log.warning("WAL: %s", e)
    con.executescript(SCHEMA)
    for m in MIGRATIONS:
        sql, after = m if isinstance(m, tuple) else (m, None)
        try:
            con.execute(sql)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
        else:
            if after:  # лише коли колонку щойно додано
                con.execute(after)
    con.commit()
    _ready.add(path)


@contextlib.contextmanager
def connect():
    """З'єднання на одну операцію: commit у кінці (rollback при помилці), потім close."""
    path = db_path()
    if path not in _ready:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 10000")
        _prepare(con, path)
        with con:
            yield con
    finally:
        con.close()


def _day(offset_days: int = 0) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - offset_days * 86400))


def record(bot: str, user_id: int, name: str | None = None) -> None:
    """Рахує одне повідомлення користувача для статистики і запам'ятовує його ім'я."""
    try:
        with connect() as con:
            con.execute(
                "INSERT INTO usage (bot, day, user_id, messages) VALUES (?, ?, ?, 1) "
                "ON CONFLICT (bot, day, user_id) DO UPDATE SET messages = messages + 1",
                (bot, _day(), user_id))
            if name is not None:
                con.execute(
                    "INSERT INTO users VALUES (?, ?, ?, ?) ON CONFLICT (bot, user_id) "
                    "DO UPDATE SET name = excluded.name, last_seen = excluded.last_seen",
                    (bot, user_id, name, int(time.time())))
    except sqlite3.Error as e:
        log.warning("hub.record: %s", e)


def add_ticket(bot: str, chat_id: int, user_id: int | None, user_name: str, text: str,
               file_id: str | None = None, file_type: str | None = None,
               to_owner: bool = True, from_admin: bool = False) -> int | None:
    """Звернення в підтримку; file_id/file_type — вкладення (file_id чинний лише в боті bot).
    to_owner=False — звернення ведуть адміни самого бота (власник отримує лише коротке
    сповіщення); from_admin — звернення написав адміністратор цього бота."""
    try:
        with connect() as con:
            cur = con.execute(
                "INSERT INTO tickets (bot, chat_id, user_id, user_name, text, created, file_id, "
                "file_type, to_owner, from_admin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bot, chat_id, user_id, user_name, text, int(time.time()), file_id, file_type,
                 int(to_owner), int(from_admin)))
            return cur.lastrowid
    except sqlite3.Error as e:
        log.error("hub.add_ticket: %s", e)
        return None


def ticket(ticket_id: int) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()


def pending_tickets() -> list[sqlite3.Row]:
    """Звернення, які головний адмін-бот ще не переслав власнику."""
    with connect() as con:
        return con.execute("SELECT * FROM tickets WHERE forwarded = 0 AND to_owner = 1 "
                           "ORDER BY id").fetchall()


def unnotified_tickets() -> list[sqlite3.Row]:
    """Звернення, які ведуть адміни бота, а власник ще не отримав про них сповіщення."""
    with connect() as con:
        return con.execute("SELECT * FROM tickets WHERE to_owner = 0 AND owner_notified = 0 "
                           "ORDER BY id").fetchall()


def mark_owner_notified(ticket_id: int, msgs: list[tuple[int, int]]) -> None:
    """msgs: (chat_id, message_id) сповіщень у головному адмін-боті; реплай на них теж іде
    користувачу, як і на повне звернення."""
    with connect() as con:
        con.execute("UPDATE tickets SET owner_notified = 1 WHERE id = ?", (ticket_id,))
        con.executemany("INSERT OR REPLACE INTO ticket_msgs VALUES (?, ?, ?)",
                        [(c, m, ticket_id) for c, m in msgs])


def set_status(ticket_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"невідомий статус {status}")
    with connect() as con:
        con.execute("UPDATE tickets SET status = ? WHERE id = ?", (status, ticket_id))


def start_work(ticket_id: int) -> None:
    """Перша відповідь на нове звернення переводить його «в роботу»."""
    with connect() as con:
        con.execute("UPDATE tickets SET status = 'work' WHERE id = ? AND status = 'new'", (ticket_id,))


def open_tickets(limit: int = 30) -> list[sqlite3.Row]:
    """Відкриті (нові й у роботі) звернення всіх ботів, нові спершу."""
    with connect() as con:
        return con.execute("SELECT * FROM tickets WHERE status IN ('new', 'work') "
                           "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def escalate(ticket_id: int, by_name: str | None) -> bool:
    """Передає звернення власнику: головний адмін-бот перешле його найближчим часом.
    False, якщо його вже передано."""
    with connect() as con:
        cur = con.execute("UPDATE tickets SET to_owner = 1, forwarded = 0, escalated_by = ? "
                          "WHERE id = ? AND to_owner = 0", (by_name, ticket_id))
        return cur.rowcount == 1


# ---------- адміни окремих ботів ----------

def bot_admins(bot: str) -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute("SELECT * FROM bot_admins WHERE bot = ? ORDER BY added", (bot,)).fetchall()


def is_bot_admin(bot: str, user_id: int) -> bool:
    try:
        with connect() as con:
            return con.execute("SELECT 1 FROM bot_admins WHERE bot = ? AND user_id = ?",
                               (bot, user_id)).fetchone() is not None
    except sqlite3.Error as e:
        log.warning("hub.is_bot_admin: %s", e)
        return False


def add_bot_admin(bot: str, user_id: int, name: str | None, by: int | None = None) -> bool:
    """True, якщо адміна додано (False — він уже був)."""
    with connect() as con:
        cur = con.execute("INSERT OR IGNORE INTO bot_admins VALUES (?, ?, ?, ?, ?)",
                          (bot, user_id, name, int(time.time()), by))
        if cur.rowcount == 0 and name:
            con.execute("UPDATE bot_admins SET name = ? WHERE bot = ? AND user_id = ?", (name, bot, user_id))
        return cur.rowcount == 1


def remove_bot_admin(bot: str, user_id: int) -> None:
    with connect() as con:
        con.execute("DELETE FROM bot_admins WHERE bot = ? AND user_id = ?", (bot, user_id))


def add_bot_ticket_msgs(bot: str, ticket_id: int, msgs: list[tuple[int, int]]) -> None:
    """msgs: (chat_id адміна, message_id) повідомлень зі зверненням у чаті самого бота."""
    with connect() as con:
        con.executemany("INSERT OR REPLACE INTO bot_ticket_msgs VALUES (?, ?, ?, ?)",
                        [(bot, c, m, ticket_id) for c, m in msgs])


def ticket_by_bot_msg(bot: str, admin_chat: int, msg_id: int) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute(
            "SELECT t.* FROM bot_ticket_msgs m JOIN tickets t ON t.id = m.ticket_id "
            "WHERE m.bot = ? AND m.admin_chat = ? AND m.msg_id = ?", (bot, admin_chat, msg_id)).fetchone()


def mark_forwarded(ticket_id: int, msgs: list[tuple[int, int]]) -> None:
    """msgs: (chat_id адміна, message_id) пересланих повідомлень."""
    with connect() as con:
        con.execute("UPDATE tickets SET forwarded = 1, owner_notified = 1 WHERE id = ?", (ticket_id,))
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


def set_to_owner(ticket_id: int) -> None:
    """Звернення, яке не вдалося доставити адмінам бота, переходить власнику."""
    with connect() as con:
        con.execute("UPDATE tickets SET to_owner = 1 WHERE id = ?", (ticket_id,))


def usage_stats(bot: str) -> dict:
    """Користувачі й повідомлення: сьогодні, за 7 днів (включно з сьогодні) і загалом."""
    today, week = _day(), _day(6)
    q = ("SELECT COUNT(DISTINCT user_id) AS users, COALESCE(SUM(messages), 0) AS msgs "
         "FROM usage WHERE bot = ? AND day >= ?")
    with connect() as con:
        t = con.execute(q, (bot, today)).fetchone()
        w = con.execute(q, (bot, week)).fetchone()
        a = con.execute(q, (bot, "")).fetchone()
        open_t = con.execute("SELECT COUNT(*) FROM tickets WHERE bot = ? AND status IN ('new', 'work')",
                             (bot,)).fetchone()[0]
    return {"users_today": t["users"], "msgs_today": t["msgs"],
            "users_7d": w["users"], "msgs_7d": w["msgs"],
            "users_total": a["users"], "msgs_total": a["msgs"], "open_tickets": open_t}


# ---------- бани ----------

def is_banned(bot: str, user_id: int) -> bool:
    """Бан у цьому боті або в усій мережі. Якщо база недоступна — не банимо."""
    try:
        with connect() as con:
            return con.execute("SELECT 1 FROM bans WHERE user_id = ? AND bot IN (?, ?)",
                               (user_id, bot, ALL)).fetchone() is not None
    except sqlite3.Error as e:
        log.warning("hub.is_banned: %s", e)
        return False


def ban(bot: str, user_id: int, by: int | None = None) -> None:
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO bans VALUES (?, ?, ?, ?)",
                    (bot, user_id, int(time.time()), by))


def unban(bot: str, user_id: int) -> None:
    with connect() as con:
        con.execute("DELETE FROM bans WHERE bot = ? AND user_id = ?", (bot, user_id))


def list_bans(bot: str | None = None) -> list[sqlite3.Row]:
    """Усі бани або лише цього бота (разом із банами в мережі)."""
    with connect() as con:
        if bot is None:
            return con.execute("SELECT * FROM bans ORDER BY created DESC").fetchall()
        return con.execute("SELECT * FROM bans WHERE bot IN (?, ?) ORDER BY created DESC",
                           (bot, ALL)).fetchall()


def remember_name(user_id: int, name: str) -> None:
    """Ім'я користувача, відоме не з бота (напр., з пересланого повідомлення)."""
    with connect() as con:
        con.execute("INSERT INTO users VALUES (?, ?, ?, ?) ON CONFLICT (bot, user_id) DO UPDATE "
                    "SET name = excluded.name, last_seen = excluded.last_seen",
                    (ALL, user_id, name, int(time.time())))


def user_name(user_id: int) -> str | None:
    """Останнє відоме ім'я користувача в будь-якому боті."""
    with connect() as con:
        r = con.execute("SELECT name FROM users WHERE user_id = ? AND name IS NOT NULL "
                        "ORDER BY last_seen DESC LIMIT 1", (user_id,)).fetchone()
    return r[0] if r else None


# ---------- назви ботів ----------

def bot_meta(bot: str) -> dict:
    with connect() as con:
        r = con.execute("SELECT title, username FROM bots WHERE bot = ?", (bot,)).fetchone()
    return {"title": r["title"], "username": r["username"]} if r else {"title": None, "username": None}


def set_bot_meta(bot: str, title: str | None = None, username: str | None = None) -> None:
    with connect() as con:
        con.execute("INSERT INTO bots (bot) VALUES (?) ON CONFLICT (bot) DO NOTHING", (bot,))
        if title is not None:
            con.execute("UPDATE bots SET title = ? WHERE bot = ?", (title, bot))
        if username is not None:
            con.execute("UPDATE bots SET username = ? WHERE bot = ?", (username, bot))


def forget_bot(bot: str) -> None:
    """Прибирає назву/username видаленого бота (статистика й бани лишаються)."""
    with connect() as con:
        con.execute("DELETE FROM bots WHERE bot = ?", (bot,))


def titles() -> dict[str, str]:
    with connect() as con:
        return {r[0]: r[1] for r in con.execute("SELECT bot, title FROM bots WHERE title IS NOT NULL")}


# ---------- білий список адмін-бота ----------

def admins() -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute("SELECT * FROM admins ORDER BY added").fetchall()


def is_whitelisted(user_id: int) -> bool:
    try:
        with connect() as con:
            return con.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,)).fetchone() is not None
    except sqlite3.Error as e:
        log.warning("hub.is_whitelisted: %s", e)
        return False


def add_admin(user_id: int, name: str | None) -> None:
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO admins VALUES (?, ?, ?)", (user_id, name, int(time.time())))
        con.execute("DELETE FROM access_requests WHERE user_id = ?", (user_id,))


def remove_admin(user_id: int) -> None:
    with connect() as con:
        con.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))


def access_requests(limit: int = 10) -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute("SELECT * FROM access_requests ORDER BY created DESC LIMIT ?", (limit,)).fetchall()


def access_request_name(user_id: int) -> str | None:
    with connect() as con:
        r = con.execute("SELECT name FROM access_requests WHERE user_id = ?", (user_id,)).fetchone()
    return r["name"] if r else None


def request_access(user_id: int, name: str) -> bool:
    """Запам'ятовує запит на доступ. True, якщо це перший запит (тоді варто сповістити власника)."""
    with connect() as con:
        cur = con.execute("INSERT OR IGNORE INTO access_requests VALUES (?, ?, ?)",
                          (user_id, name, int(time.time())))
        return cur.rowcount == 1
