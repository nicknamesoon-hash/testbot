"""Адмін-бот: керування ботами на телефоні, статистика, створення ботів і підтримка.

Усі команди тут доступні лише ADMIN_ID. Підключення: admin.register(app) у main(),
admin.start_background(app) у post_init, admin.stop_background() у post_shutdown.
"""
import asyncio
import html
import logging
import os
import shutil
import time
import warnings

import telegram
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.warnings import PTBUserWarning
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import hub
import manager

log = logging.getLogger("admin")

SELF = os.environ.get("BOT_NAME", "testbot")
ADMINS = {int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.isdigit()}
SUPPORT_POLL = 5  # секунд між перевірками нових звернень

HELP = (
    "<b>Адміністрування</b> (лише адмін)\n"
    "/bots — боти на телефоні: увімкнути, вимкнути, перезапустити, лог\n"
    "/stats — статистика всіх ботів\n"
    "/newbot — створити бота за шаблоном\n"
    "Звернення з /support інших ботів приходять сюди: відповідайте на них реплаєм.\n"
)
COMMANDS = [("bots", "Мої боти"), ("stats", "Статистика ботів"), ("newbot", "Створити бота")]


def is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in ADMINS


async def deny(update: Update) -> None:
    await update.effective_message.reply_text("⛔ Лише для адміністратора (ADMIN_ID у .env).")


def e(s) -> str:
    return html.escape(str(s))


# ---------- /bots: список і картка бота ----------

def bots_view() -> tuple[str, InlineKeyboardMarkup]:
    status = manager.read_status()
    names = manager.list_bots()
    lines = ["<b>Боти на телефоні</b>"]
    if status is None:
        lines.append("⚫ runner не оновлює стан: деплой «Telegram bots» у Homedroid зупинено?")
    if not names:
        lines.append("Ботів немає. /newbot — створити.")
    for n in names:
        i = manager.info(n, status)
        lines.append(f"{manager.STATE_ICONS.get(i['state'], '❔')} <b>{e(n)}</b> — "
                     f"{manager.STATE_NAMES.get(i['state'], i['state'])}")
    rows = [[Btn(n, callback_data=f"bot:{n}")] for n in names]
    rows.append([Btn("🔄 Оновити", callback_data="bots"), Btn("➕ Новий бот", callback_data="newbot")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def card_view(name: str, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    i = manager.info(name, manager.read_status())
    lines = [f"{manager.STATE_ICONS.get(i['state'], '❔')} <b>{e(name)}</b>"
             f"{' (цей бот)' if name == SELF else ''}",
             f"Стан: {manager.STATE_NAMES.get(i['state'], i['state'])}"]
    if i["since"]:
        lines.append(f"Працює: {manager.fmt_duration(time.time() - i['since'])}")
    if i["restarts"]:
        lines.append(f"Перезапусків: {i['restarts']}"
                     + (f", останній код виходу {i['last_exit']}" if i["last_exit"] is not None else ""))
    lines.append(f"Автодеплой з git: {'так' if i['autoupdate'] and i['git'] else 'ні'}")
    lines.append(f"Лог: {manager.fmt_size(i['log_size'])}")
    try:
        u = hub.usage_stats(name)
        lines.append(f"Сьогодні: {u['users_today']} корист., {u['msgs_today']} повідом.; "
                     f"7 днів: {u['users_7d']} / {u['msgs_7d']}")
        if u["open_tickets"]:
            lines.append(f"🆘 Відкритих звернень: {u['open_tickets']}")
    except Exception as ex:
        log.warning("usage_stats(%s): %s", name, ex)
    err = manager.last_error(name)
    if err:
        lines.append(f"Остання помилка в лозі:\n<code>{e(err)}</code>")
    if note:
        lines.append(f"\n{note}")
    toggle = (Btn("⏹ Вимкнути", callback_data=f"act:stop:{name}") if i["enabled"]
              else Btn("▶️ Увімкнути", callback_data=f"act:start:{name}"))
    kb = InlineKeyboardMarkup([
        [toggle, Btn("🔁 Перезапустити", callback_data=f"act:restart:{name}")],
        [Btn("📜 Лог", callback_data=f"act:log:{name}"), Btn("🔄 Оновити", callback_data=f"bot:{name}")],
        [Btn("⬅️ Усі боти", callback_data="bots")],
    ])
    return "\n".join(lines), kb


async def bots_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    text, kb = bots_view()
    await update.effective_message.reply_html(text, reply_markup=kb)


async def edit(q, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except telegram.error.BadRequest as ex:
        if "not modified" not in str(ex):
            raise


async def on_admin_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await q.answer("⛔ Лише для адміністратора", show_alert=True)
    data = q.data or ""
    if data == "bots":
        await q.answer()
        return await edit(q, *bots_view())
    if data.startswith("bot:"):
        name = data[4:]
        if not manager.exists(name):
            return await q.answer("Такого бота вже немає", show_alert=True)
        await q.answer()
        return await edit(q, *card_view(name))
    _, action, name = data.split(":", 2)
    if not manager.exists(name):
        return await q.answer("Такого бота вже немає", show_alert=True)
    if action == "log":
        await q.answer()
        tail = manager.log_tail(name, 30) or "(лог порожній)"
        text = e(tail)
        if len(text) > 3900:
            text = text[-3900:]
            text = text[text.find("\n") + 1:] or text
        return await q.message.reply_html(f"<b>{e(name)}</b>\n<pre>{text}</pre>")
    if action == "stop":
        if name == SELF:
            return await q.answer("Не можу вимкнути сам себе: тоді керувати буде нічим.", show_alert=True)
        manager.disable(name)
        note = "⏹ Вимикаю… Оновіть картку за кілька секунд."
    elif action == "start":
        manager.enable(name)
        note = "▶️ Вмикаю… Оновіть картку за кілька секунд."
    elif action == "restart":
        manager.restart(name)
        note = "🔁 Перезапускаю…" + (" Я зараз зникну на кілька секунд." if name == SELF else "")
    else:
        return await q.answer()
    await q.answer(note.split("…")[0])
    await edit(q, *card_view(name, note))


# ---------- /stats ----------

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    status = manager.read_status()
    names = manager.list_bots()
    disk = shutil.disk_usage(manager.BOTS_DIR if os.path.isdir(manager.BOTS_DIR) else "/")
    running = 0
    blocks = []
    for n in names:
        i = manager.info(n, status)
        running += i["state"] == "running"
        line = f"{manager.STATE_ICONS.get(i['state'], '❔')} <b>{e(n)}</b>"
        if i["since"]:
            line += f" · {manager.fmt_duration(time.time() - i['since'])}"
        if i["restarts"]:
            line += f" · перезапусків {i['restarts']}"
        try:
            u = hub.usage_stats(n)
            if u["msgs_total"]:
                line += (f"\n   👤 сьогодні {u['users_today']} · 7 дн {u['users_7d']} · всього {u['users_total']}"
                         f"\n   💬 сьогодні {u['msgs_today']} · 7 дн {u['msgs_7d']} · всього {u['msgs_total']}")
            if u["open_tickets"]:
                line += f"\n   🆘 відкритих звернень: {u['open_tickets']}"
        except Exception as ex:
            log.warning("usage_stats(%s): %s", n, ex)
        blocks.append(line)
    head = (f"<b>Статистика</b>\nБотів: {len(names)}, працює: {running}"
            f"{'' if status else ' (runner не відповідає)'}\n"
            f"💾 Вільно: {disk.free / 2**30:.1f} з {disk.total / 2**30:.1f} ГБ")
    text = head + "\n\n" + "\n\n".join(blocks)
    await update.effective_message.reply_html(text[:4000])


# ---------- /newbot ----------

NAME, TOKEN = range(2)


async def newbot_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        "🆕 Як назвати бота? Це назва теки на телефоні: латиниця в нижньому регістрі, цифри, - і _ "
        "(наприклад, shop_bot).\n/cancel — скасувати.")
    return NAME


async def newbot_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.effective_message.text.strip()
    if not manager.NAME_RE.match(name):
        await update.effective_message.reply_text("Лише a-z, 0-9, - і _, до 41 символу. Спробуйте ще:")
        return NAME
    if manager.exists(name):
        await update.effective_message.reply_text("Бот із такою назвою вже є. Інша назва:")
        return NAME
    context.user_data["newbot"] = name
    await update.effective_message.reply_text(
        f"Назва: {name}\n\nТепер надішліть токен від @BotFather (/newbot там). "
        "Повідомлення з токеном я одразу видалю з чату.")
    return TOKEN


async def newbot_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    token = msg.text.strip()
    try:
        await msg.delete()
    except TelegramError:
        pass
    chat = update.effective_chat
    if not manager.TOKEN_RE.match(token):
        await chat.send_message("Це не схоже на токен (має вигляд 123456:ABC…). Надішліть ще раз або /cancel.")
        return TOKEN
    owner = manager.token_owner(token)
    if owner:
        await chat.send_message(f"Цей токен уже використовує бот «{owner}». Інший токен або /cancel.")
        return TOKEN
    try:
        async with telegram.Bot(token) as b:
            me = await b.get_me()
    except telegram.error.InvalidToken:
        await chat.send_message("Telegram не прийняв токен. Перевірте його й надішліть ще раз або /cancel.")
        return TOKEN
    except TelegramError as ex:
        await chat.send_message(f"Не вдалося перевірити токен: {ex}. Спробуйте ще раз або /cancel.")
        return TOKEN
    name = context.user_data.pop("newbot")
    if manager.exists(name):
        await chat.send_message("Поки ми говорили, бот із такою назвою з'явився. Почніть знову: /newbot")
        return ConversationHandler.END
    try:
        manager.create(name, token, {"ADMIN_ID": ",".join(map(str, sorted(ADMINS))),
                                     "TZ": os.environ.get("TZ", "Europe/Kyiv")})
    except OSError as ex:
        await chat.send_message(f"❌ Не вдалося створити теку: {ex}")
        return ConversationHandler.END
    status = await chat.send_message(
        f"✅ Токен від @{me.username}. Створив «{name}», ставлю залежності (це може зайняти "
        "кілька хвилин)…")
    context.application.create_task(finish_newbot(name, me.username, status), update=update)
    return ConversationHandler.END


async def finish_newbot(name: str, username: str, status_msg) -> None:
    ok, out = await manager.install(name)
    if not ok:
        await status_msg.edit_text(
            f"❌ «{name}»: не вдалося встановити залежності. Бот створено, але вимкнено.\n\n"
            f"{out[-3000:]}")
        return
    manager.enable(name)
    await status_msg.edit_text(
        f"🚀 Бот @{username} («{name}») створено й запускаю. За кілька секунд він має "
        f"відповісти на /start.\nКерування: /bots")


async def newbot_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("newbot", None)
    await update.effective_message.reply_text("Скасовано.")
    return ConversationHandler.END


# ---------- підтримка ----------

async def forward_tickets(app: Application) -> None:
    for t in await asyncio.to_thread(hub.pending_tickets):
        text = (f"🆘 <b>{e(t['bot'])}</b> · {e(t['user_name'] or '?')} "
                f"(<code>{t['user_id']}</code>)\n\n{e(t['text'])}\n\n"
                "<i>Відповідайте реплаєм на це повідомлення.</i>")
        sent = []
        for admin in ADMINS:
            try:
                m = await app.bot.send_message(admin, text[:4000], parse_mode="HTML")
                sent.append((admin, m.message_id))
            except TelegramError as ex:
                log.warning("Не вдалося переслати звернення %s адміну %s: %s", t["id"], admin, ex)
        if sent:
            await asyncio.to_thread(hub.mark_forwarded, t["id"], sent)


async def support_loop(app: Application) -> None:
    while True:
        try:
            await forward_tickets(app)
        except Exception:
            log.exception("support_loop")
        await asyncio.sleep(SUPPORT_POLL)


_bg: list[asyncio.Task] = []


def start_background(app: Application) -> None:
    if ADMINS:
        _bg.append(asyncio.create_task(support_loop(app)))


async def stop_background(app: Application) -> None:
    for t in _bg:
        t.cancel()
    _bg.clear()


async def try_support_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Якщо адмін відповів реплаєм на звернення — надсилає відповідь користувачу. True, якщо так."""
    msg = update.effective_message
    if not (is_admin(update) and msg and msg.reply_to_message and msg.text):
        return False
    t = await asyncio.to_thread(hub.ticket_by_admin_msg, msg.chat_id, msg.reply_to_message.message_id)
    if not t:
        return False
    token = manager.bot_token(t["bot"])
    if not token:
        await msg.reply_text(f"❌ Не знайшов токен бота «{t['bot']}» (його видалено?).")
        return True
    try:
        async with telegram.Bot(token) as b:
            await b.send_message(t["chat_id"], f"💬 Відповідь підтримки:\n\n{msg.text}")
    except TelegramError as ex:
        await msg.reply_text(f"❌ Не вдалося надіслати: {ex}")
        return True
    await asyncio.to_thread(hub.mark_answered, t["id"])
    await msg.reply_text("✅ Відповідь надіслано.")
    return True


def register(app: Application) -> None:
    # Кнопка «➕ Новий бот» лише починає діалог, далі йде текст, тож per_message не потрібен.
    warnings.filterwarnings("ignore", message="If 'per_message=False'", category=PTBUserWarning)
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("newbot", newbot_start),
                      CallbackQueryHandler(newbot_start, pattern=r"^newbot$")],
        states={
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, newbot_name)],
            TOKEN: [MessageHandler(filters.TEXT & ~filters.COMMAND, newbot_token)],
        },
        fallbacks=[CommandHandler("cancel", newbot_cancel)],
    ))
    app.add_handler(CommandHandler("bots", bots_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CallbackQueryHandler(on_admin_button, pattern=r"^(bots$|bot:|act:)"))
