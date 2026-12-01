"""
One-time Telegram setup.

1. In Telegram, open @BotFather -> /newbot -> pick a name and a username -> it shows a token.
   Copy the token.
2. Run:  python tg_setup.py --clipboard
3. When asked, open your new bot in Telegram and press Start (or send /start).

Saves TG_BOT_TOKEN and TG_OWNER_ID (your Telegram user id) into .env. The bot will ignore everyone else.
"""
from __future__ import annotations

import getpass
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"


def read_env() -> dict:
    env = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def main() -> None:
    if "--clipboard" in sys.argv:
        token = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                               capture_output=True, text=True).stdout
    else:
        token = getpass.getpass("Paste the BotFather token (hidden, press Enter): ")
    token = token.strip().strip('"').replace("\r", "").replace("\n", "").replace(" ", "")
    if ":" not in token or len(token) < 30:
        raise SystemExit(f"that doesn't look like a BotFather token ({len(token)} characters). "
                         "Copy it again from @BotFather and rerun.")

    api = f"https://api.telegram.org/bot{token}"
    me = requests.get(f"{api}/getMe", timeout=20).json()
    if not me.get("ok"):
        raise SystemExit(f"Telegram rejected the token: {me.get('description')}")
    bot = me["result"]["username"]
    print(f"token OK: @{bot}")

    requests.get(f"{api}/deleteWebhook", timeout=20)
    offset = None
    for u in requests.get(f"{api}/getUpdates", timeout=20).json().get("result", []):
        offset = u["update_id"] + 1  # skip anything old
    print(f"Now open https://t.me/{bot} in Telegram and press Start (or send /start). Waiting up to 3 minutes ...")

    owner = None
    deadline = time.time() + 180
    while time.time() < deadline and owner is None:
        params = {"timeout": 25}
        if offset:
            params["offset"] = offset
        for u in requests.get(f"{api}/getUpdates", params=params, timeout=40).json().get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if msg.get("chat", {}).get("type") == "private" and msg.get("from"):
                owner = msg["from"]
                break
    if owner is None:
        raise SystemExit("didn't get your /start message in time - run this again")
    requests.get(f"{api}/getUpdates", params={"offset": offset}, timeout=20)  # mark as read

    env = read_env()
    env.update(TG_BOT_TOKEN=token, TG_OWNER_ID=str(owner["id"]))
    ENV.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    name = owner.get("username") or owner.get("first_name")
    requests.post(f"{api}/sendMessage", timeout=20, data={
        "chat_id": owner["id"], "text": "✅ Connected. Start the bot on the laptop with run_bot.bat, then send me a YouTube link."})
    print(f"owner set to {name} (id {owner['id']}). Only this account can use the bot.")


if __name__ == "__main__":
    main()
