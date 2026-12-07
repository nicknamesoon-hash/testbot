"""Керування ботами, якими опікується runner у BOTS_DIR (/root/bots на телефоні).

Працює з тими самими файлами-прапорцями, що й runner та botctl (див. infra/runner.py):
.disabled — бот вимкнено, .restart — перезапустити, .status.json — стан від runner,
.autoupdate — автооновлення (git-ботів оновлює runner, шаблонних — адмін-бот при старті).

Види ботів: "git" (тека — git-клон, як adminbot), "template" (створений із templates/py,
без git; поряд лежить .template_version), "other" (усе інше: лише старт/стоп/перезапуск).
"""
import asyncio
import hashlib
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


# Токени ботів (123456:AA…). Бібліотека пише відхилений токен у лог повністю.
SECRET_RE = re.compile(r"\b(\d{5,}):[A-Za-z0-9_-]{30,}")


def redact(text: str) -> str:
    """Ховає токени ботів у тексті (лог, вивід команд), який показується в чаті."""
    return SECRET_RE.sub(r"\1:***", text)


def log_tail(name: str, n: int = 30) -> str:
    """Останні n рядків bot.log без токенів (читає лише кінець файлу, лог може мати 1 МБ)."""
    try:
        with open(os.path.join(bot_dir(name), "bot.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    return redact("\n".join(lines[-n:]))


def full_log(name: str) -> bytes:
    """Увесь bot.log (до 1 МБ, далі runner його ротує) без токенів, для відправки файлом."""
    try:
        with open(os.path.join(bot_dir(name), "bot.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 2 * 1024 * 1024))
            return redact(f.read().decode("utf-8", "replace")).encode("utf-8")
    except OSError:
        return b""


ERROR_RE = re.compile(r"^[\w.]*(Error|Exception)\b|\b(ERROR|CRITICAL)\b")


def last_error(name: str) -> str | None:
    """Останній рядок логу, схожий на помилку (для статистики)."""
    for line in reversed(log_tail(name, 300).splitlines()):
        if ERROR_RE.search(line):
            return line.strip()[:300]
    return None


def create(name: str, token: str, extra_env: dict[str, str]) -> str:
    """Створює теку бота з шаблону (вимкненим, з автооновленням). Залежності ставить install()."""
    d = bot_dir(name)
    os.makedirs(BOTS_DIR, exist_ok=True)
    os.makedirs(d)
    _copy_template(d)
    _touch(os.path.join(d, ".disabled"))
    _touch(os.path.join(d, ".autoupdate"))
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
        out.append(redact(stdout.decode("utf-8", "replace")))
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


# ---------- назви кирилицею ----------

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh",
    "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "iu", "я": "ia", "ё": "e", "ы": "y",
    "э": "e", "ъ": "", "'": "", "’": "", "ʼ": "",
}
SLUG_MAX = 30  # щоб назва вміщалась у callback_data кнопок (64 байти)


def slugify(title: str) -> str:
    """Назва теки з назви бота будь-якою мовою: «Мій Магазин» → «mii-mahazyn»."""
    s = "".join(_TRANSLIT.get(c, c) for c in title.lower())
    s = re.sub(r"[^a-z0-9_]+", "-", s).strip("-_")[:SLUG_MAX].strip("-_")
    return s or "bot"


def free_slug(title: str) -> str:
    base = slugify(title)
    slug, i = base, 2
    while exists(slug) or not NAME_RE.match(slug):
        slug = f"{base[:SLUG_MAX - 3]}-{i}"
        i += 1
    return slug


# ---------- види ботів ----------

def kind(name: str) -> str:
    d = bot_dir(name)
    if os.path.isdir(os.path.join(d, ".git")):
        return "git"
    if os.path.exists(os.path.join(d, ".template_version")) or os.path.isfile(os.path.join(d, "hub.py")):
        return "template"
    return "other"


def autoupdate_on(name: str) -> bool:
    return os.path.exists(os.path.join(bot_dir(name), ".autoupdate"))


def set_autoupdate(name: str, on: bool) -> None:
    p = os.path.join(bot_dir(name), ".autoupdate")
    if on:
        _touch(p)
    else:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


async def run(cmd: list[str], cwd: str, timeout: int = 120) -> tuple[int, str]:
    try:
        p = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, f"{cmd[0]}: тайм-аут {timeout} с"
    except OSError as e:
        return 127, str(e)
    return p.returncode, redact(out.decode("utf-8", "replace").strip())


async def install_any(name: str) -> tuple[bool, str]:
    """Залежності будь-якого бота: через botctl (уміє й Node), якщо він є, інакше venv + pip."""
    botctl = "/usr/local/bin/botctl"
    if os.access(botctl, os.X_OK):
        code, out = await run([botctl, "install", name], bot_dir(name), timeout=900)
        return code == 0, out[-2500:]
    return await install(name)


DEP_FILES = ("requirements.txt", "pyproject.toml", "package.json", "package-lock.json")


# ---------- git-боти ----------

async def git(name: str, *args: str, timeout: int = 120) -> tuple[int, str]:
    return await run(["git", *args], bot_dir(name), timeout)


async def git_current(name: str) -> str:
    code, out = await git(name, "log", "-1", "--format=%h %s (%cr)")
    return out if code == 0 else "?"


async def git_fetch(name: str, depth: int = 15) -> tuple[bool, str]:
    """Тягне останні коміти гілки бота. Повертає (успіх, помилка)."""
    _, branch = await git(name, "rev-parse", "--abbrev-ref", "HEAD")
    code, out = await git(name, "fetch", "--depth", str(depth), "origin", branch or "main")
    return code == 0, out[-500:]


async def git_history(name: str, n: int = 8) -> tuple[list[tuple[str, str, str]], str]:
    """Останні n комітів гілки на GitHub: [(sha, тема, коли)], поточний sha."""
    ok, err = await git_fetch(name)
    if not ok:
        raise RuntimeError(err)
    _, out = await git(name, "log", f"-{n}", "--format=%H\x1f%s\x1f%cr", "FETCH_HEAD")
    _, head = await git(name, "rev-parse", "HEAD")
    commits = [tuple(line.split("\x1f", 2)) for line in out.splitlines() if line.count("\x1f") == 2]
    return commits, head


async def git_has_file(name: str, rev: str, path: str) -> bool:
    """Чи є файл path у коміті rev (коміт має бути вже завантажений fetch-ем)."""
    code, _ = await git(name, "cat-file", "-e", f"{rev}:{path}")
    return code == 0


async def git_checkout(name: str, target: str) -> str:
    """Переводить бота на коміт target (sha або FETCH_HEAD), ставить залежності, якщо вони
    змінились, і перезапускає. Повертає опис для адміна; кидає RuntimeError при помилці."""
    _, old = await git(name, "rev-parse", "HEAD")
    code, new = await git(name, "rev-parse", target)
    if code != 0:
        raise RuntimeError(f"коміт {target[:7]} не знайдено")
    if old == new:
        return f"Уже на {new[:7]}, нічого не змінено."
    _, changed = await git(name, "diff", "--name-only", old, new)
    code, out = await git(name, "reset", "--hard", new)
    if code != 0:
        raise RuntimeError(out[-1000:])
    note = ""
    if any(os.path.basename(f) in DEP_FILES for f in changed.split()):
        ok, out = await install_any(name)
        note = "\nЗалежності оновлено." if ok else f"\n⚠️ Залежності не встановились:\n{out[-1500:]}"
    restart(name)
    return f"{old[:7]} → {await git_current(name)}{note}"


async def git_update(name: str) -> str:
    ok, err = await git_fetch(name, depth=1)
    if not ok:
        raise RuntimeError(f"git fetch: {err}")
    return await git_checkout(name, "FETCH_HEAD")


# ---------- шаблонні боти ----------

def _template_files() -> list[tuple[str, str]]:
    """(звідки, куди відносно теки бота) для всіх файлів шаблону + hub.py."""
    files = []
    for root, dirs, names in os.walk(TEMPLATE):
        dirs[:] = [x for x in dirs if x not in ("__pycache__", ".venv", "data")]
        for n in names:
            src = os.path.join(root, n)
            files.append((src, os.path.relpath(src, TEMPLATE)))
    files.append((os.path.join(HERE, "hub.py"), "hub.py"))
    return sorted(files, key=lambda f: f[1])


def template_version() -> str:
    h = hashlib.sha1()
    for src, rel in _template_files():
        h.update(rel.encode())
        with open(src, "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:10]


def bot_template_version(name: str) -> str | None:
    try:
        with open(os.path.join(bot_dir(name), ".template_version"), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _copy_template(d: str) -> None:
    for src, rel in _template_files():
        dst = os.path.join(d, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    with open(os.path.join(d, ".template_version"), "w", encoding="utf-8") as f:
        f.write(template_version())


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


async def template_update(name: str) -> str:
    """Копіює свіжий шаблон у бота (старі файли — у .prev/ для відкату) і перезапускає."""
    d = bot_dir(name)
    new_v = template_version()
    old_v = bot_template_version(name)
    if old_v == new_v:
        return f"Уже остання версія шаблону ({new_v[:7]})."
    prev = os.path.join(d, ".prev")
    shutil.rmtree(prev, ignore_errors=True)
    os.makedirs(prev)
    old_req = _read(os.path.join(d, "requirements.txt"))
    added = []  # файли, яких у бота ще не було: відкат їх прибере
    for _, rel in _template_files() + [("", ".template_version")]:
        if os.path.exists(os.path.join(d, rel)):
            os.makedirs(os.path.dirname(os.path.join(prev, rel)), exist_ok=True)
            shutil.copy2(os.path.join(d, rel), os.path.join(prev, rel))
        else:
            added.append(rel)
    with open(os.path.join(prev, ADDED_LIST), "w", encoding="utf-8") as f:
        f.write("\n".join(added))
    _copy_template(d)
    note = ""
    if _read(os.path.join(d, "requirements.txt")) != old_req:
        ok, out = await install(name)
        note = "\nЗалежності оновлено." if ok else f"\n⚠️ Залежності не встановились:\n{out[-1500:]}"
    restart(name)
    return f"Шаблон {(old_v or '?')[:7]} → {new_v[:7]}{note}"


ADDED_LIST = ".added"  # у .prev/: файли, додані оновленням шаблону


def can_template_rollback(name: str) -> bool:
    return os.path.isdir(os.path.join(bot_dir(name), ".prev"))


async def template_rollback(name: str) -> str:
    """Повертає файли з .prev/ (стан до останнього оновлення шаблону) і перезапускає."""
    d = bot_dir(name)
    prev = os.path.join(d, ".prev")
    if not os.path.isdir(prev):
        raise RuntimeError("немає попередньої версії")
    old_req = _read(os.path.join(d, "requirements.txt"))
    added = (_read(os.path.join(prev, ADDED_LIST)) or b"").decode("utf-8").splitlines()
    for rel in added:  # файли, які принесло оновлення, а в старій версії їх не було
        if rel and not os.path.isabs(rel) and ".." not in rel.split("/"):
            try:
                os.remove(os.path.join(d, rel))
            except FileNotFoundError:
                pass
    for root, _, names in os.walk(prev):
        for n in names:
            src = os.path.join(root, n)
            if os.path.relpath(src, prev) == ADDED_LIST:
                continue
            dst = os.path.join(d, os.path.relpath(src, prev))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    shutil.rmtree(prev, ignore_errors=True)
    note = ""
    if _read(os.path.join(d, "requirements.txt")) != old_req:
        ok, out = await install(name)
        note = "\nЗалежності оновлено." if ok else f"\n⚠️ Залежності не встановились:\n{out[-1500:]}"
    restart(name)
    return f"Повернув шаблон {(bot_template_version(name) or '?')[:7]}{note}"


async def delete(name: str, wait: float = 15) -> str:
    """Зупиняє бота й видаляє його теку (з .env, venv і логами) та його deploy-ключ."""
    d = bot_dir(name)
    if not NAME_RE.match(name) or not os.path.isdir(d):
        raise RuntimeError("такого бота немає")
    disable(name)
    deadline = time.time() + wait
    while time.time() < deadline:  # runner помічає .disabled за ~3 с і зупиняє процес
        st = read_status()
        b = (st or {}).get("bots", {}).get(name)
        if st is None or not b or not b.get("pid"):
            break
        await asyncio.sleep(1)
    else:
        raise RuntimeError("бот не зупинився, спробуйте ще раз за хвилину")
    failed = []

    def retry_writable(fn, path, exc):  # напр. об'єкти git бувають лише для читання
        try:
            os.chmod(path, 0o700)
            fn(path)
        except OSError:
            failed.append(path)

    shutil.rmtree(d, onexc=retry_writable)
    for key in (f"/root/.ssh/bot_{name}", f"/root/.ssh/bot_{name}.pub"):
        try:
            os.remove(key)
        except OSError:
            pass
    if failed:
        raise RuntimeError(f"не вдалося видалити {len(failed)} файл(ів), напр. {failed[0]}")
    return f"Бота «{name}» видалено."


async def update(name: str) -> str:
    k = kind(name)
    if k == "git":
        return await git_update(name)
    if k == "template":
        return await template_update(name)
    raise RuntimeError("цей бот не з git і не з шаблону: оновлювати нема звідки")
