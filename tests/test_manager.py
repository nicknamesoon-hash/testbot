import asyncio
import os
import shutil
import unittest

from helpers import TempBots, manager

TOKEN = "123456789:AAH" + "x" * 32


class RedactTest(unittest.TestCase):
    def test_hides_tokens(self):
        line = f"telegram.error.InvalidToken: The token `{TOKEN}` was rejected"
        out = manager.redact(line)
        self.assertNotIn("AAH", out)
        self.assertIn("123456789:***", out)

    def test_keeps_ordinary_text(self):
        for s in ("12:30:45 started", "pid 12345: bot.py", "ratio 3:4"):
            self.assertEqual(manager.redact(s), s)


class SlugTest(TempBots):
    def test_cyrillic(self):
        self.assertEqual(manager.slugify("Мій Магазин"), "mii-mahazyn")
        self.assertEqual(manager.slugify("!!!"), "bot")
        self.assertLessEqual(len(manager.slugify("д" * 100)), manager.SLUG_MAX)

    def test_free_slug_skips_existing(self):
        os.makedirs(os.path.join(self.bots, "shop"))
        self.assertEqual(manager.free_slug("shop"), "shop-2")


class LogTest(TempBots):
    def test_tail_and_full_log_are_redacted(self):
        d = os.path.join(self.bots, "b")
        os.makedirs(d)
        with open(os.path.join(d, "bot.log"), "w", encoding="utf-8") as f:
            f.write("ok\n" * 50 + f"token {TOKEN}\nlast\n")
        tail = manager.log_tail("b", 2)
        self.assertEqual(tail, "token 123456789:***\nlast")
        self.assertNotIn(b"AAH", manager.full_log("b"))
        self.assertEqual(manager.full_log("nope"), b"")


class GitTest(TempBots):
    def test_has_file(self):
        old, new = self.git_bot("g", [{"bot.py": "v1"}, {"admin.py": "x"}])
        run = asyncio.run
        self.assertFalse(run(manager.git_has_file("g", old, "admin.py")))
        self.assertTrue(run(manager.git_has_file("g", new, "admin.py")))
        self.assertTrue(run(manager.git_has_file("g", old[:12], "bot.py")))


class TemplateTest(TempBots):
    def setUp(self):
        super().setUp()
        self.tpl = os.path.join(self.tmp, "tpl")
        shutil.copytree(manager.TEMPLATE, self.tpl)
        self._tpl_old = manager.TEMPLATE
        manager.TEMPLATE = self.tpl

    def tearDown(self):
        manager.TEMPLATE = self._tpl_old
        super().tearDown()

    def write(self, *parts, text):
        with open(os.path.join(*parts), "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, *parts):
        with open(os.path.join(*parts), encoding="utf-8") as f:
            return f.read()

    def test_update_then_rollback_restores_exact_files(self):
        d = manager.create("t", TOKEN, {"TZ": "Europe/Kyiv"})
        self.assertEqual(manager.kind("t"), "template")
        self.assertTrue(os.path.exists(os.path.join(d, ".disabled")))
        self.assertIn(TOKEN, self.read(d, ".env"))
        v1 = manager.bot_template_version("t")
        # Нова версія шаблону: змінений bot.py і новий файл.
        self.write(self.tpl, "bot.py", text="# v2\n")
        self.write(self.tpl, "extra.py", text="new\n")
        out = asyncio.run(manager.template_update("t"))
        self.assertIn("→", out)
        self.assertEqual(self.read(d, "bot.py"), "# v2\n")
        self.assertTrue(os.path.exists(os.path.join(d, "extra.py")))
        self.assertTrue(manager.can_template_rollback("t"))
        self.assertTrue(os.path.exists(os.path.join(d, ".restart")))
        asyncio.run(manager.template_rollback("t"))
        self.assertFalse(os.path.exists(os.path.join(d, "extra.py")), "файл нової версії лишився")
        self.assertNotEqual(self.read(d, "bot.py"), "# v2\n")
        self.assertEqual(manager.bot_template_version("t"), v1)
        self.assertFalse(manager.can_template_rollback("t"))
        self.assertFalse(os.path.exists(os.path.join(d, manager.ADDED_LIST)))

    def test_update_is_noop_when_current(self):
        manager.create("t", TOKEN, {})
        self.assertIn("Уже остання", asyncio.run(manager.template_update("t")))


class DeleteTest(TempBots):
    def test_delete_removes_folder(self):
        d = os.path.join(self.bots, "gone")
        os.makedirs(os.path.join(d, ".venv"))
        self.write_env(d)
        out = asyncio.run(manager.delete("gone", wait=1))
        self.assertIn("видалено", out)
        self.assertFalse(os.path.exists(d))

    def test_delete_rejects_bad_names(self):
        with self.assertRaises(RuntimeError):
            asyncio.run(manager.delete("../etc", wait=0))
        with self.assertRaises(RuntimeError):
            asyncio.run(manager.delete("missing", wait=0))

    @staticmethod
    def write_env(d):
        with open(os.path.join(d, ".env"), "w") as f:
            f.write("BOT_TOKEN=x\n")


if __name__ == "__main__":
    unittest.main()
