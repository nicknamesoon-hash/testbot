"""Підтримка й адміни окремого бота (templates/py) і передача звернень власнику.

Шаблонний bot.py завантажується як модуль tplbot (в корені вже є свій bot.py), запити до
Telegram перехоплює підмінений Bot._post (ним користуються і ExtBot, і telegram.Bot(token))."""
import asyncio
import importlib.util
import os
import sys
from unittest import mock

from helpers import ROOT, TempBots, hub

import telegram
from telegram import Update
from telegram.error import Forbidden

TPL = os.path.join(ROOT, "templates", "py")
sys.path.insert(0, TPL)  # botadmin.py шаблону
import botadmin  # noqa: E402

_spec = importlib.util.spec_from_file_location("tplbot", os.path.join(TPL, "bot.py"))
tplbot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tplbot)

import admin  # noqa: E402

BOT = "shop"
OWNER, BOT_ADMIN, USER, OTHER = 42, 500, 900, 600


class Base(TempBots):
    def setUp(self):
        super().setUp()
        self.calls: list[tuple[str, dict]] = []
        self.fail_for: set[int] = set()  # chat_id, яким надсилання падає (бот заблоковано)
        botadmin.NAME = tplbot.NAME = BOT
        botadmin.OWNERS = admin.OWNERS = {OWNER}
        self.next_id = 100

    async def fake_post(self, endpoint, data=None):
        data = dict(data or {})
        self.calls.append((endpoint, data))
        if endpoint == "getMe":
            return {"id": 1, "is_bot": True, "first_name": "T", "username": "t_bot"}
        if endpoint in ("sendMessage", "copyMessage", "editMessageText"):
            chat = int(data.get("chat_id", 0))
            if chat in self.fail_for:
                raise Forbidden("bot was blocked by the user")
            self.next_id += 1
            if endpoint == "copyMessage":
                return {"message_id": self.next_id}
            return {"message_id": self.next_id, "date": 0, "chat": {"id": chat, "type": "private"}}
        return True

    def patched(self):
        outer = self

        async def post(bot_self, endpoint, data=None, **kw):
            return await outer.fake_post(endpoint, data)
        return mock.patch.object(telegram.Bot, "_post", post)

    def run_tpl(self, *updates: dict) -> None:
        async def go():
            with self.patched():
                app = tplbot.build("1:" + "A" * 35, updater=None)
                async with app:
                    for u in updates:
                        await app.process_update(Update.de_json(u, app.bot))
        asyncio.run(go())

    @staticmethod
    def message(uid: int, text: str, msg_id: int = 1, reply_to: int | None = None) -> dict:
        m = {"message_id": msg_id, "date": 0, "text": text,
             "chat": {"id": uid, "type": "private"},
             "from": {"id": uid, "is_bot": False, "first_name": f"U{uid}"}}
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if reply_to:
            m["reply_to_message"] = {"message_id": reply_to, "date": 0, "text": "t",
                                     "chat": {"id": uid, "type": "private"}}
        return {"update_id": msg_id, "message": m}

    @staticmethod
    def callback(uid: int, data: str) -> dict:
        return {"update_id": 1, "callback_query": {
            "id": "cb", "chat_instance": "x", "data": data,
            "from": {"id": uid, "is_bot": False, "first_name": "U"},
            "message": {"message_id": 5, "date": 0, "chat": {"id": uid, "type": "private"}, "text": "x"}}}

    def sent_to(self, chat: int) -> list[str]:
        return [d.get("text", "") for e, d in self.calls if e == "sendMessage" and int(d["chat_id"]) == chat]

    def answers(self) -> list[str]:
        return [d.get("text", "") for e, d in self.calls if e == "answerCallbackQuery"]

    def one_ticket(self):
        with hub.connect() as con:
            (t,) = con.execute("SELECT * FROM tickets").fetchall()
        return t


class SupportRoutingTest(Base):
    def test_without_admins_goes_to_owner(self):
        self.run_tpl(self.message(USER, "/support допоможіть"))
        t = self.one_ticket()
        self.assertEqual((t["to_owner"], t["text"]), (1, "допоможіть"))
        self.assertEqual([x["id"] for x in hub.pending_tickets()], [t["id"]])
        self.assertTrue(any("надіслано в підтримку" in s for s in self.sent_to(USER)))

    def test_with_admin_goes_to_bot_admin_only(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(USER, "/support"), self.message(USER, "зламалось", msg_id=2))
        t = self.one_ticket()
        self.assertEqual(t["to_owner"], 0)
        self.assertEqual(hub.pending_tickets(), [], "власнику не мало піти")
        (to_admin,) = self.sent_to(BOT_ADMIN)
        self.assertIn(f"Звернення #{t['id']}", to_admin)
        self.assertIn("зламалось", to_admin)

    def test_undeliverable_falls_back_to_owner(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.fail_for = {BOT_ADMIN}
        self.run_tpl(self.message(USER, "/support а"))
        self.assertEqual(self.one_ticket()["to_owner"], 1)
        self.assertEqual(len(hub.pending_tickets()), 1)

    def test_admin_reply_reaches_user(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(USER, "/support питання"))
        t = self.one_ticket()
        (chat, msg_id), = [(c, m) for c, m in self.ticket_msgs()]
        self.run_tpl(self.message(BOT_ADMIN, "ось відповідь", msg_id=7, reply_to=msg_id))
        self.assertIn("💬 Відповідь підтримки:\n\nось відповідь", self.sent_to(USER))
        self.assertEqual(hub.ticket(t["id"])["answered"], 1)
        self.assertNotIn("ось відповідь", self.sent_to(BOT_ADMIN), "реплай адміна не повинен іти луною")

    def test_user_reply_is_not_treated_as_admin_answer(self):
        self.run_tpl(self.message(USER, "привіт", msg_id=3, reply_to=1))
        self.assertEqual(self.sent_to(USER), ["привіт"])  # звичайна луна

    def test_escalate_to_owner(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(USER, "/support складне"))
        tid = self.one_ticket()["id"]
        self.run_tpl(self.callback(BOT_ADMIN, f"ba:esc:{tid}"))
        (p,) = hub.pending_tickets()
        self.assertEqual((p["id"], p["escalated_by"]), (tid, "U"))
        self.assertIn("⬆️ Передано власнику", self.answers())
        self.run_tpl(self.callback(BOT_ADMIN, f"ba:esc:{tid}"))
        self.assertTrue(any("вже у власника" in a for a in self.answers()))

    def test_ticket_from_bot_admin_goes_to_owner_marked(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        hub.add_bot_admin(BOT, OTHER, "Інший")
        self.run_tpl(self.message(BOT_ADMIN, "/support потрібна допомога власника"))
        t = self.one_ticket()
        self.assertEqual((t["from_admin"], t["to_owner"]), (1, 1))
        self.assertEqual(self.sent_to(OTHER), [], "колегам-адмінам не розсилається")
        self.assertEqual(len(hub.pending_tickets()), 1)

    def test_status_buttons_for_bot_admin(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(USER, "/support а"))
        tid = self.one_ticket()["id"]
        self.assertIn("Статус: 🆕 Новий", self.sent_to(BOT_ADMIN)[0])
        self.run_tpl(self.callback(BOT_ADMIN, f"ba:st:{tid}:done"))
        self.assertEqual(hub.ticket(tid)["status"], "done")
        edits = [d["text"] for e, d in self.calls if e == "editMessageText"]
        self.assertIn("Статус: ✅ Вирішено", edits[-1])
        self.run_tpl(self.callback(USER, f"ba:st:{tid}:ignored"))
        self.assertEqual(hub.ticket(tid)["status"], "done", "користувач не змінює статус")

    def test_admin_reply_moves_to_work(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(USER, "/support а"))
        (_, msg_id), = self.ticket_msgs()
        self.run_tpl(self.message(BOT_ADMIN, "дивлюсь", msg_id=8, reply_to=msg_id))
        self.assertEqual(self.one_ticket()["status"], "work")

    def ticket_msgs(self):
        with hub.connect() as con:
            return [(r[0], r[1]) for r in con.execute("SELECT admin_chat, msg_id FROM bot_ticket_msgs")]


class BotAdminRightsTest(Base):
    def test_stranger_has_no_admin_menu(self):
        self.run_tpl(self.message(USER, "/admin"))
        self.assertEqual(self.sent_to(USER), [])
        self.run_tpl(self.callback(USER, "ba:stats"))
        self.assertTrue(any("Лише для адміністраторів" in a for a in self.answers()))

    def test_bot_admin_opens_menu_and_adds_admin(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.message(BOT_ADMIN, "/admin"))
        self.assertTrue(any("Адмін-меню бота" in s for s in self.sent_to(BOT_ADMIN)))
        self.run_tpl(self.callback(BOT_ADMIN, "ba:admadd"), self.message(BOT_ADMIN, str(OTHER), msg_id=9))
        self.assertTrue(hub.is_bot_admin(BOT, OTHER))
        self.assertTrue(any("Вас призначено адміністратором" in s for s in self.sent_to(OTHER)))

    def test_only_owner_removes_admins(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        hub.add_bot_admin(BOT, OTHER, "Інший")
        self.run_tpl(self.callback(BOT_ADMIN, f"ba:admdel:{OTHER}"))
        self.assertTrue(hub.is_bot_admin(BOT, OTHER))
        self.run_tpl(self.callback(OWNER, f"ba:admdel:{OTHER}"))
        self.assertFalse(hub.is_bot_admin(BOT, OTHER))

    def test_ban_from_ticket_but_not_admins(self):
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        self.run_tpl(self.callback(BOT_ADMIN, f"ba:ban:{USER}"), self.callback(BOT_ADMIN, f"ba:ban:{OWNER}"))
        self.assertTrue(hub.is_banned(BOT, USER))
        self.assertFalse(hub.is_banned("other-bot", USER), "бан лише в цьому боті")
        self.assertFalse(hub.is_banned(BOT, OWNER))
        self.run_tpl(self.message(USER, "/start"))
        self.assertIn("⛔ Вас заблоковано адміністратором.", self.sent_to(USER))


class OwnerSideTest(Base):
    """Головний адмін-бот: пересилання переданих звернень і копія відповіді адмінам бота."""

    def run_main(self, coro_fn):
        async def go():
            with self.patched():
                app = telegram.ext.Application.builder().token("2:" + "B" * 35).updater(None).build()
                admin.register(app)
                async with app:
                    await coro_fn(app)
        asyncio.run(go())

    def make_bot_folder(self):
        d = os.path.join(self.bots, BOT)
        os.makedirs(d)
        with open(os.path.join(d, ".env"), "w") as f:
            f.write("BOT_TOKEN=3:" + "C" * 35 + "\n")

    def test_owner_gets_short_note_for_bot_admin_tickets(self):
        self.make_bot_folder()
        hub.set_bot_meta(BOT, "Магазин", None)
        tid = hub.add_ticket(BOT, USER, USER, "Юзер", "секретний текст звернення", to_owner=False)
        self.run_main(admin.notify_new_tickets)
        (note,) = self.sent_to(OWNER)
        self.assertIn("Новий запит", note)
        self.assertIn("Магазин", note)
        self.assertNotIn("секретний текст", note, "у сповіщенні лише факт нового запиту")
        self.run_main(admin.notify_new_tickets)
        self.assertEqual(len(self.sent_to(OWNER)), 1, "без повторів")

        async def press(app):
            await app.process_update(Update.de_json(self.callback(OWNER, f"tst:{tid}:ignored:n"), app.bot))
        self.run_main(press)
        self.assertEqual(hub.ticket(tid)["status"], "ignored")
        self.assertIn("Статус: 🙈 Ігнор", [d["text"] for e, d in self.calls if e == "editMessageText"][-1])

    def test_from_admin_mark_in_owner_forward(self):
        self.make_bot_folder()
        hub.add_ticket(BOT, BOT_ADMIN, BOT_ADMIN, "Адмін", "питання", from_admin=True)
        self.run_main(admin.forward_tickets)
        (fwd,) = self.sent_to(OWNER)
        self.assertIn("Від адміністратора бота", fwd)
        self.assertIn("Статус: 🆕 Новий", fwd)

    def test_tickets_list(self):
        self.make_bot_folder()
        a = hub.add_ticket(BOT, USER, USER, "Юзер", "відкрите", to_owner=False)
        b = hub.add_ticket(BOT, USER, USER, "Юзер", "закрите")
        hub.set_status(b, "done")

        async def open_list(app):
            await app.process_update(Update.de_json(self.message(OWNER, "/tickets"), app.bot))
        self.run_main(open_list)
        (lst,) = self.sent_to(OWNER)
        self.assertIn(f"#{a}", lst)
        self.assertNotIn(f"#{b}", lst)

    def test_escalated_ticket_reaches_owner_and_answer_is_copied(self):
        self.make_bot_folder()
        hub.add_bot_admin(BOT, BOT_ADMIN, "Адмін")
        tid = hub.add_ticket(BOT, USER, USER, "Юзер", "складне питання", to_owner=False)
        self.run_main(admin.forward_tickets)
        self.assertEqual(self.sent_to(OWNER), [], "до передачі власник нічого не отримує")
        hub.escalate(tid, "Адмін")
        self.run_main(admin.forward_tickets)
        (fwd,) = self.sent_to(OWNER)
        self.assertIn("Передав адмін бота: Адмін", fwd)
        self.assertIn("складне питання", fwd)
        owner_msg = int(self.next_id)  # message_id пересланого звернення

        async def reply(app):
            upd = Update.de_json(self.message(OWNER, "відповідь власника", msg_id=50, reply_to=owner_msg), app.bot)
            await app.process_update(upd)  # як у bot.py: echo → try_support_reply
            ctx = telegram.ext.CallbackContext(app)
            self.assertTrue(await admin.try_support_reply(upd, ctx))
        self.run_main(reply)
        self.assertIn("💬 Відповідь підтримки:\n\nвідповідь власника", self.sent_to(USER))
        self.assertTrue(any("Власник відповів" in s and "відповідь власника" in s
                            for s in self.sent_to(BOT_ADMIN)))
