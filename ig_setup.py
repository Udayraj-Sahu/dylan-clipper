"""
One-time Instagram setup (Instagram API with Instagram Login).

  python ig_setup.py            paste the token from your Meta app -> Instagram -> "Generate token"
  python ig_setup.py --refresh  renew the saved token for another 60 days (do this every ~50 days)
  python ig_setup.py --check    show which account is connected (posts nothing)

The token is typed hidden and saved only in .env next to this script.
"""
from __future__ import annotations

import getpass
import sys
from datetime import datetime, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
API = "https://graph.instagram.com"


def read_env() -> dict:
    env = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def write_env(env: dict) -> None:
    ENV.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")


def get(path: str, **params) -> dict:
    data = requests.get(f"{API}/{path}", params=params, timeout=30).json()
    if "error" in data:
        raise SystemExit(f"Instagram API error: {data['error'].get('message')}")
    return data


def whoami(token: str) -> dict:
    return get("v22.0/me", fields="user_id,username,account_type", access_token=token)


FB = "https://graph.facebook.com/v22.0"


def fb_get(path: str, **params) -> dict:
    data = requests.get(f"{FB}/{path}", params=params, timeout=30).json()
    if "error" in data:
        raise SystemExit(f"Facebook API error: {data['error'].get('message')}")
    return data


def setup_facebook_token(token: str, env: dict) -> None:
    """Facebook-login token (EAA...): find the Instagram account linked to one of your Pages."""
    try:
        perms = fb_get("me/permissions", access_token=token).get("data", [])
        granted = {p["permission"] for p in perms if p.get("status") == "granted"}
    except SystemExit:
        granted = set()
    missing = {"instagram_basic", "instagram_content_publish"} - granted
    if granted and missing:
        raise SystemExit("this token is missing permissions: " + ", ".join(sorted(missing)))

    # System-user token (business portfolio, "Expiration: Never"): no Pages involved,
    # so the Instagram account ID is entered by hand and checked.
    if not {"pages_show_list", "pages_read_engagement"} <= granted:
        ig_id = input("Instagram account ID (the long number next to the account in the app setup / "
                      "Business settings -> Accounts -> Instagram accounts): ").strip()
        if not ig_id.isdigit():
            raise SystemExit("that's not an account ID - it should be only digits")
        me = fb_get(ig_id, fields="username", access_token=token)
        env.update(IG_API="facebook", IG_USER_ID=ig_id, IG_ACCESS_TOKEN=token,
                   IG_TOKEN_EXPIRES="never (system-user token)")
        write_env(env)
        print(f"Token OK (system-user token): @{me.get('username')}")
        return

    expires = "about 1 hour (Explorer token)"
    if env.get("FB_APP_ID") and env.get("FB_APP_SECRET"):
        token = fb_get("oauth/access_token", grant_type="fb_exchange_token", client_id=env["FB_APP_ID"],
                       client_secret=env["FB_APP_SECRET"], fb_exchange_token=token)["access_token"]
        expires = (datetime.now() + timedelta(days=60)).strftime("%Y-%m-%d")

    pages = fb_get("me/accounts", access_token=token,
                   fields="name,instagram_business_account{id,username}").get("data", [])
    linked = [(p["name"], p["instagram_business_account"]) for p in pages if p.get("instagram_business_account")]
    if not linked:
        raise SystemExit(f"found {len(pages)} Facebook Page(s) but none has an Instagram account linked.\n"
                         "Link it: Instagram app -> Accounts Center -> Accounts -> add your Facebook account/Page, "
                         "or Facebook Page settings -> Linked accounts -> Instagram.")
    if len(linked) > 1:
        for i, (name, ig) in enumerate(linked, 1):
            print(f"{i}. @{ig.get('username')} (page {name})")
        name, ig = linked[int(input("Which one? ")) - 1]
    else:
        name, ig = linked[0]
    env.update(IG_API="facebook", IG_USER_ID=ig["id"], IG_ACCESS_TOKEN=token, IG_TOKEN_EXPIRES=expires)
    write_env(env)
    print(f"connected Instagram @{ig.get('username')} via Facebook Page '{name}'. Token valid until: {expires}")
    if "hour" in expires:
        print("note: this token dies in ~1 hour. For a 60-day token put FB_APP_ID and FB_APP_SECRET in .env "
              "(Meta app -> App settings -> Basic) and run this again with a fresh token.")


def main() -> None:
    env = read_env()
    if "--check" in sys.argv:
        if not env.get("IG_ACCESS_TOKEN"):
            raise SystemExit("no token saved yet - run: python ig_setup.py")
        if env.get("IG_API") == "facebook":
            me = fb_get(env["IG_USER_ID"], fields="username", access_token=env["IG_ACCESS_TOKEN"])
            print(f"connected: @{me.get('username')} (via Facebook), id {env['IG_USER_ID']}")
        else:
            me = whoami(env["IG_ACCESS_TOKEN"])
            print(f"connected: @{me.get('username')} ({me.get('account_type')}), id {me.get('user_id')}")
        print(f"token expires around: {env.get('IG_TOKEN_EXPIRES', 'unknown')}")
        return

    if "--refresh" in sys.argv:
        if not env.get("IG_ACCESS_TOKEN"):
            raise SystemExit("no token saved yet - run: python ig_setup.py")
        r = get("refresh_access_token", grant_type="ig_refresh_token", access_token=env["IG_ACCESS_TOKEN"])
        token, secs = r["access_token"], int(r.get("expires_in", 5_184_000))
    else:
        if "--clipboard" in sys.argv:
            import subprocess
            token = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                                   capture_output=True, text=True).stdout
        else:
            token = getpass.getpass("Paste the Instagram token (hidden, press Enter): ")
        token = token.strip().strip('"').strip("'").replace("\r", "").replace("\n", "").replace(" ", "")
        kind = ("Instagram token (good)" if token.startswith("IG") else
                "FACEBOOK token (EAA...) - wrong kind, use the Instagram 'Generate token' button" if token.startswith("EAA")
                else "unknown kind")
        print(f"got {len(token)} characters, starts with '{token[:3]}' -> {kind.split(' - ')[0]}")
        if len(token) < 50:
            raise SystemExit("that's too short to be a token - the paste didn't work. Copy the token again and run:\n"
                             "  .\\.venv\\Scripts\\python ig_setup.py --clipboard")
        if token.startswith("EAA"):
            return setup_facebook_token(token, env)
        secs = 5_184_000  # dashboard tokens are long-lived (60 days)

    me = whoami(token)
    if me.get("account_type") not in ("BUSINESS", "MEDIA_CREATOR", None):
        print(f"warning: account type is {me.get('account_type')} - switch to Creator/Business to post")
    env.update(IG_API="instagram", IG_USER_ID=str(me["user_id"]), IG_ACCESS_TOKEN=token,
               IG_TOKEN_EXPIRES=(datetime.now() + timedelta(seconds=secs)).strftime("%Y-%m-%d"))
    write_env(env)
    print(f"connected Instagram @{me.get('username')} ({me.get('account_type')}). "
          f"Token valid until ~{env['IG_TOKEN_EXPIRES']} - run 'python ig_setup.py --refresh' before then.")


if __name__ == "__main__":
    main()
