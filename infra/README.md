# infra — довідкова копія інфраструктури на телефоні

Тут лежать копії файлів, які працюють на телефоні. **Автоматично вони не деплояться**:
runner оновлює тільки код бота, а не сам себе.

| Файл | Де на телефоні (у Alpine) | Що робить |
|---|---|---|
| `runner.py` | `/srv/telegram-bots/runner.py` | керує ботами в `/root/bots/*`: запуск, перезапуск, git-автодеплой, сповіщення |
| `botctl` | `/usr/local/bin/botctl` (копіюється з `/srv/telegram-bots` при старті) | CLI для керування ботами |
| `start.sh` | `/srv/telegram-bots/start.sh` | команда запуску деплою Homedroid «Telegram bots» |

Homedroid зберігає деплой у `files/deploys.json` (upload-деплой `telegram-bots`, runtime python,
start `sh start.sh`, env `TZ=Europe/Kyiv`, `BOTS_DIR=/root/bots`) і архів у
`files/deploys/telegram-bots/artifact`.

Оновлення вручну, вдома: зібрати `telegram-bots/` (ці файли + `templates/` + `requirements.txt`) у
`.tar.gz`, завантажити як артефакт і натиснути **Redeploy** у дашборді Homedroid
(`http://<телефон>:8800` → Deploys). Або скопіювати файли в `/srv/telegram-bots/` і перезапустити
деплой. Runner коректно зупиняє ботів за SIGTERM (Homedroid дає на це 3 с).
