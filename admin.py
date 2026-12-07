"""Адмін-бот: керування ботами на телефоні, статистика, створення ботів, підтримка, бани, доступ.

Доступ — за білим списком: власники (ADMIN_ID у .env) мають його завжди й керують списком,
інші — якщо власник їх додав (таблиця admins у hub.py). Решта бачить «доступ закрито», а
власнику приходить запит із кнопкою «Дозволити».

Підключення в bot.py: admin.register(app) у main() (ставить guard у group=-2),
admin.on_start(app) у post_init, admin.stop_background у post_shutdown.
"""
import asyncio
import collections
import html
import logging
import os
import shutil
import time
import warnings

import telegram
from telegram import (
    BotCommandScopeChat,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup,
    MessageOriginUser,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

import hub
import manager

log = logging.getLogger("admin")

SELF = os.environ.get("BOT_NAME", "adminbot")
OWNERS = {int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.isdigit()}
ADMINS = OWNERS  # сумісність: власники з .env
SUPPORT_POLL = 5  # секунд між перевірками нових звернень
# Файл, без якого версія цього бота не вміє адмінити: на таку версію SELF не відкочується.
SELF_REQUIRED = "admin.py"

# ---------- кнопки головного меню (ReplyKeyboard) ----------
B_BOTS, B_STATS, B_NEW = "🤖 Боти", "📊 Статистика", "➕ Новий бот"
B_BANS, B_ACCESS, B_HELP = "🚫 Бани", "👥 Доступ", "❓ Допомога"
B_TICKETS = "🆘 Запити"
MENU_TEXTS = [B_BOTS, B_STATS, B_NEW, B_BANS, B_ACCESS, B_HELP, B_TICKETS]
MENU = filters.Text(MENU_TEXTS)

HELP = (
    "<b>Адміністрування</b> — кнопки меню внизу:\n"
    f"{B_BOTS} — боти на телефоні: увімкнути, вимкнути, перезапустити, оновити, відкотити, "
    "автооновлення, лог, бани, посилання\n"
    f"{B_STATS} — стан і користувачі всіх ботів\n"
    f"{B_TICKETS} — відкриті звернення всіх ботів зі статусами\n"
    f"{B_NEW} — створити бота за шаблоном (назва може бути кирилицею)\n"
    f"{B_BANS} — заблоковані користувачі (в окремому боті або в усій мережі)\n"
    f"{B_ACCESS} — білий список адмін-бота (лише власник)\n"
    "Звернення з /support інших ботів приходять сюди: відповідайте на них реплаєм і ставте статус "
    "кнопками. Про звернення, які ведуть адміни ботів, приходить коротке «🆕 Новий запит».\n"
    "/cancel — скасувати поточну дію."
)
COMMANDS = [("menu", "Меню"), ("bots", "Мої боти"), ("tickets", "Запити в підтримку"),
            ("stats", "Статистика ботів"),
            ("newbot", "Створити бота"), ("bans", "Бани"), ("access", "Білий список")]


def e(s) -> str:
    return html.escape(str(s))


# ---------- доступ ----------

def is_owner(uid: int | None) -> bool:
    return uid in OWNERS


def uid_allowed(uid: int) -> bool:
    if uid in OWNERS:
        return True
    return hub.is_whitelisted(uid) and not hub.is_banned(SELF, uid)


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u) and uid_allowed(u.id)


def admin_ids() -> set[int]:
    """Кому надсилати звернення й сповіщення: власники + білий список."""
    ids = set(OWNERS)
    try:
        ids |= {r["user_id"] for r in hub.admins() if not hub.is_banned(SELF, r["user_id"])}
    except Exception as ex:
        log.warning("admins(): %s", ex)
    return ids


def who(u) -> str:
    return u.full_name + (f" @{u.username}" if u.username else "")


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """group=-2: усе, крім білого списку, зупиняється тут."""
    u = update.effective_user
    if not u or await asyncio.to_thread(uid_allowed, u.id):
        return
    if update.callback_query:
        await update.callback_query.answer("⛔ Доступ закрито", show_alert=True)
    elif update.effective_message and update.effective_chat and update.effective_chat.type == "private":
        if await asyncio.to_thread(hub.is_banned, SELF, u.id):
            await update.effective_message.reply_text("⛔ Вас заблоковано.")
        else:
            await update.effective_message.reply_html(
                f"⛔ Це приватний бот. Ваш ID: <code>{u.id}</code>\n"
                "Запит на доступ надіслано власнику.")
            if await asyncio.to_thread(hub.request_access, u.id, who(u)):
                kb = InlineKeyboardMarkup([[Btn("✅ Дозволити", callback_data=f"accok:{u.id}"),
                                            Btn("🚫 Забанити", callback_data=f"ban:*:{u.id}")]])
                for o in OWNERS:
                    try:
                        await context.bot.send_message(
                            o, f"🔔 Запит доступу до адмін-бота: {e(who(u))} (<code>{u.id}</code>)",
                            parse_mode="HTML", reply_markup=kb)
                    except TelegramError as ex:
                        log.warning("Запит доступу власнику %s: %s", o, ex)
    raise ApplicationHandlerStop


async def deny(update: Update, owner_only: bool = False) -> None:
    text = "⛔ Лише для власника." if owner_only else "⛔ Доступ закрито."
    if update.callback_query:
        await update.callback_query.answer(text, show_alert=True)
    else:
        await update.effective_message.reply_text(text)


def menu_kb(uid: int | None) -> ReplyKeyboardMarkup:
    rows = [[B_BOTS, B_TICKETS], [B_STATS, B_NEW]]
    rows.append([B_BANS, B_ACCESS, B_HELP] if is_owner(uid) else [B_BANS, B_HELP])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Меню внизу 👇", reply_markup=menu_kb(update.effective_user.id))


# ---------- назви й посилання ботів ----------

_username_failed: dict[str, float] = {}


async def resolve_usernames(names: list[str]) -> dict[str, dict]:
    """{бот: {title, username}}; відсутні username дізнається через getMe токеном бота."""
    metas = {n: await asyncio.to_thread(hub.bot_meta, n) for n in names}

    async def fetch(n: str) -> None:
        token = manager.bot_token(n)
        if not token or time.time() - _username_failed.get(n, 0) < 600:
            return
        try:
            async with telegram.Bot(token) as b:
                me = await asyncio.wait_for(b.get_me(), 8)
            metas[n]["username"] = me.username
            await asyncio.to_thread(hub.set_bot_meta, n, None, me.username)
        except Exception as ex:
            _username_failed[n] = time.time()
            log.info("getMe(%s): %s", n, ex)

    await asyncio.gather(*(fetch(n) for n in names if not metas[n]["username"]))
    return metas


def title_of(name: str, meta: dict | None = None) -> str:
    return (meta or {}).get("title") or name


def link(meta: dict) -> str | None:
    return f"https://t.me/{meta['username']}" if meta.get("username") else None


# ---------- /bots: список і картка бота ----------

async def bots_view() -> tuple[str, InlineKeyboardMarkup]:
    status = manager.read_status()
    names = manager.list_bots()
    metas = await resolve_usernames(names)
    lines = ["<b>Боти на телефоні</b>"]
    if status is None:
        lines.append("⚫ runner не оновлює стан: деплой «Telegram bots» у Homedroid зупинено?")
    if not names:
        lines.append("Ботів немає. Створити — «➕ Новий бот».")
    rows = []
    for n in names:
        i, m = manager.info(n, status), metas[n]
        icon = manager.STATE_ICONS.get(i["state"], "❔")
        at = f" · @{e(m['username'])}" if m["username"] else ""
        lines.append(f"{icon} <b>{e(title_of(n, m))}</b>{at} — "
                     f"{manager.STATE_NAMES.get(i['state'], i['state'])}")
        row = [Btn(f"{icon} {title_of(n, m)}", callback_data=f"bot:{n}")]
        if link(m):
            row.append(Btn("🔗 Відкрити", url=link(m)))
        rows.append(row)
    rows.append([Btn("🔃 Стан", callback_data="bots"), Btn("➕ Новий бот", callback_data="newbot")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


KIND_NAMES = {"git": "git-репозиторій", "template": "з шаблону", "other": "інший"}


async def card_view(name: str, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    i = manager.info(name, manager.read_status())
    m = (await resolve_usernames([name]))[name]
    k = manager.kind(name)
    lines = [f"{manager.STATE_ICONS.get(i['state'], '❔')} <b>{e(title_of(name, m))}</b>"
             f"{' (цей бот)' if name == SELF else ''}"]
    if m["username"]:
        lines.append(f'<a href="{link(m)}">@{e(m["username"])}</a>')
    lines.append(f"Тека: <code>{e(name)}</code>, {KIND_NAMES[k]}")
    lines.append(f"Стан: {manager.STATE_NAMES.get(i['state'], i['state'])}")
    if i["since"]:
        lines.append(f"Працює: {manager.fmt_duration(time.time() - i['since'])}")
    if i["restarts"]:
        lines.append(f"Перезапусків: {i['restarts']}"
                     + (f", останній код виходу {i['last_exit']}" if i["last_exit"] is not None else ""))
    if k == "git":
        lines.append(f"Версія: <code>{e(await manager.git_current(name))}</code>")
    elif k == "template":
        cur, last = manager.bot_template_version(name), manager.template_version()
        lines.append(f"Шаблон: <code>{(cur or '?')[:7]}</code>"
                     + (" (останній)" if cur == last else f", є новіший <code>{last[:7]}</code>"))
    if k != "other":
        lines.append(f"Автооновлення: {'✅ увімкнено' if manager.autoupdate_on(name) else '❌ вимкнено'}")
    lines.append(f"Лог: {manager.fmt_size(i['log_size'])}")
    try:
        u = await asyncio.to_thread(hub.usage_stats, name)
        lines.append(f"Сьогодні: {u['users_today']} корист., {u['msgs_today']} повідом.; "
                     f"7 днів: {u['users_7d']} / {u['msgs_7d']}")
        if u["open_tickets"]:
            lines.append(f"🆘 Відкритих звернень: {u['open_tickets']}")
    except Exception as ex:
        log.warning("usage_stats(%s): %s", name, ex)
    err = await asyncio.to_thread(manager.last_error, name)
    if err:
        lines.append(f"Остання помилка в лозі:\n<code>{e(err)}</code>")
    if note:
        lines.append(f"\n{note}")
    toggle = (Btn("⏹ Вимкнути", callback_data=f"act:stop:{name}") if i["enabled"]
              else Btn("▶️ Увімкнути", callback_data=f"act:start:{name}"))
    rows = [[toggle, Btn("🔁 Перезапустити", callback_data=f"act:restart:{name}")]]
    if k != "other":
        rows.append([Btn("⬇️ Оновити версію", callback_data=f"act:update:{name}"),
                     Btn("⏪ Відкат", callback_data=f"act:rollback:{name}")])
        rows.append([Btn(f"Автооновлення: {'✅' if manager.autoupdate_on(name) else '❌'}",
                         callback_data=f"act:auto:{name}")])
    rows.append([Btn("📜 Лог", callback_data=f"act:log:{name}"),
                 Btn("📄 Весь лог", callback_data=f"act:logfile:{name}"),
                 Btn("🚫 Бани", callback_data=f"bans:{name}")])
    if k == "template":
        rows.append([Btn("👥 Адміни бота", callback_data=f"badm:{name}")])
    if link(m):
        rows.append([Btn(f"🔗 Відкрити @{m['username']}", url=link(m))])
    if name != SELF:
        rows.append([Btn("🗑 Видалити бота", callback_data=f"act:delete:{name}")])
    rows.append([Btn("🔃 Стан", callback_data=f"bot:{name}"), Btn("⬅️ Усі боти", callback_data="bots")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def bots_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    text, kb = await bots_view()
    await update.effective_message.reply_html(text, reply_markup=kb, disable_web_page_preview=True)


async def edit(q, text: str, kb: InlineKeyboardMarkup | None) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except telegram.error.BadRequest as ex:
        if "not modified" not in str(ex):
            raise


_locks: dict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)


async def long_op(q, name: str, title: str, coro_fn, after=None) -> None:
    """Оновлення/відкат: показує «⏳», виконує, показує результат у картці."""
    lock = _locks[name]
    if lock.locked():
        return await q.answer("Уже виконується, зачекайте", show_alert=True)
    await q.answer()
    async with lock:
        await edit(q, *(await card_view(name, f"⏳ {title}…")))
        try:
            result = await coro_fn()
            if after:
                after()
            note = f"✅ {title}: {e(result)}"
            if name == SELF:
                note += "\nЯ перезапускаюсь, за кілька секунд відповім знову."
        except Exception as ex:
            log.exception("%s %s", title, name)
            note = f"❌ {title}: {e(ex)}"
        await edit(q, *(await card_view(name, note)))


async def on_admin_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await deny(update)
    data = q.data or ""
    if data == "bots":
        await q.answer()
        return await edit(q, *(await bots_view()))
    if data.startswith("bot:"):
        name = data[4:]
        if not manager.exists(name):
            return await q.answer("Такого бота вже немає", show_alert=True)
        await q.answer()
        return await edit(q, *(await card_view(name)))
    if data.startswith("rbt:"):
        name = data[4:]
        return await long_op(q, name, "Відкат шаблону", lambda: manager.template_rollback(name),
                             after=lambda: manager.set_autoupdate(name, False))
    if data.startswith("rb:"):
        _, name, sha = data.split(":", 2)
        if not manager.exists(name):
            return await q.answer("Такого бота вже немає", show_alert=True)
        if name == SELF and not await manager.git_has_file(name, sha, SELF_REQUIRED):
            # Версія без адмінки: після відкату керувати ботами (і повернути автооновлення)
            # стало б нічим, а нові коміти телефон би вже не підтягував.
            return await q.answer("У цій версії ще немає адмін-бота: після відкату керувати було б "
                                  "нічим. Виберіть новішу.", show_alert=True)
        manager.set_autoupdate(name, False)  # інакше runner за хвилину поверне новішу версію
        return await long_op(q, name, f"Відкат до {sha[:7]}", lambda: manager.git_checkout(name, sha))
    if data.startswith("delok:"):
        return await delete_bot(q, data[6:], update)
    _, action, name = data.split(":", 2)
    if not manager.exists(name):
        return await q.answer("Такого бота вже немає", show_alert=True)
    if action == "log":
        await q.answer()
        tail = await asyncio.to_thread(manager.log_tail, name, 30) or "(лог порожній)"
        text = e(tail)
        if len(text) > 3900:
            text = text[-3900:]
            text = text[text.find("\n") + 1:] or text
        return await q.message.reply_html(f"<b>{e(name)}</b>\n<pre>{text}</pre>")
    if action == "logfile":
        data_ = await asyncio.to_thread(manager.full_log, name)
        if not data_:
            return await q.answer("Лог порожній", show_alert=True)
        await q.answer()
        return await q.message.reply_document(
            data_, filename=f"{name}-{time.strftime('%Y%m%d-%H%M')}.log",
            caption=f"📄 Лог «{name}» (токени приховано)")
    if action == "delete":
        if not is_owner(update.effective_user.id):
            return await deny(update, owner_only=True)
        if name == SELF:
            return await q.answer("Себе видалити не можна.", show_alert=True)
        await q.answer()
        return await edit(q, f"🗑 Видалити бота <b>{e(name)}</b> назавжди?\n\n"
                             "Буде видалено теку з кодом, налаштуваннями (.env з токеном), venv і "
                             "логами. Статистика й бани в спільній базі лишаться. Відновити не вийде.",
                          InlineKeyboardMarkup([[Btn("🗑 Так, видалити", callback_data=f"delok:{name}")],
                                                [Btn("⬅️ Ні, назад", callback_data=f"bot:{name}")]]))
    if action == "update":
        return await long_op(q, name, "Оновлення", lambda: manager.update(name))
    if action == "rollback":
        return await rollback_menu(q, name)
    if action == "auto":
        on = not manager.autoupdate_on(name)
        manager.set_autoupdate(name, on)
        if not on:
            note = "❌ Автооновлення вимкнено."
        elif manager.kind(name) == "git":
            note = "✅ Автооновлення увімкнено: runner підтягне новий коміт протягом хвилини."
        else:
            note = ("✅ Автооновлення увімкнено: бот оновиться з шаблону, коли оновиться адмін-бот. "
                    "Зараз — кнопка «⬇️ Оновити версію».")
        await q.answer()
        return await edit(q, *(await card_view(name, note)))
    if action == "stop":
        if name == SELF:
            return await q.answer("Не можу вимкнути сам себе: тоді керувати буде нічим.", show_alert=True)
        manager.disable(name)
        note = "⏹ Вимикаю… Натисніть «🔃 Стан» за кілька секунд."
    elif action == "start":
        manager.enable(name)
        note = "▶️ Вмикаю… Натисніть «🔃 Стан» за кілька секунд."
    elif action == "restart":
        manager.restart(name)
        note = "🔁 Перезапускаю…" + (" Я зараз зникну на кілька секунд." if name == SELF else "")
    else:
        return await q.answer()
    await q.answer(note.split("…")[0])
    await edit(q, *(await card_view(name, note)))


async def delete_bot(q, name: str, update: Update) -> None:
    if not is_owner(update.effective_user.id):
        return await deny(update, owner_only=True)
    if name == SELF:
        return await q.answer("Себе видалити не можна.", show_alert=True)
    if not manager.exists(name):
        await q.answer("Такого бота вже немає", show_alert=True)
        return await edit(q, *(await bots_view()))
    lock = _locks[name]
    if lock.locked():
        return await q.answer("Уже виконується, зачекайте", show_alert=True)
    await q.answer()
    async with lock:
        await edit(q, f"⏳ Зупиняю й видаляю «{e(name)}»…", None)
        try:
            result = await manager.delete(name)
            await asyncio.to_thread(hub.forget_bot, name)
            note = f"✅ {e(result)}"
        except Exception as ex:
            log.exception("delete %s", name)
            note = f"❌ Не вдалося видалити «{e(name)}»: {e(ex)}"
    text, kb = await bots_view()
    await edit(q, f"{note}\n\n{text}", kb)


async def rollback_menu(q, name: str) -> None:
    k = manager.kind(name)
    back = [Btn("⬅️ Назад", callback_data=f"bot:{name}")]
    if k == "template":
        if not manager.can_template_rollback(name):
            return await q.answer("Немає попередньої версії: бот ще не оновлювався.", show_alert=True)
        await q.answer()
        return await edit(q, f"⏪ <b>{e(name)}</b>: повернути файли, що були до останнього оновлення "
                             "шаблону? Автооновлення вимкнеться.",
                          InlineKeyboardMarkup([[Btn("⏪ Так, відкотити", callback_data=f"rbt:{name}")], back]))
    await q.answer("Отримую історію з GitHub…")
    try:
        commits, head = await manager.git_history(name)
    except Exception as ex:
        return await edit(q, f"❌ Не вдалося отримати історію: {e(ex)}", InlineKeyboardMarkup([back]))
    rows = []
    hidden = 0
    for sha, subject, when in commits:
        if name == SELF and sha != head and not await manager.git_has_file(name, sha, SELF_REQUIRED):
            hidden += 1  # версії без адмінки: відкат на них відрізав би керування
            continue
        mark = "✓ " if sha == head else ""
        rows.append([Btn(f"{mark}{sha[:7]} · {when} · {subject}"[:60], callback_data=f"rb:{name}:{sha[:12]}")])
    rows.append(back)
    note = (f"\nСтаріші версії ({hidden}) приховано: у них ще немає адмін-бота." if hidden else "")
    await edit(q, f"⏪ <b>{e(name)}</b>: на яку версію повернутись? ✓ — поточна.\n"
                  "Автооновлення вимкнеться, щоб runner не повернув новішу версію; "
                  f"увімкнути назад — у картці бота.{note}", InlineKeyboardMarkup(rows))


# ---------- /stats ----------

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    text = await asyncio.to_thread(stats_text)  # багато звернень до бази й диска
    await update.effective_message.reply_html(text)


def stats_text() -> str:
    status = manager.read_status()
    names = manager.list_bots()
    titles = hub.titles()
    disk = shutil.disk_usage(manager.BOTS_DIR if os.path.isdir(manager.BOTS_DIR) else "/")
    running = 0
    blocks = []
    for n in names:
        i = manager.info(n, status)
        running += i["state"] == "running"
        line = f"{manager.STATE_ICONS.get(i['state'], '❔')} <b>{e(titles.get(n, n))}</b>"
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
    bans = len(hub.list_bans())
    head = (f"<b>Статистика</b>\nБотів: {len(names)}, працює: {running}"
            f"{'' if status else ' (runner не відповідає)'}\n"
            f"💾 Вільно: {disk.free / 2**30:.1f} з {disk.total / 2**30:.1f} ГБ\n"
            f"🚫 Банів: {bans}")
    text = head + "\n\n" + "\n\n".join(blocks)
    if len(text) > 4000:  # обрізати по межі блоку, щоб не розірвати HTML-тег
        text = text[:4000].rsplit("\n\n", 1)[0] + "\n\n…"
    return text


# ---------- бани ----------

def ban_label(r) -> str:
    return hub.user_name(r["user_id"]) or str(r["user_id"])


async def bans_view(scope: str | None) -> tuple[str, InlineKeyboardMarkup]:
    return await asyncio.to_thread(_bans_view, scope)


def _bans_view(scope: str | None) -> tuple[str, InlineKeyboardMarkup]:
    """scope=None — усі бани; scope=бот — бани цього бота і мережеві."""
    titles = hub.titles()
    rows_db = hub.list_bans(scope)
    where = "в усій мережі та в окремих ботах" if scope is None else f"у «{titles.get(scope, scope)}»"
    lines = [f"🚫 <b>Бани {e(where)}</b>"]
    if not rows_db:
        lines.append("Нікого не заблоковано.")
    rows = []
    for r in rows_db[:40]:
        place = "усюди" if r["bot"] == hub.ALL else titles.get(r["bot"], r["bot"])
        name = ban_label(r)
        lines.append(f"• {e(name)} (<code>{r['user_id']}</code>) — {e(place)}")
        rows.append([Btn(f"✅ Розбанити {name} ({place})"[:60],
                         callback_data=f"unban:{r['bot']}:{r['user_id']}")])
    if scope is not None:
        rows.append([Btn(f"➕ Бан у «{titles.get(scope, scope)}»"[:60], callback_data=f"banadd:{scope}")])
    rows.append([Btn("➕ Бан у всій мережі", callback_data="banadd:*")])
    if scope is not None:
        rows.append([Btn("⬅️ До бота", callback_data=f"bot:{scope}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def bans_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    text, kb = await bans_view(None)
    await update.effective_message.reply_html(text, reply_markup=kb)


async def do_ban(bot: str, uid: int, by: int) -> str:
    if uid in OWNERS:
        return "Власника забанити не можна."
    await asyncio.to_thread(hub.ban, bot, uid, by)
    titles = hub.titles()
    place = "в усій мережі" if bot == hub.ALL else f"у «{titles.get(bot, bot)}»"
    name = hub.user_name(uid) or uid
    return f"🚫 {name} заблоковано {place}."


async def on_bans_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await deny(update)
    data = q.data or ""
    if data.startswith("bans:"):
        await q.answer()
        return await edit(q, *(await bans_view(data[5:])))
    if data.startswith("unban:"):
        _, bot, uid = data.split(":", 2)
        await asyncio.to_thread(hub.unban, bot, int(uid))
        await q.answer("✅ Розбанено")
        return await edit(q, *(await bans_view(None if bot == hub.ALL else bot)))
    if data.startswith("ban:"):  # кнопка під зверненням або запитом доступу
        _, bot, uid = data.split(":", 2)
        text = await do_ban(bot, int(uid), update.effective_user.id)
        await q.answer(text, show_alert=True)
        try:
            await q.message.reply_text(text)
        except TelegramError:
            pass


# ---------- адміни окремих ботів ----------

def bot_admins_view(name: str) -> tuple[str, InlineKeyboardMarkup]:
    title = hub.titles().get(name, name)
    admins = hub.bot_admins(name)
    lines = [f"👥 <b>Адміни бота «{e(title)}»</b>",
             "Отримують звернення користувачів у чаті цього бота, відповідають на них, банять у "
             "ньому, бачать статистику й можуть додавати інших адмінів (меню /admin у боті). "
             "Складне звернення передають вам кнопкою «⬆️ Власнику»."]
    if not admins:
        lines.append("\nАдмінів немає: звернення цього бота приходять вам сюди.")
    rows = []
    for r in admins:
        label = r["name"] or str(r["user_id"])
        lines.append(f"• {e(label)} (<code>{r['user_id']}</code>)")
        rows.append([Btn(f"❌ Прибрати {label}"[:60], callback_data=f"badmdel:{name}:{r['user_id']}")])
    rows.append([Btn("➕ Додати адміна", callback_data=f"badmadd:{name}")])
    rows.append([Btn("⬅️ До бота", callback_data=f"bot:{name}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def on_bot_admins_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await deny(update)
    data = q.data or ""
    if data.startswith("badmdel:"):
        _, name, uid = data.split(":", 2)
        await asyncio.to_thread(hub.remove_bot_admin, name, int(uid))
        await clear_bot_admin_commands(name, int(uid))
        await q.answer("Прибрано")
    else:
        name = data.split(":", 1)[1]
        await q.answer()
    if not manager.exists(name):
        return await edit(q, *(await bots_view()))
    await edit(q, *(await asyncio.to_thread(bot_admins_view, name)))


async def clear_bot_admin_commands(name: str, uid: int) -> None:
    """Прибирає /admin з меню колишнього адміна в його боті."""
    token = manager.bot_token(name)
    if not token:
        return
    try:
        async with telegram.Bot(token) as b:
            await b.delete_my_commands(scope=BotCommandScopeChat(uid))
    except TelegramError as ex:
        log.info("delete_my_commands %s/%s: %s", name, uid, ex)


# Те саме, що botadmin.ADMIN_COMMANDS у шаблоні.
BOT_ADMIN_COMMANDS = [("start", "Почати"), ("support", "Написати в підтримку"), ("help", "Довідка"),
                      ("admin", "Адмін-меню бота")]


async def add_bot_admin(name: str, uid: int, who_name: str | None, by: int) -> str:
    """Додає адміна боту name і вітає його від імені того бота."""
    who_name = who_name or await asyncio.to_thread(hub.user_name, uid)
    added = await asyncio.to_thread(hub.add_bot_admin, name, uid, who_name, by)
    label = who_name or uid
    if not added:
        return f"{label} уже адмін цього бота."
    token = manager.bot_token(name)
    try:
        if not token:
            raise TelegramError("немає токена бота")
        async with telegram.Bot(token) as b:
            await b.set_my_commands(BOT_ADMIN_COMMANDS, scope=BotCommandScopeChat(uid))
            await b.send_message(uid, "✅ Вас призначено адміністратором цього бота. Звернення "
                                      "користувачів приходитимуть сюди. /admin — меню.")
        return f"✅ {label} тепер адмін бота."
    except TelegramError:
        return (f"✅ {label} тепер адмін бота, але бот не зміг йому написати: нехай відкриє бота й "
                "натисне /start, інакше звернення до нього не дійдуть.")


async def badm_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    name = q.data.split(":", 1)[1]
    context.user_data["badm_bot"] = name
    await q.answer()
    title = (await asyncio.to_thread(hub.titles)).get(name, name)
    await q.message.reply_text(f"👥 Новий адмін бота «{title}». {ASK_ID}")
    return BADM_ID


async def badm_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    uid, who_name = id_from_message(update.effective_message)
    if uid is None:
        await update.effective_message.reply_text(BAD_ID)
        return BADM_ID
    name = context.user_data.pop("badm_bot", None)
    if not name or not manager.exists(name):
        await update.effective_message.reply_text("Такого бота вже немає.")
        return ConversationHandler.END
    if who_name:
        await asyncio.to_thread(hub.remember_name, uid, who_name)
    await update.effective_message.reply_text(
        await add_bot_admin(name, uid, who_name, update.effective_user.id))
    text, kb = await asyncio.to_thread(bot_admins_view, name)
    await update.effective_message.reply_html(text, reply_markup=kb)
    return ConversationHandler.END


# ---------- білий список ----------

async def access_view() -> tuple[str, InlineKeyboardMarkup]:
    return await asyncio.to_thread(_access_view)


def _access_view() -> tuple[str, InlineKeyboardMarkup]:
    lines = ["👥 <b>Білий список адмін-бота</b>",
             "Власники (з .env): " + ", ".join(f"<code>{o}</code>" for o in sorted(OWNERS))]
    rows = []
    admins = hub.admins()
    if not admins:
        lines.append("Інших користувачів немає.")
    for r in admins:
        name = r["name"] or str(r["user_id"])
        lines.append(f"• {e(name)} (<code>{r['user_id']}</code>)")
        rows.append([Btn(f"❌ Прибрати {name}"[:60], callback_data=f"accdel:{r['user_id']}")])
    reqs = hub.access_requests(10)
    if reqs:
        lines.append("\n<b>Запити доступу:</b>")
    for r in reqs:
        lines.append(f"• {e(r['name'])} (<code>{r['user_id']}</code>)")
        rows.append([Btn(f"✅ Дозволити {r['name']}"[:60], callback_data=f"accok:{r['user_id']}")])
    rows.append([Btn("➕ Додати за ID", callback_data="accadd")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def access_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        return await deny(update, owner_only=True)
    text, kb = await access_view()
    await update.effective_message.reply_html(text, reply_markup=kb)


async def grant(context: ContextTypes.DEFAULT_TYPE, uid: int, name: str | None) -> None:
    await asyncio.to_thread(hub.add_admin, uid, name)
    try:
        await context.bot.set_my_commands(admin_commands(), scope=BotCommandScopeChat(uid))
        await context.bot.send_message(uid, "✅ Вам надали доступ до адмін-бота.", reply_markup=menu_kb(uid))
    except TelegramError as ex:
        log.info("Новий адмін %s: %s", uid, ex)


async def on_access_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_owner(update.effective_user.id):
        return await deny(update, owner_only=True)
    data = q.data or ""
    if data.startswith("accok:"):
        uid = int(data[6:])
        name = (await asyncio.to_thread(hub.access_request_name, uid)
                or await asyncio.to_thread(hub.user_name, uid))
        await grant(context, uid, name)
        await q.answer("✅ Доступ надано")
    elif data.startswith("accdel:"):
        uid = int(data[7:])
        await asyncio.to_thread(hub.remove_admin, uid)
        try:
            await context.bot.delete_my_commands(scope=BotCommandScopeChat(uid))
        except TelegramError:
            pass
        await q.answer("Прибрано")
    await edit(q, *(await access_view()))


# ---------- діалоги: новий бот, бан за ID, доступ за ID ----------

NB_TITLE, NB_TOKEN, BAN_ID, ACC_ID, BADM_ID = range(5)
TEXT_IN = filters.TEXT & ~filters.COMMAND & ~MENU


async def newbot_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        "🆕 Як назвати бота? Можна кирилицею, до 40 символів (наприклад, «Магазин квітів»).\n"
        "/cancel — скасувати.")
    return NB_TITLE


async def newbot_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    title = " ".join(update.effective_message.text.split())
    if not 1 <= len(title) <= 40:
        await update.effective_message.reply_text("Назва має бути від 1 до 40 символів. Спробуйте ще:")
        return NB_TITLE
    if title in hub.titles().values() or manager.exists(title):
        await update.effective_message.reply_text("Бот із такою назвою вже є. Інша назва:")
        return NB_TITLE
    slug = manager.free_slug(title)
    context.user_data["newbot"] = (title, slug)
    await update.effective_message.reply_html(
        f"Назва: <b>{e(title)}</b> (тека на телефоні: <code>{slug}</code>)\n\n"
        "Тепер надішліть токен від @BotFather (/newbot там). "
        "Повідомлення з токеном я одразу видалю з чату.")
    return NB_TOKEN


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
        return NB_TOKEN
    owner = manager.token_owner(token)
    if owner:
        await chat.send_message(f"Цей токен уже використовує бот «{owner}». Інший токен або /cancel.")
        return NB_TOKEN
    try:
        async with telegram.Bot(token) as b:
            me = await b.get_me()
    except telegram.error.InvalidToken:
        await chat.send_message("Telegram не прийняв токен. Перевірте його й надішліть ще раз або /cancel.")
        return NB_TOKEN
    except TelegramError as ex:
        await chat.send_message(f"Не вдалося перевірити токен: {ex}. Спробуйте ще раз або /cancel.")
        return NB_TOKEN
    title, slug = context.user_data.pop("newbot")
    if manager.exists(slug):
        slug = manager.free_slug(title)
    try:
        manager.create(slug, token, {"ADMIN_ID": ",".join(map(str, sorted(OWNERS))),
                                     "TZ": os.environ.get("TZ", "Europe/Kyiv")})
        await asyncio.to_thread(hub.set_bot_meta, slug, title, me.username)
    except OSError as ex:
        await chat.send_message(f"❌ Не вдалося створити теку: {ex}")
        return ConversationHandler.END
    status = await chat.send_message(
        f"✅ Токен від @{me.username}. Створив «{title}», ставлю залежності (це може зайняти "
        "кілька хвилин)…")
    context.application.create_task(finish_newbot(slug, title, me.username, status), update=update)
    return ConversationHandler.END


async def finish_newbot(slug: str, title: str, username: str, status_msg) -> None:
    ok, out = await manager.install(slug)
    if not ok:
        await status_msg.edit_text(
            f"❌ «{title}»: не вдалося встановити залежності. Бот створено, але вимкнено.\n\n"
            f"{out[-3000:]}")
        return
    manager.enable(slug)
    await status_msg.edit_text(
        f"🚀 Бот «{title}» (@{username}) створено й запускаю. За кілька секунд він має "
        f"відповісти на /start: https://t.me/{username}\nКерування: «{B_BOTS}».")


def id_from_message(msg) -> tuple[int | None, str | None]:
    """ID користувача з тексту (число) або з пересланого повідомлення."""
    origin = msg.forward_origin
    if isinstance(origin, MessageOriginUser):
        return origin.sender_user.id, who(origin.sender_user)
    if origin is not None:
        return None, None
    text = (msg.text or "").strip()
    return (int(text), None) if text.isdigit() else (None, None)


ASK_ID = ("Надішліть числовий ID користувача або перешліть сюди будь-яке його повідомлення.\n"
          "/cancel — скасувати.")
BAD_ID = ("Не бачу ID. Надішліть число або перешліть повідомлення (якщо користувач приховав "
          "пересилання — лише число). /cancel — скасувати.")


async def ban_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    scope = q.data.split(":", 1)[1]
    context.user_data["ban_scope"] = scope
    await q.answer()
    place = "в усій мережі" if scope == hub.ALL else f"у «{hub.titles().get(scope, scope)}»"
    await q.message.reply_text(f"🚫 Бан {place}. {ASK_ID}")
    return BAN_ID


async def ban_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    uid, name = id_from_message(update.effective_message)
    if uid is None:
        await update.effective_message.reply_text(BAD_ID)
        return BAN_ID
    if name:
        await asyncio.to_thread(hub.remember_name, uid, name)
    scope = context.user_data.pop("ban_scope", hub.ALL)
    await update.effective_message.reply_text(await do_ban(scope, uid, update.effective_user.id))
    text, kb = await bans_view(None if scope == hub.ALL else scope)
    await update.effective_message.reply_html(text, reply_markup=kb)
    return ConversationHandler.END


async def acc_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not is_owner(update.effective_user.id):
        await deny(update, owner_only=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await update.effective_message.reply_text(f"👥 Додати в білий список. {ASK_ID}")
    return ACC_ID


async def acc_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    uid, name = id_from_message(update.effective_message)
    if uid is None:
        await update.effective_message.reply_text(BAD_ID)
        return ACC_ID
    await grant(context, uid, name or hub.user_name(uid))
    await update.effective_message.reply_text(f"✅ {name or uid} тепер має доступ.")
    text, kb = await access_view()
    await update.effective_message.reply_html(text, reply_markup=kb)
    return ConversationHandler.END


async def conv_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    for k in ("newbot", "ban_scope", "badm_bot"):
        context.user_data.pop(k, None)
    await update.effective_message.reply_text("Скасовано.", reply_markup=menu_kb(update.effective_user.id))
    return ConversationHandler.END


async def menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка меню: і поза діалогом, і посеред нього (тоді діалог скасовується)."""
    text = update.effective_message.text
    for k in ("newbot", "ban_scope", "badm_bot"):
        context.user_data.pop(k, None)
    if text == B_NEW:
        return await newbot_start(update, context)
    if text == B_BOTS:
        await bots_cmd(update, context)
    elif text == B_STATS:
        await stats_cmd(update, context)
    elif text == B_TICKETS:
        await tickets_cmd(update, context)
    elif text == B_BANS:
        await bans_cmd(update, context)
    elif text == B_ACCESS:
        await access_cmd(update, context)
    elif text == B_HELP and _help_handler:
        await _help_handler(update, context)
    return ConversationHandler.END


_help_handler = None
EXTRA_COMMANDS: list[tuple[str, str]] = []  # команди самого бота (bot.py), додаються в меню адмінів


def admin_commands() -> list[tuple[str, str]]:
    return COMMANDS + EXTRA_COMMANDS


# ---------- підтримка ----------

MEDIA_KINDS = ("photo", "document", "voice", "video", "audio")
MEDIA_NAMES = {"photo": "фото", "document": "файл", "voice": "голосове", "video": "відео", "audio": "аудіо"}
MEDIA_FILTER = filters.PHOTO | filters.Document.ALL | filters.VOICE | filters.VIDEO | filters.AUDIO


def media_of(msg) -> tuple[str, str, str | None] | None:
    """(вид, file_id, ім'я файлу) вкладення повідомлення або None."""
    if msg.photo:
        return "photo", msg.photo[-1].file_id, None
    for k in MEDIA_KINDS[1:]:
        obj = getattr(msg, k, None)
        if obj:
            return k, obj.file_id, getattr(obj, "file_name", None)
    return None


async def copy_media(src: telegram.Bot, dst: telegram.Bot, chat_id: int, kind: str, file_id: str,
                     caption: str | None = None, filename: str | None = None, **kw):
    """Пересилає файл між різними ботами: file_id чинний лише в боті, що його отримав,
    тож файл завантажується токеном src і відправляється заново токеном dst (до 20 МБ)."""
    f = await src.get_file(file_id)
    data = bytes(await f.download_as_bytearray())
    send = {"photo": dst.send_photo, "document": dst.send_document, "voice": dst.send_voice,
            "video": dst.send_video, "audio": dst.send_audio}[kind]
    if filename is None and f.file_path:
        filename = os.path.basename(f.file_path)
    return await send(chat_id, data, caption=caption, filename=filename, **kw)


def ticket_view(t, title: str, mode: str = "full") -> tuple[str, InlineKeyboardMarkup]:
    """Звернення t у головному адмін-боті. mode: "full" — повністю (звернення для вас),
    "note" — коротке сповіщення про звернення, яке веде адмін бота."""
    status = hub.STATUSES.get(t["status"], t["status"])
    head = f"🆘 <b>{e(title)}</b> · #{t['id']} · {e(t['user_name'] or '?')} (<code>{t['user_id']}</code>)"
    lines = []
    if mode == "note":
        lines.append(f"🆕 <b>Новий запит</b> у «{e(title)}» · #{t['id']} · {e(t['user_name'] or '?')}")
        lines.append("Веде адмін бота; вам — для відома.")
    else:
        lines.append(head)
    if t["from_admin"]:
        lines.append("🛡 <b>Від адміністратора бота</b>")
    if mode != "note" and t["escalated_by"]:
        lines.append(f"⬆️ Передав адмін бота: {e(t['escalated_by'])}")
    lines.append(f"Статус: {status}")
    if mode != "note":
        kind = t["file_type"] if t["file_id"] else None
        attach = f"📎 {MEDIA_NAMES.get(kind, kind)}\n" if kind else ""
        lines.append(f"\n{attach}{e(t['text'])}\n")
        lines.append("<i>Відповідайте реплаєм (текстом, фото чи файлом) на це повідомлення.</i>")
    m = "n" if mode == "note" else "f"
    rows = [[Btn(("• " if s == t["status"] else "") + label, callback_data=f"tst:{t['id']}:{s}:{m}")
             for s, label in hub.STATUSES.items() if s != "new"]]
    if mode != "note" and t["user_id"] and not t["from_admin"]:
        rows.append([Btn(f"🚫 Бан у «{title}»"[:40], callback_data=f"ban:{t['bot']}:{t['user_id']}"),
                     Btn("⛔ Бан у мережі", callback_data=f"ban:*:{t['user_id']}")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def notify_new_tickets(app: Application) -> None:
    """Коротке «новий запит» власникам про кожне звернення, яке веде адмін бота."""
    new = await asyncio.to_thread(hub.unnotified_tickets)
    if not new:
        return
    titles = await asyncio.to_thread(hub.titles)
    for t in new:
        text, kb = ticket_view(t, titles.get(t["bot"], t["bot"]), "note")
        sent = []
        for o in OWNERS:
            try:
                m = await app.bot.send_message(o, text, parse_mode="HTML", reply_markup=kb)
                sent.append((o, m.message_id))
            except TelegramError as ex:
                log.warning("Сповіщення про звернення %s власнику %s: %s", t["id"], o, ex)
        if sent or not OWNERS:
            await asyncio.to_thread(hub.mark_owner_notified, t["id"], sent)


async def on_status_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await deny(update)
    try:
        _, tid, status, mode = (q.data or "").split(":")
        tid = int(tid)
    except ValueError:
        return await q.answer()
    if status not in hub.STATUSES:
        return await q.answer()
    t = await asyncio.to_thread(hub.ticket, tid)
    if not t:
        return await q.answer("Звернення не знайдено", show_alert=True)
    await asyncio.to_thread(hub.set_status, tid, status)
    await q.answer(hub.STATUSES[status])
    title = (await asyncio.to_thread(hub.titles)).get(t["bot"], t["bot"])
    await edit(q, *ticket_view(await asyncio.to_thread(hub.ticket, tid), title,
                               "note" if mode == "n" else "full"))


# ---------- розділ «Запити» ----------

def tickets_view() -> tuple[str, InlineKeyboardMarkup]:
    titles = hub.titles()
    open_t = hub.open_tickets(30)
    if not open_t:
        return "🆘 Відкритих запитів немає.", InlineKeyboardMarkup([[Btn("🔃 Оновити", callback_data="tks")]])
    lines = ["🆘 <b>Відкриті запити</b> (нові й у роботі, нові спершу)"]
    rows = []
    for t in open_t:
        icon = hub.STATUSES.get(t["status"], "").split(" ")[0]
        who_ = "у вас" if t["to_owner"] else "веде адмін бота"
        adm = " · 🛡" if t["from_admin"] else ""
        title = titles.get(t["bot"], t["bot"])
        lines.append(f"{icon} #{t['id']} · <b>{e(title)}</b> · {e(t['user_name'] or '?')}{adm} · {who_}")
        rows.append([Btn(f"{icon} #{t['id']} {title}: {t['text']}"[:60], callback_data=f"tk:{t['id']}")])
    rows.append([Btn("🔃 Оновити", callback_data="tks")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def tickets_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    text, kb = await asyncio.to_thread(tickets_view)
    await update.effective_message.reply_html(text, reply_markup=kb)


async def on_tickets_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(update):
        return await deny(update)
    if q.data == "tks":
        await q.answer()
        return await edit(q, *(await asyncio.to_thread(tickets_view)))
    t = await asyncio.to_thread(hub.ticket, int(q.data.split(":", 1)[1]))
    if not t:
        return await q.answer("Звернення не знайдено", show_alert=True)
    await q.answer()
    title = (await asyncio.to_thread(hub.titles)).get(t["bot"], t["bot"])
    text, kb = ticket_view(t, title, "full")
    m = await q.message.reply_html(text, reply_markup=kb)
    # Реплай на цю картку теж відповідає користувачу.
    await asyncio.to_thread(hub.mark_owner_notified, t["id"], [(m.chat_id, m.message_id)])


async def forward_tickets(app: Application) -> None:
    pending = await asyncio.to_thread(hub.pending_tickets)
    if not pending:
        return
    titles = await asyncio.to_thread(hub.titles)
    recipients = await asyncio.to_thread(admin_ids)
    for t in pending:
        title = titles.get(t["bot"], t["bot"])
        kind = t["file_type"] if t["file_id"] else None
        text, kb = ticket_view(t, title, "full")
        src_token = manager.bot_token(t["bot"]) if kind else None
        sent = []
        for admin in recipients:
            try:
                m = await app.bot.send_message(admin, text, parse_mode="HTML", reply_markup=kb)
                sent.append((admin, m.message_id))
            except TelegramError as ex:
                log.warning("Не вдалося переслати звернення %s адміну %s: %s", t["id"], admin, ex)
                continue
            if kind:
                try:
                    if not src_token:
                        raise TelegramError("немає токена бота-джерела")
                    async with telegram.Bot(src_token) as src:
                        fm = await copy_media(src, app.bot, admin, kind, t["file_id"],
                                              caption=f"📎 до звернення #{t['id']}",
                                              reply_to_message_id=m.message_id)
                    sent.append((admin, fm.message_id))  # реплай на файл теж іде користувачу
                except Exception as ex:
                    log.warning("Вкладення звернення %s: %s", t["id"], ex)
                    try:
                        await app.bot.send_message(admin, f"⚠️ Не вдалося переслати вкладення: {e(ex)}",
                                                   parse_mode="HTML", reply_to_message_id=m.message_id)
                    except TelegramError:
                        pass
        if sent:
            await asyncio.to_thread(hub.mark_forwarded, t["id"], sent)


async def support_loop(app: Application) -> None:
    while True:
        try:
            await forward_tickets(app)
            await notify_new_tickets(app)
        except Exception:
            log.exception("support_loop")
        await asyncio.sleep(SUPPORT_POLL)


async def auto_update_templates(app: Application) -> None:
    """При старті адмін-бота: шаблонні боти з автооновленням отримують свіжий шаблон."""
    done = []
    latest = manager.template_version()
    for n in manager.list_bots():
        if (manager.kind(n) == "template" and manager.autoupdate_on(n)
                and manager.bot_template_version(n) != latest):
            try:
                done.append(f"✅ {n}: {await manager.template_update(n)}")
            except Exception as ex:
                log.exception("auto_update_templates %s", n)
                done.append(f"❌ {n}: {ex}")
    if done:
        for a in OWNERS:
            try:
                await app.bot.send_message(a, "🔄 Автооновлення ботів із шаблону:\n" + "\n".join(done))
            except TelegramError as ex:
                log.warning("auto_update_templates notify: %s", ex)


_bg: list[asyncio.Task] = []


async def on_start(app: Application) -> None:
    """post_init: команди меню адмінам, username цього бота, фонові задачі."""
    for a in OWNERS | {r["user_id"] for r in hub.admins()}:
        try:
            await app.bot.set_my_commands(admin_commands(), scope=BotCommandScopeChat(a))
        except TelegramError as ex:
            log.warning("set_my_commands для адміна %s: %s", a, ex)
    try:
        hub.set_bot_meta(SELF, None, app.bot.username)
    except Exception as ex:
        log.warning("set_bot_meta: %s", ex)
    if OWNERS:
        _bg.append(asyncio.create_task(support_loop(app)))
    _bg.append(asyncio.create_task(auto_update_templates(app)))


async def stop_background(app: Application) -> None:
    for t in _bg:
        t.cancel()
    _bg.clear()


async def try_support_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Якщо адмін відповів реплаєм на звернення (текстом або файлом) — надсилає відповідь
    користувачу від імені того бота. True, якщо це була відповідь на звернення."""
    msg = update.effective_message
    media = media_of(msg) if msg else None
    if not (msg and msg.reply_to_message and (msg.text or media)
            and await asyncio.to_thread(is_admin, update)):
        return False
    t = await asyncio.to_thread(hub.ticket_by_admin_msg, msg.chat_id, msg.reply_to_message.message_id)
    if not t:
        return False
    token = manager.bot_token(t["bot"])
    if not token:
        await msg.reply_text(f"❌ Не знайшов токен бота «{t['bot']}» (його видалено?).")
        return True
    bot_admins = await asyncio.to_thread(hub.bot_admins, t["bot"])
    try:
        async with telegram.Bot(token) as b:
            if media:
                kind, file_id, filename = media
                caption = "💬 Відповідь підтримки" + (f":\n\n{msg.caption}" if msg.caption else "")
                await copy_media(context.bot, b, t["chat_id"], kind, file_id,
                                 caption=caption[:1024], filename=filename)
            else:
                await b.send_message(t["chat_id"], f"💬 Відповідь підтримки:\n\n{msg.text}")
            # Адміни бота бачать, що власник відповів (у чаті свого бота).
            copy = (f"👑 Власник відповів на звернення #{t['id']} ({t['user_name'] or '?'}):\n\n"
                    + (msg.text or msg.caption or f"[{MEDIA_NAMES.get(media[0], 'вкладення')}]"))
            for a in bot_admins:
                try:
                    await b.send_message(a["user_id"], copy[:4000])
                except TelegramError as ex:
                    log.info("Копія відповіді адміну бота %s: %s", a["user_id"], ex)
    except TelegramError as ex:
        await msg.reply_text(f"❌ Не вдалося надіслати: {ex}")
        return True
    await asyncio.to_thread(hub.mark_answered, t["id"])
    await asyncio.to_thread(hub.start_work, t["id"])
    await msg.reply_text("✅ Відповідь надіслано. Коли питання закрите — позначте «✅ Вирішено».")
    return True


async def support_media_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await try_support_reply(update, context)


def register(app: Application, help_handler=None) -> None:
    """Реєструє guard (group=-2), діалоги, меню й кнопки. help_handler — для кнопки «Допомога»."""
    global _help_handler
    _help_handler = help_handler
    # Діалоги починаються й кнопками; далі йде текст, тож per_message не потрібен.
    warnings.filterwarnings("ignore", message="If 'per_message=False'", category=PTBUserWarning)
    app.add_handler(TypeHandler(Update, guard), group=-2)
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("newbot", newbot_start),
                      MessageHandler(filters.Text([B_NEW]), newbot_start),
                      CallbackQueryHandler(newbot_start, pattern=r"^newbot$"),
                      CallbackQueryHandler(ban_start, pattern=r"^banadd:"),
                      CallbackQueryHandler(acc_start, pattern=r"^accadd$"),
                      CallbackQueryHandler(badm_start, pattern=r"^badmadd:")],
        states={
            NB_TITLE: [MessageHandler(TEXT_IN, newbot_title)],
            NB_TOKEN: [MessageHandler(TEXT_IN, newbot_token)],
            BAN_ID: [MessageHandler((TEXT_IN | filters.FORWARDED) & ~MENU, ban_id)],
            ACC_ID: [MessageHandler((TEXT_IN | filters.FORWARDED) & ~MENU, acc_id)],
            BADM_ID: [MessageHandler((TEXT_IN | filters.FORWARDED) & ~MENU, badm_id)],
        },
        fallbacks=[CommandHandler("cancel", conv_cancel), MessageHandler(MENU, menu_button)],
        allow_reentry=True,
    ))
    app.add_handler(MessageHandler(MENU, menu_button))
    # Реплай файлом на звернення (текстові реплаї ловить echo у bot.py через try_support_reply).
    app.add_handler(MessageHandler(filters.REPLY & MEDIA_FILTER, support_media_reply))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("bots", bots_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("bans", bans_cmd))
    app.add_handler(CommandHandler("tickets", tickets_cmd))
    app.add_handler(CallbackQueryHandler(on_status_button, pattern=r"^tst:"))
    app.add_handler(CallbackQueryHandler(on_tickets_button, pattern=r"^(tks$|tk:)"))
    app.add_handler(CommandHandler("access", access_cmd))
    app.add_handler(CallbackQueryHandler(on_admin_button, pattern=r"^(bots$|bot:|act:|rb:|rbt:|delok:)"))
    app.add_handler(CallbackQueryHandler(on_bans_button, pattern=r"^(bans:|unban:|ban:)"))
    app.add_handler(CallbackQueryHandler(on_access_button, pattern=r"^(accok:|accdel:)"))
    app.add_handler(CallbackQueryHandler(on_bot_admins_button, pattern=r"^(badm:|badmdel:)"))
