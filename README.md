# vion's bot - Telegram-controlled Instagram bot

Control an Instagram account from Telegram. Log in by sending your Instagram session ID (the `sessionid` cookie)
to the bot. Password login is currently broken upstream in instagrapi ("version out of date"). The account stays hosted across restarts.

Telegram ID and bot token are in `config.py` (env vars `OWNER_ID` / `BOT_TOKEN` override them).

## Using it
1. Start the bot (see below). Open your bot in Telegram, send `/menu`, tap **Login**.
2. Paste your `sessionid` cookie value as one message (it is deleted right after).
3. Use `!menu` in any Instagram DM/group. Commands must be sent from the hosted account itself or from an admin.

Multiple accounts: send `/login` once per account (each with its own session ID). `/accounts` lists them, `/logout @username` removes one, and `/status` and `/ping` cover all of them. Each account answers `!` commands on its own, with its own admin list. Delay and attack texts are shared.

Admins: `/add @name` and `/dis @name` (Telegram, by Telegram username) and `!add @name` / `!dis @name`
(Instagram, by Instagram username). Granting/revoking is owner only. The two lists are separate.

`!swipe` needs you to reply to the target message. `!swipe1`, `!attack`, `!nclock` work in the chat they are sent in.
Save attack texts with `/add attack <text>` (repeat to build the list).

Notes: login and session are stored in `data/` (keep it private; /logout deletes them).
Instagram rate-limits fast sending; a 0.1s delay can get the account action-blocked. Raise it with `/setdelay`.
Use an account you can afford to lose, and log in from the IP/country it normally uses.

## Termux (Android)
```
pkg update && pkg upgrade -y
pkg install python git rust binutils libjpeg-turbo libpng -y   # rust builds pydantic
pip install -r requirements.txt
termux-wake-lock
python main.py
```
Background: `pkg install tmux`, `tmux new -s bot`, `python main.py`, detach with Ctrl+B then D.
Disable battery optimisation for Termux.

## RDP / Windows
1. Install Python 3.10+ from python.org (tick "Add to PATH").
2. In the project folder: `pip install -r requirements.txt`, then `python main.py`.
3. Disconnect the RDP session instead of logging off, or use Task Scheduler "At startup".

## VPS (Ubuntu/Debian)
```
sudo apt update && sudo apt install -y python3 python3-venv
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```
Create `/etc/systemd/system/vionbot.service`:
```
[Unit]
Description=vion's bot
After=network-online.target
[Service]
WorkingDirectory=/home/YOU/bot
ExecStart=/home/YOU/bot/.venv/bin/python main.py
Restart=always
User=YOU
[Install]
WantedBy=multi-user.target
```
Then `sudo systemctl enable --now vionbot`; logs: `journalctl -u vionbot -f`.

## Hosting platforms (Railway, Render, Heroku-style)
Deploy as a worker (no web port); `Dockerfile` and `Procfile` are included.
Attach a persistent volume (e.g. at `/data`) and set `DATA_DIR=/data` so the login survives redeploys.
