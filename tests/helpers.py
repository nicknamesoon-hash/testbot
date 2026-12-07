"""Спільне для тестів: корінь репозиторію в sys.path, тимчасова BOTS_DIR, git-репозиторій бота."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Значення за замовчуванням для модулів, що читають оточення при імпорті (admin.py).
os.environ.setdefault("ADMIN_ID", "42")
os.environ.setdefault("BOT_NAME", "adminbot")

import hub  # noqa: E402
import manager  # noqa: E402


class TempBots(unittest.TestCase):
    """Кожен тест отримує порожню BOTS_DIR і власну hub.db."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bots-")
        self.bots = os.path.join(self.tmp, "bots")
        os.makedirs(self.bots)
        self._old = (manager.BOTS_DIR, os.environ.get("HUB_DB"))
        manager.BOTS_DIR = self.bots
        os.environ["HUB_DB"] = os.path.join(self.bots, ".hub", "hub.db")
        hub._ready.clear()

    def tearDown(self):
        manager.BOTS_DIR, hub_db = self._old
        if hub_db is None:
            os.environ.pop("HUB_DB", None)
        else:
            os.environ["HUB_DB"] = hub_db
        hub._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git_bot(self, name: str, commits: list[dict[str, str]]) -> list[str]:
        """Тека бота-git-репозиторію з комітами {файл: вміст}; повертає sha комітів."""
        d = os.path.join(self.bots, name)
        os.makedirs(d)
        git = ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["init", "-q", "-b", "main"], check=True)
        shas = []
        for files in commits:
            for path, content in files.items():
                with open(os.path.join(d, path), "w", encoding="utf-8") as f:
                    f.write(content)
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-q", "-m", f"c{len(shas)}"], check=True)
            shas.append(subprocess.run(git + ["rev-parse", "HEAD"], check=True,
                                       capture_output=True, text=True).stdout.strip())
        return shas
