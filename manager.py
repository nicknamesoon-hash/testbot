"""Керування ботами, якими опікується runner у BOTS_DIR (/root/bots на телефоні).

Працює з тими самими файлами-прапорцями, що й runner та botctl (див. infra/runner.py):
.disabled — бот вимкнено, .restart — перезапустити, .status.json — стан від runner.
"""
import asyncio
import json
import os
import re
import shutil
import sys
import time

BOTS_DIR = os.environ.get("BOTS_DIR", "/root/bots")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "templates", "py")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
TOKEN_RE = re.compile(r"^[0-9]+:[A-Za-z0-9_-]{30,}$")

STATE_ICONS = {"running": "🟢", "backoff": "🟠", "disabled": "⚪", "stopped": "⚪",
               "no-entrypoint": "🔴", "pending": "🟡", "runner-off": "⚫"}
STATE_NAMES = {"running": "працює", "backoff": "падає, перезапуск", "disabled": "вимкнено",
               "stopped": "зупинено", "no-entrypoint": "немає bot.py", "pending": "запускається",
               "runner-off": "runner не працює"}


def bot_dir(name: str) -> str:
    return os.path.join(BOTS_DIR, name)


def list_bots() -> list[str]:
    try:
        return sorted(n for n in os.listdir(BOTS_DIR)
                      if not n.startswith(".") and os.path.isdir(bot_dir(n)))
    except OSError:
        return []


def exists(name: str) -> bool:
    return os.path.isdir(bot_dir(name))


def read_status() -> dict | None:
    """Стан від runner або None, якщо runner не оновлював його понад 30 с."""
    try:
        with open(os.path.join(BOTS_DIR, ".status.json"), encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    return s if time.time() - s.get("updated", 0) <= 30 else None


def read_env(path: str) -> dict:
    """Той самий формат .env, що читає runner."""
    env = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip().removeprefix("export ").strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                env[k] = v
    except OSError:
        pass
    return env


def bot_token(name: str) -> str | None:
    return read_env(os.path.join(bot_dir(name), ".env")).get("BOT_TOKEN") or None


def token_owner(token: str) -> str | None:
    """Назва бота, у якого вже стоїть цей токен (два процеси з одним токеном конфліктують)."""
    for n in list_bots():
        if bot_token(n) == token:
            return n
    return None


def info(name: str, status: dict | None = None) -> dict:
    d = bot_dir(name)
    st = (status or {}).get("bots", {}).get(name) if status else None
    state = "runner-off" if status is None else (st["state"] if st else "pending")
    try:
        log_size = os.path.getsize(os.path.join(d, "bot.log"))
    except OSError:
        log_size = 0
    return {
        "name": name, "state": state,
        "enabled": not os.path.exists(os.path.join(d, ".disabled")),
        "autoupdate": os.path.exists(os.path.join(d, ".autoupdate")),
        "git": os.path.isdir(os.path.join(d, ".git")),
        "pid": st.get("pid") if st else None,
        "since": st.get("since") if st else None,
        "restarts": st.get("restarts", 0) if st else 0,
        "last_exit": st.get("last_exit") if st else None,
        "log_size": log_size,
    }


def _touch(path: str) -> None:
    with open(path, "a"):
        pass


def enable(name: str) -> None:
    try:
        os.remove(os.path.join(bot_dir(name), ".disabled"))
    except FileNotFoundError:
        pass
    _touch(os.path.join(bot_dir(name), ".restart"))


def disable(name: str) -> None:
    _touch(os.path.join(bot_dir(name), ".disabled"))


def restart(name: str) -> None:
    _touch(os.path.join(bot_dir(name), ".restart"))


def log_tail(name: str, n: int = 30) -> str:
    """Останні n рядків bot.log (читає лише кінець файлу, лог може мати 1 МБ)."""
    try:
        with open(os.path.join(bot_dir(name), "bot.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


ERROR_RE = re.compile(r"^[\w.]*(Error|Exception)\b|\b(ERROR|CRITICAL)\b")


def last_error(name: str) -> str | None:
    """Останній рядок логу, схожий на помилку (для статистики)."""
    for line in reversed(log_tail(name, 300).splitlines()):
        if ERROR_RE.search(line):
            return line.strip()[:300]
    return None


def create(name: str, token: str, extra_env: dict[str, str]) -> str:
    """Створює теку бота з шаблону (вимкненим). Залежності ставить install()."""
    d = bot_dir(name)
    os.makedirs(BOTS_DIR, exist_ok=True)
    shutil.copytree(TEMPLATE, d, ignore=shutil.ignore_patterns("__pycache__", ".venv", "data"))
    shutil.copy2(os.path.join(HERE, "hub.py"), os.path.join(d, "hub.py"))
    _touch(os.path.join(d, ".disabled"))
    env_path = os.path.join(d, ".env")
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"BOT_TOKEN={token}\n")
        for k, v in extra_env.items():
            if v:
                f.write(f"{k}={v}\n")
    return d


async def install(name: str) -> tuple[bool, str]:
    """venv + pip install -r requirements.txt, як `botctl install`. Повертає (успіх, хвіст виводу)."""
    d = bot_dir(name)
    out = []
    steps = []
    if not os.path.exists(os.path.join(d, ".venv", "bin", "python")):
        python = shutil.which("python3") or sys.executable
        steps.append([python, "-m", "venv", "--system-site-packages", ".venv"])
    if os.path.isfile(os.path.join(d, "requirements.txt")):
        steps.append([os.path.join(d, ".venv", "bin", "pip"), "install", "-q",
                      "--disable-pip-version-check", "-r", "requirements.txt"])
    for cmd in steps:
        try:
            p = await asyncio.create_subprocess_exec(
                *cmd, cwd=d, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            stdout, _ = await asyncio.wait_for(p.communicate(), timeout=900)
        except (OSError, asyncio.TimeoutError) as e:
            return False, f"{' '.join(cmd[:3])}: {e}"
        out.append(stdout.decode("utf-8", "replace"))
        if p.returncode != 0:
            return False, "".join(out)[-2500:]
    return True, "".join(out)[-1000:]


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    if d:
        return f"{d} д {h} год"
    if h:
        return f"{h} год {m} хв"
    return f"{m} хв"


def fmt_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"
