"""Обробники адмін-бота на справжньому Application, але без мережі: запити до Telegram
перехоплює підмінений ExtBot._post."""
import asyncio
import os
from unittest import mock

from helpers import TempBots, manager

from telegram import Update
from telegram.ext import Application, ExtBot

import admin

OWNER = 42  # ADMIN_ID з helpers
STRANGER = 777


class AdminHandlersTest(TempBots):
    def setUp(self):
        super().setUp()
        self.calls: list[tuple[str, dict]] = []
        admin.OWNERS = {OWNER}

    async def fake_post(self, bot, endpoint, data=None, **kw):
        self.calls.append((endpoint, dict(data or {})))
        if endpoint == "getMe":
            return {"id": 1, "is_bot": True, "first_name": "T", "username": "t_bot"}
        if endpoint in ("sendMessage", "editMessageText", "sendDocument"):
            return {"message_id": 99, "date": 0, "chat": {"id": OWNER, "type": "private"}}
        return True

    def run_updates(self, *updates: dict) -> None:
        async def go():
            outer = self

            async def post(bot_self, endpoint, data=None, **kw):
                return await outer.fake_post(bot_self, endpoint, data, **kw)

            with mock.patch.object(ExtBot, "_post", post):
                app = Application.builder().token("1:" + "A" * 35).updater(None).build()
                admin.register(app)
                async with app:
                    for u in updates:
                        await app.process_update(Update.de_json(u, app.bot))
        asyncio.run(go())

    @staticmethod
    def callback(uid: int, data: str) -> dict:
        return {"update_id": 1, "callback_query": {
            "id": "cb1", "chat_instance": "x", "data": data,
            "from": {"id": uid, "is_bot": False, "first_name": "U"},
            "message": {"message_id": 5, "date": 0, "chat": {"id": uid, "type": "private"},
                        "text": "card"}}}

    def answers(self) -> list[str]:
        return [d.get("text", "") for e, d in self.calls if e == "answerCallbackQuery"]

    def test_self_rollback_to_version_without_admin_is_blocked(self):
        old, new = self.git_bot("adminbot", [{"bot.py": "v1"}, {"admin.py": "x"}])
        with mock.patch.object(manager, "git_checkout") as checkout:
            self.run_updates(self.callback(OWNER, f"rb:adminbot:{old[:12]}"))
        checkout.assert_not_called()
        self.assertTrue(any("немає адмін-бота" in a for a in self.answers()), self.answers())
        self.assertTrue(manager.autoupdate_on("adminbot") is False)  # нічого не змінено
        self.assertEqual(manager.kind("adminbot"), "git")

    def test_stranger_is_stopped_by_guard(self):
        self.git_bot("other", [{"bot.py": "v1"}])
        self.run_updates(self.callback(STRANGER, "act:delete:other"))
        self.assertTrue(os.path.isdir(os.path.join(self.bots, "other")))
        self.assertIn("⛔ Доступ закрито", self.answers())

    def test_delete_needs_confirmation_then_deletes(self):
        self.git_bot("other", [{"bot.py": "v1"}])
        self.run_updates(self.callback(OWNER, "act:delete:other"))
        self.assertTrue(os.path.isdir(os.path.join(self.bots, "other")), "видалено без підтвердження")
        self.run_updates(self.callback(OWNER, "delok:other"))
        self.assertFalse(os.path.isdir(os.path.join(self.bots, "other")))

    def test_cannot_delete_self(self):
        self.git_bot("adminbot", [{"bot.py": "v1"}])
        self.run_updates(self.callback(OWNER, "delok:adminbot"))
        self.assertTrue(os.path.isdir(os.path.join(self.bots, "adminbot")))

    def test_log_file_is_redacted(self):
        d = os.path.join(self.bots, "other")
        os.makedirs(d)
        with open(os.path.join(d, "bot.log"), "w") as f:
            f.write("The token `123456789:AAH" + "x" * 32 + "` was rejected\n")
        self.run_updates(self.callback(OWNER, "act:logfile:other"))
        docs = [d for e, d in self.calls if e == "sendDocument"]
        self.assertEqual(len(docs), 1)
        sent = docs[0]["document"]
        body = getattr(sent, "input_file_content", None) or getattr(sent, "field_tuple", (0, b""))[1]
        self.assertIn(b"123456789:***", body)
        self.assertNotIn(b"AAH", body)
