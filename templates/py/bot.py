"""Бот, створений адмін-ботом із шаблону templates/py.

Вміє /start, /help, /support (звернення в підтримку) і повторює текст. Кожне повідомлення
рахується в спільній базі hub.py, звідки адмін-бот бере статистику. Звернення отримують
адміністратори цього бота (botadmin.py, меню /admin), а поки їх немає — власник мережі в
головному адмін-боті. Користувачів, забанених у цьому боті або в усій мережі, бот ігнорує.
Налаштування в .env: BOT_TOKEN (обов'язково), ADMIN_ID (власники мережі), TZ.
"""
import asyncio
import logging
import os
import sys

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import botadmin
import hub

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

NAME = botadmin.NAME

HELP = (
    "Я бот, що працює на домашньому сервері 📱\n\n"
    "/support — написати в підтримку\n"
    "/help — ця довідка\n\n"
    "Будь-який інший текст я повторю."
)


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Забаненим — нічого, крім короткої відповіді на команди."""
    u, msg = update.effective_user, update.effective_message
    # База — у потоці: SQLite може чекати, поки пише інший бот, а цикл бота не повинен стояти.
    if u and await asyncio.to_thread(hub.is_banned, NAME, u.id):
        if msg and msg.text and msg.text.startswith("/"):
            await msg.reply_text("⛔ Вас заблоковано адміністратором.")
        raise ApplicationHandlerStop


async def count(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    if u and update.message:  # лише нові повідомлення, не кнопки
        await asyncio.to_thread(hub.record, NAME, u.id,
                                u.full_name + (f" @{u.username}" if u.username else ""))


def media_of(msg) -> tuple[str, str] | None:
    """(вид, file_id) вкладення повідомлення або None."""
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    for kind in ("document", "voice", "video", "audio"):
        obj = getattr(msg, kind, None)
        if obj:
            return kind, obj.file_id
    return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    extra = "\n\n🛠 Ви адміністратор цього бота: /admin — меню." if await botadmin.admin_check(update) else ""
    await update.effective_message.reply_text(f"Привіт! 👋\n\n{HELP}{extra}")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP)


async def send_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
                      media: tuple[str, str] | None = None) -> None:
    ok = await botadmin.create_ticket(update, context, text, media)
    await update.effective_message.reply_text(
        "✅ Повідомлення надіслано в підтримку. Відповідь прийде сюди."
        if ok else "😔 Не вдалося надіслати, спробуйте пізніше.")


async def support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = " ".join(context.args or []).strip()
    if text:
        await send_ticket(update, context, text)
    else:
        context.user_data["support"] = True
        await update.effective_message.reply_text(
            "✍️ Напишіть одним повідомленням, що сталося. Можна додати фото, файл чи голосове. "
            "/cancel — скасувати.")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("support", None)
    await botadmin.cancel_input(context)
    await update.effective_message.reply_text("Скасовано.")


async def text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if context.user_data.pop("support", False):
        await send_ticket(update, context, msg.text)
    else:
        await msg.reply_text(msg.text)


async def media_msg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Фото/файл/голосове: у режимі /support — звернення з вкладенням, інакше — підказка."""
    msg = update.effective_message
    if context.user_data.pop("support", False):
        await send_ticket(update, context, msg.caption or "(без тексту)", media_of(msg))
    else:
        await msg.reply_text("Щоб надіслати це в підтримку, спершу натисніть /support.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Помилка під час обробки оновлення", exc_info=context.error)


async def post_init(app: Application) -> None:
    await botadmin.on_start(app)
    log.info("Бот @%s (%s) запущено", (await app.bot.get_me()).username, NAME)


def build(token: str, **builder_kw) -> Application:
    builder = Application.builder().token(token).post_init(post_init)
    for k, v in builder_kw.items():  # для тестів, напр. updater=None
        builder = getattr(builder, k)(v)
    app = builder.build()
    # Групи: -3 бани, -2 статистика, -1 введення адмінів і реплаї на звернення, 0 — решта.
    app.add_handler(TypeHandler(Update, guard), group=-3)
    app.add_handler(TypeHandler(Update, count), group=-2)
    botadmin.register(app)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("support", support))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text))
    app.add_handler(MessageHandler(botadmin.MEDIA, media_msg))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        sys.exit("BOT_TOKEN не задано")
    build(token).run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY],
                             drop_pending_updates=True)


if __name__ == "__main__":
    main()
