# clip.pingpro — automatic string-battle reels

Every reel is a new physics game made on GitHub, then posted to Instagram by itself.
Coloured balls bounce in a ring, each tied to the wall by a fan of strings. Crossing an
enemy string cuts it, every wall bounce ties a new string, and a ball with no strings
left is out. Last colour standing wins.

Each slot gets its own seed, so colours, ball count (3–6), string density, theme,
hook line and winner are different every time. Games are picked to run ~40–95 s with
knock-outs spread out (nobody dies in the first 8 s, no endless final duel).

## Files
- `clipper/battle.py` – simulation, renderer (cairo → ffmpeg, 1080×1920, 30 fps) and sound (bounce notes, cut ticks, knock-out boom, win arpeggio)
- `scripts/make_reel.py` – renders the next slot's reel into `queue/` with caption + post.json
- `scripts/publish.py` – same Instagram publisher as abapcodevault (Graph API, media via jsDelivr)
- `.github/workflows/reel.yml` – render → commit → wait for slot → post (9:00, 13:00 and 19:30 IST)
- `.github/workflows/token.yml` – checks/refreshes the token on the 1st and 15th

## Setup (once)
1. Create a **public** GitHub repo (jsDelivr needs public) and push this folder.
2. Make the Instagram account Professional (Creator/Business).
3. Get a token exactly like for abapcodevault and add repo secrets:
   `IG_ACCESS_TOKEN` (and `IG_USER_ID` if it is a system-user token). Optional `GH_PAT` for auto-refresh.
4. Optional repo variable `CLIPPER_HANDLE` (watermark text, default `clip.pingpro`).
5. Actions → "Make and post string-battle reel" → Run workflow with dry_run ticked to test.

Change posting times: edit `SLOTS` in reel.yml and move the two crons to ~50 min before each slot (UTC = IST − 5:30).

Local test: `pip install cairocffi numpy` then `python clipper/battle.py --seed 5 --out /tmp/x`.
