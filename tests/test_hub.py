import os
import sqlite3

from helpers import TempBots, hub


class HubTest(TempBots):
    def test_wal_and_schema_once(self):
        hub.record("a", 1, "Ann")
        with hub.connect() as con:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertIn(hub.db_path(), hub._ready)

    def test_usage_stats(self):
        for _ in range(3):
            hub.record("a", 1, "Ann")
        hub.record("a", 2)
        hub.record("b", 1)
        s = hub.usage_stats("a")
        self.assertEqual((s["users_today"], s["msgs_today"], s["msgs_total"]), (2, 4, 4))
        self.assertEqual(hub.user_name(1), "Ann")

    def test_ticket_with_attachment(self):
        tid = hub.add_ticket("a", 10, 1, "Ann", "help", "FILE", "photo")
        (t,) = hub.pending_tickets()
        self.assertEqual((t["id"], t["file_id"], t["file_type"]), (tid, "FILE", "photo"))
        hub.mark_forwarded(tid, [(42, 7), (42, 8)])
        self.assertEqual(hub.ticket_by_admin_msg(42, 8)["id"], tid)
        self.assertEqual(hub.pending_tickets(), [])
        self.assertEqual(hub.usage_stats("a")["open_tickets"], 1)
        hub.mark_answered(tid)
        hub.start_work(tid)
        self.assertEqual(hub.ticket(tid)["status"], "work")
        self.assertEqual(hub.usage_stats("a")["open_tickets"], 1, "відповідь не закриває звернення")
        hub.set_status(tid, "done")
        self.assertEqual(hub.usage_stats("a")["open_tickets"], 0)
        hub.start_work(tid)
        self.assertEqual(hub.ticket(tid)["status"], "done", "start_work змінює лише нові")
        with self.assertRaises(ValueError):
            hub.set_status(tid, "bogus")

    def test_owner_notifications(self):
        a = hub.add_ticket("a", 1, 1, "Ann", "x", to_owner=False)
        hub.add_ticket("a", 2, 2, "Bob", "y")  # до власника: йому прийде повне звернення
        self.assertEqual([t["id"] for t in hub.unnotified_tickets()], [a])
        hub.mark_owner_notified(a, [(42, 5)])
        self.assertEqual(hub.unnotified_tickets(), [])
        self.assertEqual(hub.ticket_by_admin_msg(42, 5)["id"], a)
        self.assertEqual(len(hub.open_tickets()), 2)

    def test_existing_tickets_are_not_renotified_after_upgrade(self):
        path = hub.db_path()
        os.makedirs(os.path.dirname(path))
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, bot TEXT NOT NULL, chat_id INTEGER "
                    "NOT NULL, user_id INTEGER, user_name TEXT, text TEXT NOT NULL, created INTEGER NOT "
                    "NULL, forwarded INTEGER NOT NULL DEFAULT 0, answered INTEGER NOT NULL DEFAULT 0, "
                    "to_owner INTEGER NOT NULL DEFAULT 1)")
        con.execute("INSERT INTO tickets (bot, chat_id, text, created, to_owner) VALUES ('a', 1, 'old', 0, 0)")
        con.commit()
        con.close()
        self.assertEqual(hub.unnotified_tickets(), [])
        new = hub.add_ticket("a", 1, 1, "Ann", "new", to_owner=False)
        hub._ready.clear()  # перезапуск процесу: міграція не повинна позначити нове сповіщеним
        self.assertEqual([t["id"] for t in hub.unnotified_tickets()], [new])

    def test_old_call_without_attachment(self):
        # Старі копії шаблону викликають add_ticket без вкладення.
        self.assertIsNotNone(hub.add_ticket("a", 10, 1, "Ann", "text only"))

    def test_migrates_old_database(self):
        path = hub.db_path()
        os.makedirs(os.path.dirname(path))
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, bot TEXT NOT NULL, chat_id INTEGER "
                    "NOT NULL, user_id INTEGER, user_name TEXT, text TEXT NOT NULL, created INTEGER NOT "
                    "NULL, forwarded INTEGER NOT NULL DEFAULT 0, answered INTEGER NOT NULL DEFAULT 0)")
        con.execute("INSERT INTO tickets (bot, chat_id, text, created) VALUES ('a', 1, 'old', 0)")
        con.commit()
        con.close()
        (t,) = hub.pending_tickets()
        self.assertEqual((t["text"], t["file_id"]), ("old", None))

    def test_bans(self):
        hub.ban("a", 5)
        hub.ban(hub.ALL, 6)
        self.assertTrue(hub.is_banned("a", 5))
        self.assertFalse(hub.is_banned("b", 5))
        self.assertTrue(hub.is_banned("b", 6))
        self.assertEqual(len(hub.list_bans("b")), 1)
        hub.unban(hub.ALL, 6)
        self.assertFalse(hub.is_banned("b", 6))

    def test_access_requests_and_forget(self):
        self.assertTrue(hub.request_access(7, "Bob"))
        self.assertFalse(hub.request_access(7, "Bob"))
        self.assertEqual(hub.access_request_name(7), "Bob")
        self.assertEqual([r["user_id"] for r in hub.access_requests()], [7])
        hub.add_admin(7, "Bob")
        self.assertEqual(hub.access_requests(), [])
        hub.set_bot_meta("x", "Ікс", "x_bot")
        hub.forget_bot("x")
        self.assertNotIn("x", hub.titles())
