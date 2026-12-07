"""Тестовий Telegram-бот, що працює на телефоні (Homedroid / Alpine), і адмін-бот для інших ботів.

Команди: /start /help /ping /status /time /dice /buttons, а будь-який текст повертається назад.
Адмінська частина (/bots /stats /newbot, підтримка) — у admin.py.
Токен береться зі змінної оточення BOT_TOKEN (файл .env у папці бота).
"""
import asyncio
import logging
import os
import platform
import html
import shutil
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import telegram
from telegram import BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import admin
import hub

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("testbot")

STARTED = time.time()
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Kyiv"))
HERE = os.path.dirname(os.path.abspath(__file__))
ADMINS = admin.ADMINS
is_admin = admin.is_admin


def git_version() -> str:
    try:
        out = subprocess.run(["git", "-C", HERE, "log", "-1", "--format=%h %s (%cr)"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return out or "невідомо (не git)"
    except (OSError, subprocess.SubprocessError):
        return "невідомо"

HELP = (
    "<b>Тестовий бот на телефоні</b> 📱\n\n"
    "/ping — перевірити затримку\n"
    "/status — стан бота і сервера\n"
    "/time — поточний час\n"
    "/dice — кинути кубик\n"
    "/buttons — приклад кнопок\n"
    "/version — яка версія коду запущена\n"
    "/id — ваш Telegram ID\n"
    "/logs — логи бота (лише адмін)\n"
    "/help — ця довідка\n\n"
    "Будь-який інший текст я повторю."
)


def fmt_uptime(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = [f"{d} д"] if d else []
    if d or h:
        parts.append(f"{h} год")
    parts.append(f"{m} хв {s} с")
    return " ".join(parts)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    name = html.escape(update.effective_user.first_name) if update.effective_user else "друже"
    await update.effective_message.reply_html(f"Привіт, {name}! 👋\n\n{help_for(update)}")


def help_for(update: Update) -> str:
    return HELP + ("\n\n" + admin.HELP if is_admin(update) else "")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_html(help_for(update))


async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    t0 = time.perf_counter()
    msg = await update.effective_message.reply_text("🏓 Pong…")
    ms = (time.perf_counter() - t0) * 1000
    await msg.edit_text(f"🏓 Pong! Відповідь Telegram API: {ms:.0f} мс")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    disk = shutil.disk_usage("/root")
    text = (
        "<b>Стан</b>\n"
        f"⏱ Бот працює: {fmt_uptime(time.time() - STARTED)}\n"
        f"💾 Вільно на телефоні: {disk.free / 2**30:.1f} з {disk.total / 2**30:.1f} ГБ\n"
        f"🐍 Python {platform.python_version()}, python-telegram-bot {telegram.__version__}\n"
        f"🖥 {platform.machine()}, бот: {os.environ.get('BOT_NAME', 'testbot')}"
    )
    await update.effective_message.reply_html(text)


async def now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    t = datetime.now(TZ)
    await update.effective_message.reply_text(f"🕒 {t:%d.%m.%Y %H:%M:%S} ({TZ.key})")


async def dice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_dice()


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("👍 Подобається", callback_data="like"),
         InlineKeyboardButton("👎 Ні", callback_data="dislike")],
        [InlineKeyboardButton("🔢 Лічильник: 0", callback_data="count:0")],
    ])
    await update.effective_message.reply_text("Натисни кнопку:", reply_markup=kb)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""
    if data.startswith("count:"):
        n = int(data.split(":", 1)[1]) + 1
        rows = list(q.message.reply_markup.inline_keyboard)
        rows[-1] = [InlineKeyboardButton(f"🔢 Лічильник: {n}", callback_data=f"count:{n}")]
        await q.answer()
        await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
    else:
        await q.answer("Дякую! 😊" if data == "like" else "Шкода 😢")


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_html(f"Ваш Telegram ID: <code>{update.effective_user.id}</code>")


async def version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"📦 Версія: {git_version()}")


async def logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/logs [N] — останні N рядків bot.log (лише для ADMIN_ID)."""
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ Лише для адміністратора (ADMIN_ID у .env).")
        return
    n = int(context.args[0]) if context.args and context.args[0].isdigit() else 30
    try:
        with open(os.path.join(HERE, "bot.log"), encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-min(n, 200):])
    except OSError:
        tail = "(лог порожній)"
    text = html.escape(tail) or "(лог порожній)"
    if len(text) > 4000:  # Telegram limit is 4096 chars; cut at a line start, after escaping
        text = text[-4000:]
        text = text[text.find("\n") + 1:] or text
    await update.effective_message.reply_html(f"<pre>{text}</pre>")


async def count(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user and update.message:  # лише нові повідомлення, не кнопки
        await asyncio.to_thread(hub.record, admin.SELF, update.effective_user.id)


async def echo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await admin.try_support_reply(update, context):
        return
    await update.effective_message.reply_text(update.effective_message.text)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Помилка під час обробки оновлення", exc_info=context.error)


COMMANDS = [
        ("start", "Почати"),
        ("ping", "Перевірити затримку"),
        ("status", "Стан бота і сервера"),
        ("time", "Поточний час"),
        ("dice", "Кинути кубик"),
        ("buttons", "Приклад кнопок"),
        ("version", "Версія коду"),
        ("id", "Мій Telegram ID"),
        ("help", "Довідка"),
]


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(COMMANDS)
    for a in ADMINS:  # адміну в меню показуємо ще й адмінські команди
        try:
            await app.bot.set_my_commands(admin.COMMANDS + COMMANDS + [("logs", "Лог бота")],
                                          scope=BotCommandScopeChat(a))
        except telegram.error.TelegramError as e:
            log.warning("set_my_commands для адміна %s: %s", a, e)
    admin.start_background(app)
    me = await app.bot.get_me()
    log.info("Бот @%s запущено", me.username)


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        sys.exit("BOT_TOKEN не задано (botctl token <назва>)")
    app = (Application.builder().token(token)
           .post_init(post_init).post_shutdown(admin.stop_background).build())
    app.add_handler(TypeHandler(Update, count), group=-1)
    admin.register(app)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("ping", ping))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("time", now))
    app.add_handler(CommandHandler("dice", dice))
    app.add_handler(CommandHandler("buttons", buttons))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(CommandHandler("version", version))
    app.add_handler(CommandHandler("logs", logs))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(like|dislike|count:)"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, echo))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
