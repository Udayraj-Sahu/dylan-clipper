#!/usr/bin/env python3
"""Render the reel for the next posting slot into queue/.

Picks the next slot (IST) within LOOKAHEAD minutes, or the current time when none is
close (manual run). Each slot gets its own seed, so every reel is a different game:
other colours, ball count, string density, theme and hook line. Does nothing if the
slot's folder already exists.

Env: SLOTS="13:00,19:30" (IST), CLIPPER_HANDLE="clip.pingpro"
Prints the folder name on the last line (the workflow reads it).
"""
import datetime as dt
import glob
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
SLOTS = [s.strip() for s in os.environ.get("SLOTS", "09:00,13:00,19:30").split(",") if s.strip()]
LOOKAHEAD = 120

TAGS = ("#satisfying #oddlysatisfying #physics #simulation #asmr #colorbattle "
        "#marblerace #satisfyingvideo #reels #explorepage")


def pick_slot(now):
    for s in SLOTS:
        h, m = map(int, s.split(":"))
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if 0 <= (t - now).total_seconds() <= LOOKAHEAD * 60:
            return t
    return now.replace(second=0, microsecond=0)


def caption(meta):
    cols = ", ".join(c.title() for c in meta["colors"])
    hook = meta["hook"] if meta["hook"][-1] in "?.!" else meta["hook"] + "."
    return (f"{hook} {len(meta['colors'])} colors: {cols}.\n"
            "Pause before the end and comment your pick. Did you call it?\n\n"
            "Rules: crossing an enemy string cuts it, every wall bounce adds a string, "
            "lose all your strings and you're out.\n\n" + TAGS)


def main():
    now = dt.datetime.now(IST)
    slot = pick_slot(now)
    key = slot.strftime("%Y-%m-%d_%H%M")
    if glob.glob(os.path.join(ROOT, "queue", key + "_*")):
        print("already queued for", key)
        print("")
        return
    seed = int(hashlib.sha1(key.encode()).hexdigest()[:7], 16)
    folder = os.path.join(ROOT, "queue", f"{key}_reel_battle-{seed}")
    subprocess.run([sys.executable, os.path.join(ROOT, "clipper", "battle.py"),
                    "--seed", str(seed), "--out", folder], check=True)
    meta = json.load(open(os.path.join(folder, "meta.json")))
    json.dump({"type": "reel", "publish_date": slot.strftime("%Y-%m-%d"),
               "publish_time": slot.strftime("%H:%M")},
              open(os.path.join(folder, "post.json"), "w"), indent=2)
    open(os.path.join(folder, "caption.txt"), "w", encoding="utf-8").write(caption(meta))
    print(os.path.basename(folder))


if __name__ == "__main__":
    main()
