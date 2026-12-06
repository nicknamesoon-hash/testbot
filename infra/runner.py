#!/usr/bin/env python3
"""Telegram bot runner for Homedroid (runs inside Alpine, supervised by Homedroid Deploys).

Every folder in BOTS_DIR is one bot. The runner starts each enabled bot, restarts it with
backoff when it exits, picks up new/removed bots on the fly and writes a status file that
`botctl` reads. Standard library only.

Bot folder:
  .env        KEY=VALUE lines (BOT_TOKEN=...), passed to the bot as environment
  run.sh      optional: custom start command (sh run.sh)
  bot.py / main.py         -> Python (.venv/bin/python if the folder has a venv)
  package.json / index.js  -> Node (npm start, or node index.js)
  .disabled   present = bot is not started
  .restart    present = restart requested (removed by the runner)
  bot.log     output of the bot (rotated at 1 MB to bot.log.1)
  .autoupdate present (in a git checkout) = every UPDATE_EVERY s fetch the branch; on a new
              commit: reset to it, reinstall deps if they changed, restart the bot
.env may set ADMIN_ID (comma-separated Telegram user ids): the runner then reports deploys,
failed deploys and crash loops to them through the bot itself.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

BOTS_DIR = os.environ.get("BOTS_DIR", "/root/bots")
STATUS = os.path.join(BOTS_DIR, ".status.json")
SCAN_EVERY = 3
UPDATE_EVERY = int(os.environ.get("UPDATE_EVERY", "60"))
MIN_BACKOFF, MAX_BACKOFF, STABLE = 2, 60, 60
MAX_LOG = 1024 * 1024
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DEP_FILES = ("requirements.txt", "pyproject.toml", "package.json", "package-lock.json")


def notify(bot_dir, text):
    """Sends text to the bot's ADMIN_ID(s) through its own token, in the background."""
    threading.Thread(target=_notify, args=(bot_dir, text), daemon=True).start()


def _notify(bot_dir, text):
    env = read_env(os.path.join(bot_dir, ".env"))
    token, admins = env.get("BOT_TOKEN"), env.get("ADMIN_ID", "")
    for chat in [a.strip() for a in admins.split(",") if a.strip()]:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000],
                                           "disable_web_page_preview": "true"}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15).read()
        except Exception as e:
            log(f"[{os.path.basename(bot_dir)}] notify failed: {e}")


def log_tail(bot_dir, n=25):
    try:
        with open(os.path.join(bot_dir, "bot.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 16384))
            return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])
    except OSError:
        return "(no log)"


def git(d, *args, timeout=120):
    return subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=timeout)


def check_update(bot):
    """Fetches bot's branch; on a new commit resets to it and reinstalls deps. Runs off the main loop."""
    d = bot.dir
    branch = git(d, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    f = git(d, "fetch", "--depth", "1", "origin", branch)
    if f.returncode != 0:
        msg = f.stderr.strip().splitlines()[-1:] or ["?"]
        if msg != bot.last_fetch_error:
            log(f"[{bot.name}] git fetch failed: {msg[0]}")
            bot.last_fetch_error = msg
        return
    bot.last_fetch_error = None
    old = git(d, "rev-parse", "HEAD").stdout.strip()
    new = git(d, "rev-parse", "FETCH_HEAD").stdout.strip()
    if not new or old == new:
        return
    changed = git(d, "diff", "--name-only", old, new).stdout.split() if old else list(DEP_FILES)
    r = git(d, "reset", "--hard", new)
    if r.returncode != 0:
        log(f"[{bot.name}] git reset failed: {r.stderr.strip()}")
        notify(d, f"❌ {bot.name}: не вдалося оновитися до {new[:7]}\n{r.stderr.strip()[-1500:]}")
        return
    subject = git(d, "log", "-1", "--format=%s").stdout.strip()
    log(f"[{bot.name}] updated {old[:7]} -> {new[:7]}: {subject}")
    with open(os.path.join(d, "bot.log"), "ab") as lf:
        lf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} deploy {old[:7]} -> {new[:7]}: {subject}\n".encode())
    if any(os.path.basename(c) in DEP_FILES for c in changed):
        p = subprocess.run(["/usr/local/bin/botctl", "install", bot.name], capture_output=True, text=True, timeout=900)
        with open(os.path.join(d, "bot.log"), "ab") as lf:
            lf.write(("=== dependencies:\n" + p.stdout[-3000:] + p.stderr[-3000:]).encode())
        if p.returncode != 0:
            notify(d, f"❌ {bot.name} {new[:7]}: не вдалося встановити залежності\n\n{(p.stdout + p.stderr)[-2500:]}")
    bot.deployed = (new[:7], subject, time.time())
    bot.restart_requested = True


def updater(bots_ref, stop):
    while not stop.is_set():
        for b in list(bots_ref().values()):
            if b.autoupdate and time.time() >= b.next_check:
                b.next_check = time.time() + UPDATE_EVERY
                try:
                    check_update(b)
                except Exception as e:
                    log(f"[{b.name}] update error: {e}")
        stop.wait(5)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def read_env(path):
    env = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip().removeprefix("export ").strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                env[k] = v
    except FileNotFoundError:
        pass
    return env


def command_for(d):
    """How to start the bot in folder d, or None if nothing runnable is there."""
    j = lambda *p: os.path.join(d, *p)
    if os.path.isfile(j("run.sh")):
        return ["sh", "run.sh"]
    py = j(".venv", "bin", "python") if os.path.exists(j(".venv", "bin", "python")) else "python3"
    for f in ("bot.py", "main.py", "app.py"):
        if os.path.isfile(j(f)):
            return [py, "-u", f]
    if os.path.isfile(j("package.json")):
        try:
            with open(j("package.json"), encoding="utf-8") as f:
                if "start" in json.load(f).get("scripts", {}):
                    return ["npm", "start", "--silent"]
        except (OSError, ValueError):
            pass
    for f in ("index.js", "bot.js", "main.js", "index.mjs"):
        if os.path.isfile(j(f)):
            return ["node", f]
    return None


class Bot:
    def __init__(self, name):
        self.name = name
        self.dir = os.path.join(BOTS_DIR, name)
        self.proc = None
        self.logf = None
        self.started = 0.0
        self.restarts = 0
        self.backoff = MIN_BACKOFF
        self.next_start = 0.0
        self.state = "stopped"
        self.last_exit = None
        self.next_check = 0.0
        self.last_fetch_error = None
        self.restart_requested = False
        self.deployed = None        # (rev, subject, time) of the last deploy, until it's reported
        self.crash_notified = 0.0

    @property
    def enabled(self):
        return not os.path.exists(os.path.join(self.dir, ".disabled"))

    @property
    def autoupdate(self):
        return os.path.exists(os.path.join(self.dir, ".autoupdate")) and os.path.isdir(os.path.join(self.dir, ".git"))

    def open_log(self):
        path = os.path.join(self.dir, "bot.log")
        try:
            if os.path.getsize(path) > MAX_LOG:
                os.replace(path, path + ".1")
        except OSError:
            pass
        return open(path, "ab", buffering=0)

    def start(self):
        cmd = command_for(self.dir)
        if not cmd:
            if self.state != "no-entrypoint":
                log(f"[{self.name}] nothing to run (add bot.py, index.js, package.json or run.sh)")
            self.state = "no-entrypoint"
            self.next_start = time.time() + 30
            return
        env = {
            "HOME": "/root", "LANG": "C.UTF-8", "TZ": os.environ.get("TZ", "UTC"),
            "PATH": ":".join(p for p in (
                os.path.join(self.dir, ".venv", "bin"),
                os.path.join(self.dir, "node_modules", ".bin"),
                BASE_PATH) if p),
            "PYTHONUNBUFFERED": "1", "BOT_NAME": self.name, "NODE_ENV": "production",
        }
        env.update(read_env(os.path.join(self.dir, ".env")))
        self.logf = self.open_log()
        self.logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start: {' '.join(cmd)}\n".encode())
        try:
            self.proc = subprocess.Popen(cmd, cwd=self.dir, env=env, stdin=subprocess.DEVNULL,
                                         stdout=self.logf, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            self.logf.write(f"=== failed to start: {e}\n".encode())
            self.logf.close()
            self.proc = None
            self.schedule_retry(f"failed to start: {e}")
            return
        self.started = time.time()
        self.state = "running"
        log(f"[{self.name}] started pid {self.proc.pid}: {' '.join(cmd)}")

    def schedule_retry(self, why):
        if self.deployed:
            rev, subject, _ = self.deployed
            self.deployed = None
            notify(self.dir, f"❌ {self.name} {rev} ({subject}) впав після деплою: {why}\n\n{log_tail(self.dir)}")
        elif self.backoff >= 16 and time.time() - self.crash_notified > 1800:
            self.crash_notified = time.time()
            notify(self.dir, f"⚠️ {self.name} постійно падає ({why})\n\n{log_tail(self.dir)}")
        self.restarts += 1
        self.state = "backoff"
        self.next_start = time.time() + self.backoff
        log(f"[{self.name}] {why}; restarting in {self.backoff}s")
        self.backoff = min(self.backoff * 2, MAX_BACKOFF)

    def kill(self, wait=5):
        if not self.proc:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(wait)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
        self.reap()

    def reap(self):
        self.last_exit = self.proc.returncode if self.proc else None
        if self.logf:
            try:
                self.logf.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} exited with {self.last_exit}\n".encode())
                self.logf.close()
            except OSError:
                pass
        self.proc = None
        self.logf = None

    def tick(self):
        restart_flag = os.path.join(self.dir, ".restart")
        if os.path.exists(restart_flag) or self.restart_requested:
            self.restart_requested = False
            try:
                os.remove(restart_flag)
            except OSError:
                pass
            log(f"[{self.name}] restart requested")
            self.kill()
            self.backoff = MIN_BACKOFF
            self.next_start = 0
            self.state = "stopped"
        if not self.enabled:
            if self.proc:
                log(f"[{self.name}] disabled, stopping")
                self.kill()
            self.state = "disabled"
            return
        if self.proc:
            if self.proc.poll() is None:
                # A deploy that stays up for 30 s counts as good.
                if self.deployed and time.time() - self.started > 30:
                    rev, subject, _ = self.deployed
                    self.deployed = None
                    notify(self.dir, f"✅ {self.name} оновлено до {rev}: {subject}")
                return
            ran = time.time() - self.started
            self.reap()
            if ran > STABLE:
                self.backoff = MIN_BACKOFF
            self.schedule_retry(f"exited with {self.last_exit} after {int(ran)}s")
            return
        if time.time() >= self.next_start:
            self.start()

    def status(self):
        return {"state": self.state, "pid": self.proc.pid if self.proc else None,
                "since": int(self.started) if self.proc else None,
                "restarts": self.restarts, "last_exit": self.last_exit}


def main():
    os.makedirs(BOTS_DIR, exist_ok=True)
    bots = {}
    stopping = False

    def on_signal(sig, _):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log(f"runner started, bots in {BOTS_DIR}")
    stop_updates = threading.Event()
    threading.Thread(target=updater, args=(lambda: bots, stop_updates), daemon=True).start()
    while not stopping:
        names = {n for n in os.listdir(BOTS_DIR)
                 if not n.startswith(".") and os.path.isdir(os.path.join(BOTS_DIR, n))}
        for n in names - bots.keys():
            bots[n] = Bot(n)
        for n in list(bots.keys() - names):
            log(f"[{n}] folder removed, stopping")
            bots.pop(n).kill()
        for b in bots.values():
            try:
                b.tick()
            except Exception as e:  # keep the other bots running
                log(f"[{b.name}] runner error: {e}")
        try:
            tmp = STATUS + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"updated": int(time.time()), "runner_pid": os.getpid(),
                           "bots": {n: b.status() for n, b in sorted(bots.items())}}, f, indent=1)
            os.replace(tmp, STATUS)
        except OSError:
            pass
        for _ in range(SCAN_EVERY * 4):
            if stopping:
                break
            time.sleep(0.25)
    # Homedroid SIGKILLs the whole deployment 3 s after SIGTERM, and bots run in their own
    # sessions, so stop them all at once and quickly rather than one by one.
    stop_updates.set()
    log("stopping all bots")
    running = [b for b in bots.values() if b.proc]
    for b in running:
        try:
            os.killpg(b.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + 2
    for b in running:
        try:
            b.proc.wait(max(0.0, deadline - time.time()))
        except subprocess.TimeoutExpired:
            pass
    for b in running:
        if b.proc.poll() is None:
            try:
                os.killpg(b.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            b.proc.wait()
        b.reap()
    try:
        os.remove(STATUS)
    except OSError:
        pass
    log("runner stopped")


if __name__ == "__main__":
    sys.exit(main())
