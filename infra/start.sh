#!/bin/sh
# Start command of the Homedroid "Telegram bots" deployment.
cd /srv/telegram-bots
install -m 755 botctl /usr/local/bin/botctl
exec python3 -u runner.py
