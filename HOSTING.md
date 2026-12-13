# Hosting on Visihost / panel hosts (quick guide)

1. Unzip `vion-bot.zip` on your phone/PC. Keep the files together in one folder.
2. In the host panel, create a **Python** server/app (Python 3.10 or newer).
3. Upload every file: `main.py`, `engine.py`, `menu.py`, `config.py`, `requirements.txt`
   (the Dockerfile, Procfile and README are optional).
4. Startup file / command: `main.py`  (or `python main.py`).
5. Install the requirements: use the panel's "install requirements" option, or run in its console:
   `pip install -r requirements.txt`
6. Start the server. The console should print `Telegram bot running.`
7. Open your bot in Telegram, send `/login`, and paste the Instagram sessionid. Repeat `/login` for each account.
8. Test with `/status`, then send `!ping` from the hosted account in Instagram.

Important
- Only one copy of the bot may run at a time. Stop the old host first, or the two fight over Telegram.
- Logins are saved in the `data/` folder next to the files. Keep that folder (do not wipe it on redeploy) so the
  accounts stay hosted after a restart. If it is wiped, just `/login` again.
- If the panel has no write access outside the folder, set the env var `DATA_DIR` to a folder that persists.
- Sending too fast gets Instagram accounts blocked. Keep `/setdelay 1` or higher and `SEND_WORKERS` at 1 or 2 in `config.py`.
- Termux on your phone or a normal VPS usually reaches Instagram faster and gets blocked less than shared panel hosts.
