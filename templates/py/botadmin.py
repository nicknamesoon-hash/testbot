"""Адміністрування окремого бота: підтримка, власні адміни, бани, статистика.

Адміни бота (таблиця bot_admins у hub.py) отримують звернення користувачів прямо в чат цього
бота й відповідають на них реплаєм. Кнопкою «⬆️ Власнику» звернення передається власнику мережі
(ADMIN_ID у .env) у головний адмін-бот; його відповідь іде користувачу від імені цього бота, а
адміни бота отримують її копію. Поки в бота немає адмінів, звернення одразу йдуть власнику.

Власники (ADMIN_ID) мають у боті ті самі права, що й адміни, і ще можуть прибирати адмінів.
Підключення в bot.py: botadmin.register(app) у main(), await botadmin.on_start(app) у post_init,
botadmin.create_ticket(...) для звернень.
"""
import asyncio
import html
import logging
import os

from telegram import (
    BotCommandScopeChat,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup,
    MessageOriginUser,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import hub

log = logging.getLogger("botadmin")

NAME = os.environ.get("BOT_NAME", os.path.basename(os.path.dirname(os.path.abspath(__file__))))
OWNERS = {int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.isdigit()}

USER_COMMANDS = [("start", "Почати"), ("support", "Написати в підтримку"), ("help", "Довідка")]
ADMIN_COMMANDS = USER_COMMANDS + [("admin", "Адмін-меню бота")]
MEDIA = filters.PHOTO | filters.Document.ALL | filters.VOICE | filters.VIDEO | filters.AUDIO

ASK_ID = ("Надішліть числовий ID користувача або перешліть сюди будь-яке його повідомлення.\n"
          "/cancel — скасувати.")
STATE = "botadmin_wait"  # user_data: що адмін зараз вводить ("admin" або "ban")


def e(s) -> str:
    return html.escape(str(s))


def who(u) -> str:
    return u.full_name + (f" @{u.username}" if u.username else "")


def is_owner(uid: int | None) -> bool:
    return uid in OWNERS


def is_admin(uid: int | None) -> bool:
    return uid is not None and (uid in OWNERS or hub.is_bot_admin(NAME, uid))


async def admin_check(update: Update) -> bool:
    u = update.effective_user
    return bool(u) and await asyncio.to_thread(is_admin, u.id)


# ---------- звернення: від користувача до адмінів бота ----------

def status_row(tid: int, status: str) -> list:
    return [Btn(("• " if s == status else "") + label, callback_data=f"ba:st:{tid}:{s}")
            for s, label in hub.STATUSES.items() if s != "new"]


def ticket_view(t) -> tuple[str, InlineKeyboardMarkup]:
    """Повідомлення про звернення t (рядок tickets) для адмінів бота."""
    lines = [f"🆘 <b>Звернення #{t['id']}</b> · {e(t['user_name'] or '?')} (<code>{t['user_id']}</code>)"]
    if t["from_admin"]:
        lines.append("🛡 <b>Від адміністратора бота</b>")
    lines.append(f"Статус: {hub.STATUSES.get(t['status'], t['status'])}")
    if t["escalated_by"]:
        lines.append(f"⬆️ Передано власнику ({e(t['escalated_by'])}). Його відповідь прийде і сюди.")
    lines.append(f"\n{e(t['text'])}\n")
    lines.append("<i>Відповідайте реплаєм (текстом, фото чи файлом). «⬆️ Власнику» — передати "
                 "власнику мережі.</i>")
    row = []
    if t["user_id"] and not t["from_admin"]:
        row.append(Btn("🚫 Бан у боті", callback_data=f"ba:ban:{t['user_id']}"))
    if not t["to_owner"]:
        row.append(Btn("⬆️ Власнику", callback_data=f"ba:esc:{t['id']}"))
    rows = [status_row(t["id"], t["status"])] + ([row] if row else [])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def create_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
                        media: tuple[str, str] | None = None) -> bool:
    """Зберігає звернення й доставляє його адмінам бота (або власнику, якщо адмінів немає чи
    звернення написав сам адмін). True, якщо звернення прийнято."""
    u, msg = update.effective_user, update.effective_message
    name = who(u) if u else "?"
    kind, file_id = media or (None, None)
    from_admin = await admin_check(update)
    # Звернення адміна адресоване власнику: колегам-адмінам його не розсилаємо.
    admins = [] if from_admin else await asyncio.to_thread(hub.bot_admins, NAME)
    tid = await asyncio.to_thread(hub.add_ticket, NAME, update.effective_chat.id, u.id if u else None,
                                  name, text, file_id, kind, not admins, from_admin)
    if tid is None:
        return False
    if admins:
        t = await asyncio.to_thread(hub.ticket, tid)
        view_text, kb = ticket_view(t)
        sent = []
        for a in admins:
            try:
                m = await context.bot.send_message(a["user_id"], view_text, parse_mode="HTML", reply_markup=kb)
                sent.append((a["user_id"], m.message_id))
                if media:  # той самий бот: file_id чинний, достатньо скопіювати повідомлення
                    c = await msg.copy(a["user_id"], reply_to_message_id=m.message_id)
                    sent.append((a["user_id"], c.message_id))
            except TelegramError as ex:
                log.warning("Звернення %s адміну %s: %s", tid, a["user_id"], ex)
        if sent:
            await asyncio.to_thread(hub.add_bot_ticket_msgs, NAME, tid, sent)
        else:  # жоден адмін не отримав (напр., ще не запускав бота) — нехай побачить власник
            await asyncio.to_thread(hub.set_to_owner, tid)
    return True


async def reply_to_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Реплай адміна на звернення в чаті бота — відповідь користувачу. True, якщо це був він."""
    msg = update.effective_message
    if not (msg and msg.reply_to_message and (msg.text or msg.effective_attachment)):
        return False
    t = await asyncio.to_thread(hub.ticket_by_bot_msg, NAME, msg.chat_id, msg.reply_to_message.message_id)
    if not t:
        return False
    try:
        if msg.text:
            await context.bot.send_message(t["chat_id"], f"💬 Відповідь підтримки:\n\n{msg.text}")
        else:
            caption = "💬 Відповідь підтримки" + (f":\n\n{msg.caption}" if msg.caption else "")
            await msg.copy(t["chat_id"], caption=caption[:1024])
    except TelegramError as ex:
        await msg.reply_text(f"❌ Не вдалося надіслати: {ex}")
        return True
    await asyncio.to_thread(hub.mark_answered, t["id"])
    await asyncio.to_thread(hub.start_work, t["id"])
    await msg.reply_text("✅ Відповідь надіслано. Коли питання закрите — позначте «✅ Вирішено» під зверненням.")
    return True


# ---------- адмін-меню ----------

def tickets_view() -> tuple[str, InlineKeyboardMarkup]:
    rows_db = [t for t in hub.open_tickets(100) if t["bot"] == NAME][:20]
    lines = ["🆘 <b>Відкриті звернення</b>" if rows_db else "🆘 Відкритих звернень немає."]
    for t in rows_db:
        icon = hub.STATUSES.get(t["status"], "").split(" ")[0]
        owner = " · ⬆️ у власника" if t["to_owner"] else ""
        lines.append(f"{icon} #{t['id']} · {e(t['user_name'] or '?')}{owner}: {e(t['text'][:60])}")
    return "\n".join(lines), InlineKeyboardMarkup([back()])


def menu_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = [[Btn("🆘 Звернення", callback_data="ba:tickets"), Btn("📊 Статистика", callback_data="ba:stats")],
            [Btn("🚫 Бани", callback_data="ba:bans"), Btn("👥 Адміни бота", callback_data="ba:admins")]]
    role = "власник мережі" if is_owner(uid) else "адміністратор"
    return (f"🛠 <b>Адмін-меню бота</b> ({role})\n"
            "Звернення з /support приходять сюди; відповідайте на них реплаєм."), InlineKeyboardMarkup(rows)


def back() -> list:
    return [Btn("⬅️ Меню", callback_data="ba:menu")]


def stats_view() -> tuple[str, InlineKeyboardMarkup]:
    u = hub.usage_stats(NAME)
    admins = len(hub.bot_admins(NAME))
    text = ("📊 <b>Статистика</b>\n"
            f"👤 Користувачі: сьогодні {u['users_today']} · 7 днів {u['users_7d']} · усього {u['users_total']}\n"
            f"💬 Повідомлення: сьогодні {u['msgs_today']} · 7 днів {u['msgs_7d']} · усього {u['msgs_total']}\n"
            f"🆘 Відкритих звернень: {u['open_tickets']}\n"
            f"👥 Адмінів бота: {admins}")
    return text, InlineKeyboardMarkup([back()])


def bans_view() -> tuple[str, InlineKeyboardMarkup]:
    rows_db = hub.list_bans(NAME)
    lines = ["🚫 <b>Бани</b>"]
    if not rows_db:
        lines.append("Нікого не заблоковано.")
    rows = []
    for r in rows_db[:40]:
        name = hub.user_name(r["user_id"]) or str(r["user_id"])
        if r["bot"] == hub.ALL:
            lines.append(f"• {e(name)} (<code>{r['user_id']}</code>) — у всій мережі (знімає власник)")
        else:
            lines.append(f"• {e(name)} (<code>{r['user_id']}</code>)")
            rows.append([Btn(f"✅ Розбанити {name}"[:60], callback_data=f"ba:unban:{r['user_id']}")])
    rows.append([Btn("➕ Забанити за ID", callback_data="ba:banadd")])
    rows.append(back())
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def admins_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    admins = hub.bot_admins(NAME)
    lines = ["👥 <b>Адміни бота</b>",
             "Їм приходять звернення користувачів." if admins else
             "Адмінів ще немає: звернення йдуть власнику мережі."]
    rows = []
    for r in admins:
        name = r["name"] or str(r["user_id"])
        lines.append(f"• {e(name)} (<code>{r['user_id']}</code>)")
        if is_owner(uid):
            rows.append([Btn(f"❌ Прибрати {name}"[:60], callback_data=f"ba:admdel:{r['user_id']}")])
    if not is_owner(uid) and admins:
        lines.append("\nПрибрати адміна може лише власник мережі.")
    rows.append([Btn("➕ Додати адміна", callback_data="ba:admadd")])
    rows.append(back())
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show(q, view) -> None:
    text, kb = await asyncio.to_thread(view) if not isinstance(view, tuple) else view
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramError as ex:
        if "not modified" not in str(ex):
            raise


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await admin_check(update):
        return  # для звичайних користувачів команди немає
    context.user_data.pop(STATE, None)
    text, kb = await asyncio.to_thread(menu_view, update.effective_user.id)
    await update.effective_message.reply_html(text, reply_markup=kb)


async def do_ban(uid: int, by: int) -> str:
    if uid in OWNERS or await asyncio.to_thread(hub.is_bot_admin, NAME, uid):
        return "Адміна чи власника забанити не можна."
    await asyncio.to_thread(hub.ban, NAME, uid, by)
    name = await asyncio.to_thread(hub.user_name, uid) or uid
    return f"🚫 {name} заблоковано в цьому боті."


async def add_admin(context: ContextTypes.DEFAULT_TYPE, uid: int, name: str | None, by: int) -> str:
    added = await asyncio.to_thread(hub.add_bot_admin, NAME, uid, name or await asyncio.to_thread(hub.user_name, uid), by)
    if not added:
        return f"{name or uid} уже адмін цього бота."
    try:
        await context.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(uid))
        await context.bot.send_message(uid, "✅ Вас призначено адміністратором цього бота. Звернення "
                                            "користувачів приходитимуть сюди. /admin — меню.")
        return f"✅ {name or uid} тепер адмін бота."
    except TelegramError:
        return (f"✅ {name or uid} тепер адмін бота, але написати йому не вдалося: нехай відкриє цього "
                "бота й натисне /start, інакше звернення до нього не дійдуть.")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = update.effective_user.id
    if not await admin_check(update):
        return await q.answer("⛔ Лише для адміністраторів бота", show_alert=True)
    parts = (q.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "menu":
        await q.answer()
        return await show(q, lambda: menu_view(uid))
    if action == "stats":
        await q.answer()
        return await show(q, stats_view)
    if action == "bans":
        await q.answer()
        return await show(q, bans_view)
    if action == "admins":
        await q.answer()
        return await show(q, lambda: admins_view(uid))
    if action == "unban":
        await asyncio.to_thread(hub.unban, NAME, int(parts[2]))
        await q.answer("✅ Розбанено")
        return await show(q, bans_view)
    if action == "admdel":
        if not is_owner(uid):
            return await q.answer("Прибрати адміна може лише власник мережі.", show_alert=True)
        target = int(parts[2])
        await asyncio.to_thread(hub.remove_bot_admin, NAME, target)
        try:
            await context.bot.delete_my_commands(scope=BotCommandScopeChat(target))
        except TelegramError:
            pass
        await q.answer("Прибрано")
        return await show(q, lambda: admins_view(uid))
    if action in ("banadd", "admadd"):
        context.user_data[STATE] = "ban" if action == "banadd" else "admin"
        await q.answer()
        what = "🚫 Бан у цьому боті." if action == "banadd" else "👥 Новий адмін бота."
        return await q.message.reply_text(f"{what} {ASK_ID}")
    if action == "ban":  # кнопка під зверненням
        text = await do_ban(int(parts[2]), uid)
        return await q.answer(text, show_alert=True)
    if action == "tickets":
        await q.answer()
        return await show(q, tickets_view)
    if action in ("esc", "st"):
        tid = int(parts[2])
        t = await asyncio.to_thread(hub.ticket, tid)
        if not t or t["bot"] != NAME:
            return await q.answer("Звернення не знайдено", show_alert=True)
        if action == "esc":
            if not await asyncio.to_thread(hub.escalate, tid, who(update.effective_user)):
                return await q.answer("Це звернення вже у власника.", show_alert=True)
            await q.answer("⬆️ Передано власнику")
        else:
            status = parts[3] if len(parts) > 3 else ""
            if status not in hub.STATUSES:
                return await q.answer()
            await asyncio.to_thread(hub.set_status, tid, status)
            await q.answer(hub.STATUSES[status])
        text, kb = ticket_view(await asyncio.to_thread(hub.ticket, tid))
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        except TelegramError:
            pass
        return
    await q.answer()


def id_from_message(msg) -> tuple[int | None, str | None]:
    origin = msg.forward_origin
    if isinstance(origin, MessageOriginUser):
        return origin.sender_user.id, who(origin.sender_user)
    if origin is not None:
        return None, None
    text = (msg.text or "").strip()
    return (int(text), None) if text.isdigit() else (None, None)


async def admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """group=-1: введення ID для бану/нового адміна і реплаї на звернення. Інакше — далі."""
    if not await admin_check(update):
        return
    msg = update.effective_message
    state = context.user_data.get(STATE)
    if state:
        uid, name = id_from_message(msg)
        if uid is None:
            await msg.reply_text("Не бачу ID. Надішліть число або перешліть повідомлення "
                                 "(якщо пересилання приховане — лише число). /cancel — скасувати.")
            raise ApplicationHandlerStop
        context.user_data.pop(STATE, None)
        if name:
            await asyncio.to_thread(hub.remember_name, uid, name)
        by = update.effective_user.id
        result = await (do_ban(uid, by) if state == "ban" else add_admin(context, uid, name, by))
        await msg.reply_text(result)
        raise ApplicationHandlerStop
    if await reply_to_ticket(update, context):
        raise ApplicationHandlerStop


async def cancel_input(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return context.user_data.pop(STATE, None) is not None


async def on_start(app: Application) -> None:
    """Команди: усім — USER_COMMANDS, адмінам і власникам — ще /admin."""
    await app.bot.set_my_commands(USER_COMMANDS)
    try:
        ids = OWNERS | {r["user_id"] for r in await asyncio.to_thread(hub.bot_admins, NAME)}
    except Exception as ex:
        log.warning("bot_admins: %s", ex)
        ids = set(OWNERS)
    for uid in ids:
        try:
            await app.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(uid))
        except TelegramError as ex:
            log.info("Команди адміна %s: %s", uid, ex)


def register(app: Application) -> None:
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND & (filters.TEXT | MEDIA),
                                   admin_input), group=-1)
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ba:"))
