# testbot

Тестовий Telegram-бот (@PizdabolChatAIBot), що працює на Android-телефоні в Homedroid.

**Як вносити зміни:** пуш у `main` → телефон за ~1 хв підтягує коміт, перевстановлює
залежності, якщо вони змінились, і перезапускає бота. Результат приходить адміну в Telegram.
Подробиці для Claude — у [CLAUDE.md](CLAUDE.md).

Команди бота: `/start`, `/help`, `/ping`, `/status`, `/time`, `/dice`, `/buttons`,
`/version`, `/id`, `/logs` (адмін).

Налаштування на телефоні (`.env`, не в git): `BOT_TOKEN`, `ADMIN_ID`, `TZ`.
