"""
Telegram bot for the clipper. Only answers the owner set by tg_setup.py.

You send:                                   Bot does:
  a YouTube link                             finds the best moments in the whole VOD, sends 5 reels
  <link> 4:00:00 5:00:00 3                   only that part, 3 reels (times and count are optional)
  reply to a reel: caption | #tag #tag       posts that reel to Instagram (#DylanPage added automatically)
  /upload 2 caption | #tags                  same, for reel 2 of the last batch
  /status   /cancel   /help

Start it with run_bot.bat (or: .venv\\Scripts\\python bot.py).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
PY = sys.executable
for _s in (sys.stdout, sys.stderr):  # Windows console: don't crash on emoji in video titles
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
STATE = ROOT / "state" / "bot_state.json"     # committed to the repo on GitHub, so it survives restarts
sys.path.insert(0, str(ROOT))
import store  # noqa: E402
DEFAULT_TOP = 3

URL_RE = re.compile(r"https?://\S*(youtube\.com|youtu\.be|twitch\.tv)\S*", re.I)
TIME_RE = re.compile(r"^\d{1,2}(:\d{1,2}){1,2}$")


# --------------------------------------------------------------------------- setup
def read_env() -> dict:
    env = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = read_env()
TOKEN = ENV.get("TG_BOT_TOKEN", "")
OWNER = int(ENV.get("TG_OWNER_ID", "0") or 0)
API = f"https://api.telegram.org/bot{TOKEN}"

CHILD_ENV = {**os.environ, "TMP": str(ROOT / ".tmp"), "TEMP": str(ROOT / ".tmp"), "PYTHONIOENCODING": "utf-8"}
(ROOT / ".tmp").mkdir(exist_ok=True)
(ROOT / "work").mkdir(exist_ok=True)


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------- telegram
def tg(method: str, files: dict | None = None, timeout: int = 60, **data):
    for attempt in range(3):
        try:
            r = requests.post(f"{API}/{method}", data=data, files=files, timeout=timeout).json()
            if r.get("ok"):
                return r["result"]
            if r.get("error_code") == 429:
                time.sleep(r.get("parameters", {}).get("retry_after", 5))
                continue
            log(f"telegram {method} error: {r.get('description')}")
            return None
        except requests.RequestException as e:
            log(f"telegram {method} network error: {e}")
            time.sleep(3 * (attempt + 1))
    return None


def send(text: str, reply_to: int | None = None, markup: dict | None = None) -> int | None:
    kw = {"reply_to_message_id": reply_to, "allow_sending_without_reply": True} if reply_to else {}
    if markup:
        kw["reply_markup"] = json.dumps(markup)
    m = tg("sendMessage", chat_id=OWNER, text=text[:4000], disable_web_page_preview=True, **kw)
    return m["message_id"] if m else None


# --------------------------------------------------------------------------- menu
COMMANDS = [
    ("start", "Show the menu"),
    ("status", "What I'm doing right now"),
    ("cancel", "Stop the current clipping"),
    ("howto", "How to send a link"),
    ("campaigns", "Your campaigns and their rules"),
    ("newcampaign", "Add a new campaign"),
    ("resume", "Continue a stopped stream"),
    ("autopost", "Auto-post status, queue, on/off"),
    ("power", "Pause, start or turn off the bot"),
    ("help", "All commands"),
]
BTN_STATUS, BTN_CANCEL, BTN_HOWTO, BTN_HELP = "📊 Status", "🛑 Cancel", "🔗 How to clip", "❓ Help"
BTN_CAMPAIGNS, BTN_NEWCAMP, BTN_RESUME = "🎯 Campaigns", "➕ New campaign", "▶️ Resume"
BTN_AUTOPOST = "🤖 Auto-post"
BTN_POWER = "⏯ Bot on/off"
KEYBOARD = {"keyboard": [[BTN_STATUS, BTN_CANCEL, BTN_RESUME], [BTN_AUTOPOST, BTN_POWER],
                         [BTN_CAMPAIGNS, BTN_NEWCAMP],
                         [BTN_HOWTO, BTN_HELP]],
            "resize_keyboard": True, "is_persistent": True,
            "input_field_placeholder": "Paste a YouTube link..."}
HOWTO = ("🔗 How to make reels\n\n"
         "• Paste a YouTube link → the whole stream, hour by hour, 2 reels per hour\n"
         "• link 3 → 3 reels per hour\n"
         "• link 2:00:00 3:00:00 → only that part, 3 reels\n"
         "• link 2:00:00 3:00:00 5 → only that part, 5 reels\n\n"
         "Each reel comes with a score and a caption. Tap 📤 Post under it, "
         "or reply to it with #hashtags / your own caption | #hashtags.")


def setup_menu() -> None:
    tg("setMyCommands", commands=json.dumps([{"command": c, "description": d} for c, d in COMMANDS]))
    tg("setChatMenuButton", chat_id=OWNER, menu_button=json.dumps({"type": "commands"}))


def post_button(key: str) -> dict:
    return {"inline_keyboard": [[{"text": "📤 Post to Instagram", "callback_data": f"p:{key}"}]]}


def new_button_key(folder: str, clip: int) -> str:
    state["seq"] = state.get("seq", 0) + 1
    key = str(state["seq"])
    state.setdefault("btn", {})[key] = {"folder": folder, "clip": clip}
    return key


class Status:
    """One Telegram message that gets edited as the job progresses (max one edit / 4 s)."""

    def __init__(self, text: str):
        self.id = send(text)
        self.text = text
        self.last = 0.0

    def update(self, text: str, force: bool = False) -> None:
        if not self.id or text == self.text or (not force and time.time() - self.last < 4):
            return
        self.text, self.last = text, time.time()
        tg("editMessageText", chat_id=OWNER, message_id=self.id, text=text[:4000])


# --------------------------------------------------------------------------- state
_lock = threading.Lock()


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        old = ROOT / "work" / "bot_state.json"       # where it lived before state/ existed
        try:
            return json.loads(old.read_text(encoding="utf-8"))
        except Exception:
            return {"offset": 0, "reels": {}, "last_folder": None}


def save_state(st: dict) -> None:
    with _lock:
        STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")


state = load_state()


# --------------------------------------------------------------------------- jobs
job: dict = {"proc": None, "what": None, "started": 0.0, "line": ""}


def fmt_time(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


REELS_PER_HOUR = 2
HOW_TO_POST = ("To post a reel, reply to it with:\n"
               "• post → uses the caption shown\n"
               "• #GTA6 #Funny → shown caption + your hashtags\n"
               "• your own caption | #hashtags → replaces it\n"
               "#DylanPage is always added.")


def run_clipper(url: str, start: str | None, end: str | None, top: int, st: Status, label: str,
                campaign: str | None = None) -> tuple[str, Path | None]:
    """Runs clipper.py once. Returns (result, folder): result is ok / none / cancelled / error:<text>."""
    cmd = [PY, "-u", str(ROOT / "clipper.py"), "run", url, "--top", str(top)]
    if campaign:
        cmd += ["--campaign", campaign]
    if start:
        cmd += ["--start", start]
    if end:
        cmd += ["--end", end]
    log("run: " + " ".join(cmd[2:]))
    proc = subprocess.Popen(cmd, cwd=ROOT, env=CHILD_ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            start_new_session=(os.name != "nt"))   # Linux: own process group, so /cancel kills all
    job["proc"] = proc
    lines, folder = [], None
    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        lines.append(line)
        print("   " + line, flush=True)
        if not line.startswith("[clipper]"):
            continue
        msg = line[len("[clipper] "):]
        if msg.startswith("done -> "):
            folder = Path(msg[len("done -> "):]).parent
        job["line"] = f"{label}: {msg}"
        mins = int((time.time() - job["started"]) // 60)
        st.update(f"⏳ {job['what']}\n\n{label}: {msg}\n\n({mins} min so far)")
    proc.wait()
    job["proc"] = True  # still busy until the whole job ends
    if job.get("cancelled"):
        return "cancelled", None
    if proc.returncode == 0 and folder:
        return "ok", folder
    if any("no strong moments" in x for x in lines[-3:]):
        return "none", None
    return "error:" + "\n".join(lines[-6:]), None


def score_label(score: float) -> str:
    """How much louder than its surroundings the moment was (z-score). Seen on this stream: 2-5."""
    if score >= 4:
        return f"🔥 Score {score:.1f} - strong reaction"
    if score >= 2.5:
        return f"👍 Score {score:.1f} - good"
    return f"🙂 Score {score:.1f} - weaker"


def folder_campaign(folder) -> dict:
    import campaigns
    try:
        src = json.loads((Path(folder) / "source.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    return campaigns.get(src.get("campaign")) or campaigns.match_channel(src.get("channel_id")) or {}


def campaign_name(folder) -> str:
    return folder_campaign(folder).get("name", "no campaign")


def send_reels(folder: Path, label: str) -> int:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    state["last_folder"] = str(folder)
    for i, c in enumerate(manifest, 1):
        cap = (f"🎯 {campaign_name(folder)}\n"
               f"🎬 {label} · Reel {i} · {fmt_time(c['start'])}–{fmt_time(c['end'])}\n"
               f"{score_label(c.get('score', 0))}\n"
               + ("🤖 Queued for auto-post (tap 📤 Post to post it now instead)\n" if autopost_ok(c) and ap_state()["on"]
                  else "") +
               f"\nCaption:\n{suggested_caption(str(folder), i)}\n\n"
               f"Tap 📤 Post, or reply with #hashtags / your caption | #hashtags")
        key = new_button_key(str(folder), i)
        with open(folder / c["video"], "rb") as v, open(folder / c["thumb"], "rb") as th:
            m = tg("sendVideo", files={"video": v, "thumbnail": th}, timeout=300, chat_id=OWNER, caption=cap,
                   supports_streaming="true", width="1080", height="1920", duration=str(int(c["end"] - c["start"])),
                   reply_markup=json.dumps(post_button(key)))
        if m:
            state["reels"][str(m["message_id"])] = {"folder": str(folder), "clip": i}
        else:
            send(f"⚠️ Couldn't send {label} reel {i} - it's in {folder}")
    save_state(state)
    # keep the batch beyond this run (GitHub restarts every ~6 h): small files in state/, videos in the release
    store.save_meta(str(folder))
    for i, c in enumerate(manifest, 1):
        if store.enabled():
            store.put_video(str(folder), i)
        if autopost_ok(c):
            queue_autopost(str(folder), i, c.get("score", 0))
    store.persist(f"New reels: {folder.name}")
    return len(manifest)


def kill_tree(proc) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()


# --------------------------------------------------------------------------- auto-post
def ap_cfg() -> dict:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("autopost", {})
    except Exception:
        cfg = {}
    return {"enabled": True, "min_score": 4.0, "facecam_only": True, "per_day": 4, "gap_hours": 3,
            "max_age_hours": 48, **cfg}


def autopost_ok(clip: dict) -> bool:
    cfg = ap_cfg()
    if clip.get("score", 0) < cfg["min_score"]:
        return False
    return not cfg["facecam_only"] or clip.get("layout") in ("split", "facecam")


def ap_state() -> dict:
    return state.setdefault("autopost", {"on": ap_cfg()["enabled"], "queue": []})


def queue_autopost(folder: str, clip: int, score: float) -> None:
    q = ap_state()["queue"]
    name = Path(folder).name
    if not any(x["folder"] == name and x["clip"] == clip for x in q):
        q.append({"folder": name, "clip": clip, "score": score, "added": time.time()})
        save_state(state)


def posts_today_and_last() -> tuple[int, float]:
    """(posts made today, time of the latest post) from the posting history - manual posts count too."""
    from datetime import datetime
    try:
        led = json.loads(store.STATE_DIR.joinpath("posted_all.json").read_text(encoding="utf-8"))
    except Exception:
        led = []
    today = datetime.now().date()
    times = []
    for p in led:
        try:
            times.append(datetime.fromisoformat(p["at"]))
        except Exception:
            pass
    return sum(t.date() == today for t in times), max((t.timestamp() for t in times), default=0.0)


START_URL = "https://github.com/{repo}/actions/workflows/bot.yml"
shutdown = {"now": False}


def power_menu() -> None:
    paused = state.get("paused")
    on_gh = bool(os.environ.get("GITHUB_ACTIONS"))
    lines = [f"⏯ The bot is {'⏸ PAUSED' if paused else '🟢 WORKING'}" + (" (on GitHub)" if on_gh else " (on the laptop)"),
             "",
             "⏸ Pause: stays online but makes no reels and posts nothing (a running job stops; its progress is "
             "kept for ▶️ Resume). Start again from here.",
             "⏹ Turn off completely: shuts down and uses no GitHub time. Start again from the GitHub app: "
             "Actions → Clip bot (24/7) → Run workflow."]
    first = ({"text": "▶️ Start working", "callback_data": "o:start"} if paused
             else {"text": "⏸ Pause", "callback_data": "o:pause"})
    send("\n".join(lines), markup={"inline_keyboard": [[first], [{"text": "⏹ Turn off completely",
                                                                  "callback_data": "o:off"}]]})


def handle_power(action: str, cq: dict) -> None:
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    msg_id = (cq.get("message") or {}).get("message_id")
    if msg_id:
        tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg_id, reply_markup=json.dumps({"inline_keyboard": []}))
    if action == "pause":
        state["paused"] = True
        if job["proc"]:
            job["cancelled"] = True
            if job["proc"] is not True:
                kill_tree(job["proc"])
        save_state(state)
        store.persist("Bot paused")
        send("⏸ Paused. No new reels, no auto-posting. Tap ⏯ Bot on/off → ▶️ Start working to continue.",
             markup=KEYBOARD)
    elif action == "start":
        state["paused"] = False
        save_state(state)
        store.persist("Bot started")
        send("▶️ Working again. Send a link, or tap ▶️ Resume for a stream that was stopped.", markup=KEYBOARD)
        offer_resume(only_if_any=True)
    elif action == "off":
        send("Turn the bot off completely? It stops now and doesn't restart by itself.",
             markup={"inline_keyboard": [[{"text": "⏹ Yes, turn off", "callback_data": "o:offyes"},
                                          {"text": "Cancel", "callback_data": "o:keep"}]]})
    elif action == "offyes":
        if job["proc"]:
            job["cancelled"] = True
            if job["proc"] is not True:
                kill_tree(job["proc"])
        state["off"] = True
        save_state(state)
        store.persist("Bot turned off")
        repo = store.repo() or "your repo"
        send(f"⏹ Turning off. To start it again: GitHub app → {repo} → Actions → \"Clip bot (24/7)\" → "
             f"Run workflow, or open {START_URL.format(repo=repo)} and tap Run workflow.\n"
             f"Unfinished streams and the auto-post queue are kept.")
        shutdown["now"] = True
    elif action == "keep":
        send("OK, the bot stays on.")


def autopost_tick() -> None:
    """Called every minute: posts the best queued reel if the daily limit and spacing allow it."""
    a = ap_state()
    cfg = ap_cfg()
    now = time.time()
    # drop reels that waited too long or were posted another way meanwhile
    a["queue"] = [x for x in a["queue"] if now - x["added"] < cfg["max_age_hours"] * 3600
                  and not manual_done(str(store.OUT / x["folder"]), x["clip"])
                  and not manual_done(str(store.REELS_META / x["folder"]), x["clip"])]
    if not a["on"] or not a["queue"] or uploads["active"] or state.get("paused"):
        return
    today, last = posts_today_and_last()
    if today >= cfg["per_day"] or now - last < cfg["gap_hours"] * 3600:
        return
    item = max(a["queue"], key=lambda x: (x["score"], -x["added"]))
    a["queue"].remove(item)
    save_state(state)
    folder = store.ensure_folder(item["folder"], item["clip"])
    send(f"🤖 Auto-posting a 🔥 reel (score {item['score']:.1f}) from {campaign_name(folder)}...")
    start_thread(run_upload, folder, item["clip"], "post", None)


def autopost_loop() -> None:
    while True:
        try:
            autopost_tick()
        except Exception:
            log("autopost: " + traceback.format_exc().splitlines()[-1])
        time.sleep(60)


def autopost_status() -> None:
    a, cfg = ap_state(), ap_cfg()
    today, last = posts_today_and_last()
    wait = max(0.0, last + cfg["gap_hours"] * 3600 - time.time())
    nxt = ("now" if wait == 0 else f"in {int(wait // 3600)}h {int(wait % 3600 // 60)}m") \
        if today < cfg["per_day"] else "tomorrow (daily limit reached)"
    lines = [f"🤖 Auto-post is {'ON' if a['on'] else 'OFF'}",
             f"Posts 🔥 reels only (score {cfg['min_score']:g}+, facecam layout), max {cfg['per_day']} a day, "
             f"{cfg['gap_hours']:g} h apart.",
             f"Posted today: {today}/{cfg['per_day']} · next possible post: {nxt}",
             f"Waiting in the queue: {len(a['queue'])}"]
    for x in sorted(a["queue"], key=lambda x: -x["score"])[:8]:
        lines.append(f"  🔥 {x['score']:.1f} · {x['folder']} reel {x['clip']}")
    btns = [[{"text": "⏸ Turn auto-post OFF" if a["on"] else "▶️ Turn auto-post ON", "callback_data": "a:toggle"}]]
    if a["queue"]:
        btns.append([{"text": "🗑 Empty the queue", "callback_data": "a:clear"}])
    send("\n".join(lines), markup={"inline_keyboard": btns})


def vod_info(url: str) -> dict:
    import yt_dlp
    import clipper
    with clipper.ytdl({**clipper.YDL_BASE, "skip_download": True}, url) as ydl:
        return ydl.extract_info(url, download=False)


def finish_job() -> bool:
    cancelled = bool(job.get("cancelled"))
    job.update(proc=None, what=None, line="", cancelled=False)
    return cancelled


def campaign_gate(info: dict, st: Status) -> dict | None:
    """Every link must belong to a campaign profile (matched by YouTube channel)."""
    import campaigns
    camp = campaigns.match_info(info)
    if not camp:
        names = ", ".join(c["name"] for c in campaigns.load_all().values()) or "none yet"
        st.update(f"⛔ \"{info.get('title', 'This video')}\" is from {campaigns.channel_name(info)}, "
                  f"which isn't in any of your campaigns ({names}).\n\n"
                  f"Send me that campaign's rules to add it.", force=True)
    return camp


def campaign_window(camp: dict, info: dict) -> tuple[float, float]:
    """Part of the stream (seconds from its start) that falls inside the campaign's dates."""
    from datetime import datetime
    t0 = info.get("release_timestamp") or info.get("timestamp")
    lo, hi = 0.0, float("inf")
    if t0 and camp.get("footage_from"):
        lo = max(0.0, datetime.fromisoformat(camp["footage_from"]).timestamp() - t0)
    if t0 and camp.get("footage_to"):
        hi = datetime.fromisoformat(camp["footage_to"]).timestamp() - t0
    return lo, hi


def run_clip_job(url: str, start: str | None, end: str | None, top: int) -> None:
    """A link with times: one part, `top` reels."""
    where = f"{start}–{end or 'end'}"
    job.update(what=f"clipping {where}", started=time.time())
    st = Status(f"⏳ Got it. Checking the stream...")
    info = vod_info(url)
    camp = campaign_gate(info, st)
    if not camp:
        finish_job()
        return
    lo, hi = campaign_window(camp, info)
    s_sec = sum(float(x) * 60 ** i for i, x in enumerate(reversed(start.split(":"))))
    warn = (f"\n⚠️ Part of this range is before the campaign start ({fmt_time(lo)} into the stream) - "
            f"reels from that part will be refused when posting." if s_sec < lo else "")
    st.update(f"🎯 {camp['name']}\n⏳ Looking for the {top} best moments in {where}...{warn}", force=True)
    result, folder = run_clipper(url, start, end, top, st, where, camp["id"])
    finish_job()
    if result == "ok":
        mins = max(1, int((time.time() - job["started"]) // 60))
        st.update(f"✅ Reels ready ({mins} min). Sending...", force=True)
        send_reels(folder, where)
        send(HOW_TO_POST)
    elif result == "cancelled":
        st.update("🛑 Cancelled.", force=True)
    elif result == "none":
        st.update(f"🤷 No strong moments in {where}. Try another part.", force=True)
    else:
        st.update(f"❌ Something went wrong:\n{result[6:]}", force=True)


def run_full_job(url: str, per_hour: int = REELS_PER_HOUR) -> None:
    """A plain link: the whole VOD, one hour at a time, reels sent as each hour finishes."""
    job.update(what="reading the VOD", started=time.time())
    st = Status("⏳ Got it. Checking the stream...")
    info = vod_info(url)
    title = info.get("title", "stream")
    if info.get("live_status") in ("is_live", "is_upcoming"):
        finish_job()
        st.update(f"🔴 \"{title}\" is still live. Send a time range of the part that already happened, "
                  f"e.g. {url} 0:00:00 1:00:00", force=True)
        return
    dur = float(info.get("duration") or 0)
    if dur <= 0:
        finish_job()
        st.update("❌ Couldn't tell how long this video is. Send it with a time range instead.", force=True)
        return

    camp = campaign_gate(info, st)
    if not camp:
        finish_job()
        return
    lo, hi = campaign_window(camp, info)
    if lo >= dur or hi <= 0:
        finish_job()
        st.update(f"⛔ None of this stream is inside the {camp['name']} campaign dates.", force=True)
        return

    # resume: the same stream with the same reels-per-hour continues where it stopped
    vid = info.get("id") or url
    prog = state.setdefault("progress", {}).get(vid)
    if prog and prog.get("per_hour") == per_hour:
        hours = [tuple(h) for h in prog["hours"]]
    else:
        # hours are counted from the campaign start (or the stream start), up to the campaign end
        first, last = lo, min(dur, hi)
        hours = []
        t = first
        while t < last:
            end = min(t + 3600, last)
            if end - t >= 300 or not hours:      # skip a last bit shorter than 5 min
                hours.append((t, end))
            t += 3600
        prog = {"url": url, "title": title, "per_hour": per_hour, "campaign": camp["id"],
                "hours": [list(h) for h in hours], "done": []}
        state["progress"][vid] = prog
    save_state(state)
    done = set(prog["done"])

    job["what"] = f"\"{title}\" ({fmt_time(dur)}) - {len(hours)} hours, {per_hour} reels each"
    note = ""
    if done:
        note += f"\n▶️ Resuming: {len(done)} of {len(hours)} hours were already done, continuing with the rest."
    if lo > 0:
        note += f"\n⏭ Starting at {fmt_time(lo)}: the part before was recorded before the campaign start."
    if hi < dur:
        note += f"\n⏭ Stopping at {fmt_time(hi)}: the rest is after the campaign end."
    st.update(f"🎯 {camp['name']}\n⏳ {job['what']}{note}\nReels arrive after each hour is done (~6 min per hour).",
              force=True)

    total, empty, failed = 0, 0, 0
    for k, (a, b) in enumerate(hours, 1):
        if k in done:
            continue
        label = f"Hour {k}/{len(hours)}"
        result, folder = ("cancelled", None) if job.get("cancelled") else \
            run_clipper(url, fmt_time(a), fmt_time(b), per_hour, st, label, camp["id"])
        if result == "cancelled":
            finish_job()
            n_done = len(prog["done"])
            st.update(f"🛑 Stopped after {n_done} of {len(hours)} hours ({total} new reels).\n"
                      f"Tap ▶️ Resume later to continue from hour {n_done + 1}.", force=True)
            return
        if result == "ok":
            total += send_reels(folder, label)
        elif result == "none":
            empty += 1
            send(f"🤷 {label} ({fmt_time(a)}–{fmt_time(b)}): no strong moments, skipped.")
        else:
            failed += 1
            send(f"⚠️ {label} failed, moving on (▶️ Resume retries it later):\n{result[6:][-500:]}")
        if result in ("ok", "none"):          # failed hours stay open so Resume retries them
            prog["done"].append(k)
            save_state(state)
    mins = int((time.time() - job["started"]) // 60)
    finish_job()
    extra = (f", {empty} quiet hours skipped" if empty else "") + (f", {failed} failed" if failed else "")
    if not failed:
        state["progress"].pop(vid, None)      # all hours done - nothing left to resume
        save_state(state)
    st.update(f"✅ {len(hours)} hours checked in {mins} min: {total} new reels{extra}."
              + ("\nTap ▶️ Resume to retry the failed hours." if failed else ""), force=True)
    send(HOW_TO_POST)


def unfinished() -> list[tuple[str, dict]]:
    return [(vid, p) for vid, p in state.get("progress", {}).items() if len(p["done"]) < len(p["hours"])]


def offer_resume(only_if_any: bool = False) -> None:
    items = unfinished()
    if not items:
        if not only_if_any:
            send("Nothing to resume - every stream you sent is finished.", markup=KEYBOARD)
        return
    for vid, p in items:
        send(f"⏸ Unfinished: \"{p['title']}\"\n{len(p['done'])} of {len(p['hours'])} hours done "
             f"({p['per_hour']} reels per hour).",
             markup={"inline_keyboard": [[{"text": "▶️ Resume", "callback_data": f"r:{vid}"},
                                          {"text": "🗑 Forget it", "callback_data": f"f:{vid}"}]]})


def suggested_caption(folder: str, clip: int) -> str:
    """The free quote caption made by clipper.py (or made now for older reels)."""
    try:
        c = json.loads((Path(folder) / "manifest.json").read_text(encoding="utf-8"))[clip - 1]
    except Exception:
        return ""
    cap = c.get("caption", "")
    if not cap or cap.startswith("TODO"):
        import clipper
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        cap = clipper.caption_from_transcript(c.get("transcript", ""), cfg)
    return cap


POST_WORDS = {"post", "ok", "okay", "yes", "upload", "go", "✅", "👍"}


def parse_reply(text: str, suggested: str) -> tuple[str, str]:
    """-> (caption, hashtags).  'post' / only hashtags = use the suggested caption."""
    if "|" in text:
        cap, tags = text.split("|", 1)
        return cap.strip(), tags.strip()
    words = text.split()
    tags = " ".join(w for w in words if w.startswith("#"))
    rest = [w for w in words if not w.startswith("#")]
    if not rest or (len(rest) == 1 and rest[0].lower().strip("!.") in POST_WORDS):
        return suggested, tags
    return " ".join(rest), tags


uploads = {"active": 0}


def run_upload(folder: str, clip: int, text: str, reply_to: int | None) -> None:
    uploads["active"] += 1
    try:
        _run_upload(folder, clip, text, reply_to)
    finally:
        uploads["active"] -= 1


def manual_done(folder: str, clip: int) -> bool:
    try:
        posted = json.loads((Path(folder) / "posted.json").read_text(encoding="utf-8"))
    except Exception:
        return False
    return f"clip_{clip:02d}" in posted


def offer_manual_post(folder: str, clip: int, caption: str, tags: str, reply_to: int | None) -> None:
    """Instagram refuses API uploads but the app works: hand over the exact caption to post by hand."""
    sys.path.insert(0, str(ROOT))
    import publish
    camp = folder_campaign(folder)
    full = publish.build_caption(caption, tags, camp.get("required_hashtags", []))
    key = new_button_key(folder, clip)
    save_state(state)
    send("📱 Post it by hand meanwhile:\n"
         "1. Open the reel above → ⋯ → Save to gallery\n"
         "2. Instagram app → ➕ → Reel → pick it\n"
         "3. Paste this caption (long-press the next message → Copy):", reply_to)
    send(full)
    send("When it's up on Instagram, tap the button so I don't post it again:",
         markup={"inline_keyboard": [[{"text": "✅ I posted it myself", "callback_data": f"m:{key}"}]]})


def _run_upload(folder: str, clip: int, text: str, reply_to: int | None) -> None:
    folder = store.ensure_folder(folder, clip)     # rebuild the batch if this is a fresh run (GitHub restart)
    caption, tags = parse_reply(text, suggested_caption(folder, clip))
    if len(caption) < 3:
        send("This reel has no caption yet - reply with: your caption | #hashtags", reply_to)
        return
    st_id = send(f"⏳ Uploading reel {clip} to Instagram...", reply_to)
    cmd = [PY, "-u", str(ROOT / "publish.py"), folder, "--clip", str(clip), "--caption", caption, "--tags", tags]
    # Instagram sometimes refuses API uploads for hours ("ProcessingFailedError") while posting in the app
    # still works. Then: give the caption to post by hand right away, and keep retrying in the background.
    for attempt, wait in enumerate([0, 15, 30, 45, 60]):
        if wait:
            msg = (f"⏸ Instagram is refusing automatic uploads right now. I'll try reel {clip} again by myself "
                   f"in {wait} min (attempt {attempt + 1} of 5) - or post it by hand with the caption I sent.")
            if st_id:
                tg("editMessageText", chat_id=OWNER, message_id=st_id, text=msg)
            time.sleep(wait * 60)
            if manual_done(folder, clip):
                if st_id:
                    tg("editMessageText", chat_id=OWNER, message_id=st_id,
                       text=f"👍 Reel {clip}: you posted it yourself - stopped trying.")
                return
        r = subprocess.run(cmd, cwd=ROOT, env=CHILD_ENV, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=1200)
        out = (r.stdout + r.stderr).strip()
        if "ProcessingFailedError" not in out:
            break
        if attempt == 0:
            offer_manual_post(folder, clip, caption, tags, reply_to)
    posted = re.search(r"posted -> (\S+)", out)
    lines = out.splitlines()
    check = []
    if "CAMPAIGN CHECK:" in lines:   # the campaign check list from publish.py
        i = lines.index("CAMPAIGN CHECK:")
        check = [x.strip() for x in lines[i + 1:] if x.strip().startswith(("✅", "❌", "👀"))]
    # the real error = the last lines that aren't part of the check list or the caption print-out
    after = lines[lines.index("CAMPAIGN CHECK:") + 1:] if "CAMPAIGN CHECK:" in lines else lines
    errors = [x.strip() for x in after if x.strip() and not x.strip().startswith(("✅", "❌", "👀", "---"))
              and x.strip() != "uploading ..."][-4:] or ["(no error text - see the bot window)"]
    if posted:
        text = f"✅ Reel {clip} posted: {posted.group(1)}\n\nCampaign check:\n" + "\n".join(check)
    elif any(x.startswith("❌") for x in check):
        text = (f"❌ Reel {clip} NOT posted - campaign check failed (the ❌ lines):\n\n" + "\n".join(check))
    elif "ProcessingFailedError" in out:
        text = (f"❌ Reel {clip} NOT posted - Instagram kept refusing uploads for over 2 hours.\n"
                f"Wait a few hours and tap 📤 Post again. If it still fails tomorrow, send this message "
                f"to whoever set up the bot.")
    else:
        text = (f"❌ Reel {clip} NOT posted - the campaign check passed, but the upload to Instagram failed:\n"
                + "\n".join(errors) + "\n\nTap 📤 Post again in a few minutes. "
                f"If it keeps failing, send this message to whoever set up the bot.")
    if st_id:
        tg("editMessageText", chat_id=OWNER, message_id=st_id, text=text[:4000])
    else:
        send(text, reply_to)


def start_thread(fn, *args) -> None:
    def wrapper():
        try:
            fn(*args)
        except Exception:
            log(traceback.format_exc())
            send("❌ Unexpected error:\n" + traceback.format_exc().splitlines()[-1])
            if fn in (run_clip_job, run_full_job):
                job.update(proc=None, what=None, line="", cancelled=False)
    threading.Thread(target=wrapper, daemon=True).start()


# --------------------------------------------------------------------------- commands
HELP = ("Send a YouTube link → I go through the whole stream hour by hour and send 2 reels per hour "
        "as each hour is done (each with a score 🔥/👍/🙂).\n"
        "<link> 3 → 3 reels per hour\n"
        "<link> 4:00:00 5:00:00 3 → only that part, 3 reels\n\n"
        "To post a reel: tap 📤 Post under it (asks to confirm), or reply to it with:\n"
        "  post → posts it with the caption shown\n"
        "  #GTA6 #Funny → shown caption + your hashtags\n"
        "  your caption | #hashtags → your own caption\n"
        "(#DylanPage is always added)\n"
        "/upload 2 post #GTA6 → same, for reel 2 of the last batch\n"
        "/status → what I'm doing\n/cancel → stop the current clipping")


def handle(msg: dict) -> None:
    text = (msg.get("text") or "").strip()
    mid = msg["message_id"]
    if not text:
        return

    text = {BTN_STATUS: "/status", BTN_CANCEL: "/cancel", BTN_HOWTO: "/howto", BTN_HELP: "/help",
            BTN_CAMPAIGNS: "/campaigns", BTN_NEWCAMP: "/newcampaign", BTN_RESUME: "/resume",
            BTN_AUTOPOST: "/autopost", BTN_POWER: "/power"}.get(text, text)
    if text == "/power":
        power_menu()
        return
    if text == "/autopost":
        autopost_status()
        return

    # new-campaign wizard: while it's open, plain text answers its questions
    if wiz["step"] and not text.startswith("/"):
        wizard_input(text)
        return
    if wiz["step"] and text == "/cancel" and not job["proc"]:
        wiz.update(step=None, data={})
        send("New campaign cancelled.", markup=KEYBOARD)
        return
    if text == "/newcampaign":
        wiz.update(step="link", data={})
        send("➕ New campaign (step 1 of 3)\n\nSend me a YouTube or Twitch link from this campaign's streamer "
             "(any stream or video from their channel).\n\nTap 🛑 Cancel to stop.", markup=KEYBOARD)
        return
    if text == "/resume":
        offer_resume()
        return
    if text == "/campaigns":
        import campaigns
        allc = campaigns.load_all()
        body = "\n\n".join(campaigns.summary(c) for c in allc.values()) or "No campaigns yet."
        send(f"Your campaigns ({len(allc)}) - a link is matched to one by its YouTube channel:\n\n{body}\n\n"
             f"Tap ➕ New campaign to add one.", markup=KEYBOARD)
        return
    if text in ("/start", "/help"):
        send(HELP, markup=KEYBOARD)
        return
    if text == "/howto":
        send(HOWTO, markup=KEYBOARD)
        return
    if text == "/status":
        if job["proc"]:
            mins = int((time.time() - job["started"]) // 60)
            send(f"⏳ {job['what']} - {mins} min so far\n{job['line']}")
        else:
            send("💤 Idle. Send a YouTube link.")
        return
    if text == "/cancel":
        if not job["proc"]:
            send("Nothing is running.")
            return
        job["cancelled"] = True
        if job["proc"] is not True:
            kill_tree(job["proc"])
        send("Stopping...")
        return

    reply = msg.get("reply_to_message")
    if reply and str(reply["message_id"]) in state["reels"]:
        r = state["reels"][str(reply["message_id"])]
        start_thread(run_upload, r["folder"], r["clip"], text, mid)
        return

    m = re.match(r"^/upload\s+(\d+)\s+(.+)$", text, re.S)
    if m:
        if not state.get("last_folder"):
            send("No reels yet - send a link first.")
            return
        start_thread(run_upload, state["last_folder"], int(m.group(1)), m.group(2), mid)
        return

    u = URL_RE.search(text)
    if u and state.get("paused"):
        send("⏸ The bot is paused, so I'm not making reels. Tap ⏯ Bot on/off → ▶️ Start working, "
             "then send the link again.", markup=KEYBOARD)
        return
    if u:
        if job["proc"]:
            send(f"I'm still busy ({job['what']}). Send it again when I'm done, or /cancel.")
            return
        extra = text.replace(u.group(0), " ").split()
        times = [x for x in extra if TIME_RE.match(x)]
        nums = [int(x) for x in extra if x.isdigit()]
        # mark busy before the thread starts, so a second link can't sneak in
        job.update(proc=True, what="starting", started=time.time(), line="", cancelled=False)
        if times:   # a part of the VOD: that many reels (default 3)
            top = min(max(nums[0], 1), 15) if nums else DEFAULT_TOP
            start_thread(run_clip_job, u.group(0), times[0], times[1] if len(times) > 1 else None, top)
        else:       # plain link: whole VOD hour by hour (optional number = reels per hour)
            per_hour = min(max(nums[0], 1), 5) if nums else REELS_PER_HOUR
            start_thread(run_full_job, u.group(0), per_hour)
        return

    if reply:
        send("That's not one of my reels. Reply to the video itself.", mid)
    else:
        send(HELP)


wiz: dict = {"step": None, "data": {}}


def wizard_input(text: str) -> None:
    import campaign_wizard as cw
    import campaigns
    d, step = wiz["data"], wiz["step"]
    if step == "link":
        u = URL_RE.search(text)
        if not u:
            send("Please send a YouTube or Twitch link from the streamer's channel (or tap 🛑 Cancel).")
            return
        send("⏳ Reading the channel...")
        try:
            info = vod_info(u.group(0))
        except Exception as e:
            send(f"Couldn't read that link ({type(e).__name__}). Try another one.")
            return
        key = campaigns.channel_key(info)
        if not key:
            send("I can't read a channel from that link. Send a YouTube video/stream link or a Twitch VOD link "
                 "(twitch.tv/videos/...).")
            return
        d.update(channel_id=key, channel_name=campaigns.channel_name(info))
        used = campaigns.match_channel(key)
        warn = (f"\n⚠️ {d['channel_name']} is already in the campaign \"{used['name']}\". Links go to the first "
                f"matching campaign, so remove the old one if this replaces it." if used else "")
        wiz["step"] = "name"
        send(f"📺 Channel: {d['channel_name']}{warn}\n\n➕ Step 2 of 3: what should this campaign be called?\n"
             f"(for example: {d['channel_name']} GTA 6)\n\n"
             f"🎥 Meanwhile I'm looking for the facecam in this stream - I'll send a preview in about a minute.")
        dur = float(info.get("duration") or 0)
        if dur > 60 and info.get("live_status") not in ("is_live", "is_upcoming"):
            d["detect"] = "running"
            start_thread(detect_facecam_for_wizard, u.group(0), dur, wiz["data"])
        else:
            send("🎥 That link is live or very short, so I can't look for the facecam - reels will use the "
                 "whole frame. (You can make a new campaign later with a finished stream to set it.)")
    elif step == "name":
        d["name"] = text.strip()[:60]
        wiz["step"] = "rules"
        send("➕ Step 3 of 3: paste the campaign's rules text (the whole thing).\n"
             "I'll read the hashtags and the start date out of it, and keep the full text with the campaign.")
    elif step == "rules":
        d.update(rules=text, hashtags=cw.find_hashtags(text), start=cw.start_date_from_rules(text), end=None)
        wiz["step"] = "review"
        send(cw.summary(d), markup=cw.SUMMARY_BUTTONS)
    elif step == "tags":
        d["hashtags"] = cw.find_hashtags(" ".join(w if w.startswith("#") else f"#{w}" for w in text.split()))
        wiz["step"] = "review"
        send(cw.summary(d), markup=cw.SUMMARY_BUTTONS)
    elif step in ("start", "end"):
        if text.strip().lower() in ("none", "no", "-", "no end"):
            d[step] = None
        else:
            date = cw.parse_date(text)
            if not date:
                send("I couldn't read that date. Write it like: 19 November 2026  (or 2026-11-19)")
                return
            d[step] = date
        wiz["step"] = "review"
        send(cw.summary(d), markup=cw.SUMMARY_BUTTONS)
    else:
        send("Use the buttons under the summary: ✅ Save, change something, or ❌ Cancel.")


def detect_facecam_for_wizard(url: str, duration: float, d: dict) -> None:
    """Runs in the background while you answer the other questions."""
    import facecam
    try:
        result, pv, frames = facecam.detect_from_url(url, duration, ROOT / "work" / "facecam")
    except Exception as e:
        result, pv, frames = {"mode": "fit", "reason": f"facecam search failed ({type(e).__name__})"}, None, []
    d["_frames"] = frames          # kept in memory so a corner can be searched without downloading again
    d["layout"] = facecam.layout_for(result)
    d["facecam_reason"] = result["reason"]
    d["detect"] = "done"
    if d is not wiz["data"]:      # wizard was cancelled or restarted meanwhile
        return
    if result["mode"] == "split" and pv and pv.exists():
        send_facecam_preview(pv, f"🎥 {result['reason']}.")
    elif len(frames) >= 2:
        ask_corner("🎥 I couldn't find the facecam by myself.")
    else:
        send(f"🎥 {result['reason']} - reels will use the whole frame.")


CORNER_BUTTONS = {"inline_keyboard": [
    [{"text": "↖ Top-left", "callback_data": "w:c_tl"}, {"text": "↗ Top-right", "callback_data": "w:c_tr"}],
    [{"text": "↙ Bottom-left", "callback_data": "w:c_bl"}, {"text": "↘ Bottom-right", "callback_data": "w:c_br"}],
    [{"text": "🖼 No facecam / use whole frame", "callback_data": "w:fcfit"}]]}


def ask_corner(intro: str) -> None:
    send(f"{intro}\nWhere is the streamer's facecam on the screen?", markup=CORNER_BUTTONS)


def send_facecam_preview(pv: Path, title: str) -> None:
    cap = (f"{title}\n\nLeft: the stream, with the facecam box in green. Right: what a reel will look like.\n"
           f"Is that right?")
    buttons = {"inline_keyboard": [[{"text": "✅ Looks right", "callback_data": "w:fcok"}],
                                   [{"text": "↔ Wrong - let me pick the corner", "callback_data": "w:fcpick"}],
                                   [{"text": "🖼 Use whole frame", "callback_data": "w:fcfit"}]]}
    with open(pv, "rb") as f:
        tg("sendPhoto", files={"photo": f}, chat_id=OWNER, caption=cap, reply_markup=json.dumps(buttons))


def handle_wizard_button(action: str, cq: dict) -> None:
    import campaign_wizard as cw
    import campaigns
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    if not wiz["step"]:
        send("That new-campaign setup has already finished. Tap ➕ New campaign to start again.")
        return
    d = wiz["data"]
    if action == "fcpick" or action.startswith("c_"):
        msg_id = (cq.get("message") or {}).get("message_id")
        if msg_id:
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg_id,
               reply_markup=json.dumps({"inline_keyboard": []}))
        if action == "fcpick":
            ask_corner("OK, let's place it by hand.")
            return
        import facecam
        frames = d.get("_frames") or []
        if len(frames) < 2:
            send("I don't have frames of this stream any more - reels will use the whole frame.")
            d["layout"] = {"layout": "fit"}
            return
        corner = action[2:]
        send(f"⏳ Looking for the facecam edges in the {facecam.CORNERS[corner]} corner...")
        result, pv = facecam.corner_preview(frames, corner, ROOT / "work" / "facecam")
        if result["mode"] != "split":
            ask_corner(f"🤷 {result['reason']}. Try another corner?")
            return
        d["layout"] = facecam.layout_for(result)
        send_facecam_preview(pv, f"🎥 {result['reason']}.")
        return
    if action in ("fcok", "fcfit"):
        msg_id = (cq.get("message") or {}).get("message_id")
        if msg_id:
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg_id,
               reply_markup=json.dumps({"inline_keyboard": []}))
        if action == "fcfit":
            d["layout"] = {"layout": "fit"}
            send("OK - reels for this campaign will show the whole frame (nobody cropped).")
        else:
            send("👍 Facecam position saved for this campaign (applies when you tap ✅ Save).")
        if wiz["step"] == "review":
            send(cw.summary(d), markup=cw.SUMMARY_BUTTONS)
        return
    if action == "save":
        if d.get("detect") == "running":
            send("🎥 Still looking for the facecam - tap ✅ Save again in a minute "
                 "(or it will use the whole frame).")
            d["detect"] = "skip-on-next-save"
            return
        path = cw.save(d)
        camp = campaigns.get(path.stem)
        wiz.update(step=None, data={})
        lay = camp.get("layout", {})
        how = ("Reels: facecam on top, gameplay below." if lay.get("facecam")
               else "Reels: whole frame. For a facecam layout, make the campaign again with a finished stream link.")
        send(f"✅ Campaign saved.\n\n{campaigns.summary(camp)}\n\n{how}\n"
             f"Links from this channel now use these rules.", markup=KEYBOARD)
    elif action == "cancel":
        wiz.update(step=None, data={})
        send("New campaign cancelled.", markup=KEYBOARD)
    elif action == "tags":
        wiz["step"] = "tags"
        send("Send the hashtags every post of this campaign must have, e.g.  #DylanPage #GTA6\n"
             "(send - for none)")
    elif action == "start":
        wiz["step"] = "start"
        send("From which date does footage count? e.g.  19 November 2026  (India time)")
    elif action == "end":
        wiz["step"] = "end"
        send("Until which date does footage count? e.g.  30 November 2026   (send  none  for no end)")


def handle_button(cq: dict) -> None:
    """Inline buttons: p:KEY = Post tapped (ask to confirm), y:KEY = confirmed, n:KEY = not now,
    r:VID / f:VID = resume / forget an unfinished stream, w:* = new-campaign wizard."""
    data = cq.get("data", "")
    action, _, key = data.partition(":")
    if action == "w":
        handle_wizard_button(key, cq)
        return
    if action == "m":      # "I posted it myself"
        reel = state.get("btn", {}).get(key)
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Noted")
        msg_id = (cq.get("message") or {}).get("message_id")
        if msg_id:
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg_id,
               reply_markup=json.dumps({"inline_keyboard": []}))
        if not reel:
            return
        sys.path.insert(0, str(ROOT))
        import publish
        from datetime import datetime
        folder = Path(store.ensure_folder(reel["folder"]))
        pf = folder / "posted.json"
        posted = json.loads(pf.read_text(encoding="utf-8")) if pf.exists() else {}
        if f"clip_{reel['clip']:02d}" not in posted:
            posted[f"clip_{reel['clip']:02d}"] = {"url": "posted by hand", "at": datetime.now().isoformat(timespec="seconds")}
            pf.write_text(json.dumps(posted, indent=2), encoding="utf-8")
            publish.record_in_ledger(folder, reel["clip"], "posted by hand")
        send(f"👍 Reel {reel['clip']} marked as posted - it won't be posted again.")
        return
    if action == "o":      # bot on/off menu
        handle_power(key, cq)
        return
    if action == "a":      # auto-post menu
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        a = ap_state()
        if key == "toggle":
            a["on"] = not a["on"]
            send(f"🤖 Auto-post is now {'ON' if a['on'] else 'OFF'}.")
        elif key == "clear":
            a["queue"] = []
            send("🗑 Auto-post queue emptied. The reels are still in this chat to post by hand.")
        save_state(state)
        store.persist("Auto-post settings")
        return
    if action in ("r", "f"):
        prog = state.get("progress", {}).get(key)
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        msg_id = (cq.get("message") or {}).get("message_id")
        if msg_id:
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg_id,
               reply_markup=json.dumps({"inline_keyboard": []}))
        if not prog:
            send("That stream is already finished.")
        elif action == "f":
            state["progress"].pop(key, None)
            save_state(state)
            send(f"🗑 Forgot \"{prog['title']}\". Sending its link again starts from the beginning.")
        elif job["proc"]:
            send(f"I'm busy ({job['what']}). Tap ▶️ Resume again when I'm done.")
        else:
            job.update(proc=True, what="starting", started=time.time(), line="", cancelled=False)
            start_thread(run_full_job, prog["url"], prog["per_hour"])
        return
    reel = state.get("btn", {}).get(key)
    msg = cq.get("message") or {}
    if not reel:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="That reel is too old - reply to it instead.")
        return
    if action == "p":
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        reel["folder"] = store.ensure_folder(reel["folder"])   # after a restart: rebuild from state/
        cap = suggested_caption(reel["folder"], reel["clip"]) or "(no caption)"
        camp = folder_campaign(reel["folder"])
        tags = " ".join(camp.get("required_hashtags", []))
        reminders = "".join(f"\n👀 {r}" for r in camp.get("reminders", []))
        send(f"🎯 {camp.get('name', 'no campaign')}\nPost this reel to Instagram with:\n\n{cap}\n\n{tags}\n"
             f"{reminders}\n\n"
             f"(To add hashtags or change the caption, tap No and reply to the reel instead.)",
             reply_to=msg.get("message_id"),
             markup={"inline_keyboard": [[{"text": "✅ Yes, post", "callback_data": f"y:{key}"},
                                          {"text": "❌ No", "callback_data": f"n:{key}"}]]})
    elif action == "y":
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Posting...")
        tg("editMessageReplyMarkup", chat_id=OWNER, message_id=msg.get("message_id"),
           reply_markup=json.dumps({"inline_keyboard": []}))
        start_thread(run_upload, reel["folder"], reel["clip"], "post", msg.get("message_id"))
    elif action == "n":
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Not posted")
        tg("editMessageText", chat_id=OWNER, message_id=msg.get("message_id"), text="Not posted.")
    else:
        tg("answerCallbackQuery", callback_query_id=cq["id"])


def main() -> None:
    if not TOKEN or not OWNER:
        raise SystemExit("Telegram not set up - run: python tg_setup.py --clipboard")
    me = tg("getMe")
    if not me:
        raise SystemExit("Telegram token not accepted - run tg_setup.py again")
    tg("deleteWebhook")
    setup_menu()
    log(f"bot @{me['username']} running - only user {OWNER} is answered. Ctrl+C to stop.")
    on_github = bool(os.environ.get("GITHUB_ACTIONS"))
    no_restart = ROOT / ".tmp" / "no_restart"      # tells the workflow not to start the next run
    if state.get("off"):
        if os.environ.get("FORCE_START") == "1" or not on_github:   # started by hand -> on again
            state["off"] = False
            save_state(state)
            store.persist("Bot turned on")
            send("🟢 The bot is ON again.", markup=KEYBOARD)
        else:                                                        # a scheduled restart while turned off
            log("bot is turned off - not starting (start it by hand: Actions -> Run workflow)")
            no_restart.touch()
            sys.exit(0)
    if on_github:   # a fresh GitHub computer every ~6 h: say so quietly, no buzz
        tg("sendMessage", chat_id=OWNER, text="🟢 Bot running on GitHub.", disable_notification="true",
           reply_markup=json.dumps(KEYBOARD))
    else:
        send("🟢 Bot is online. Paste a YouTube link, or use the buttons below.", markup=KEYBOARD)
    if state.pop("auto_resume", False) and unfinished():
        vid, prog = unfinished()[0]
        tg("sendMessage", chat_id=OWNER, disable_notification="true",
           text=f"▶️ Continuing \"{prog['title']}\" on the new GitHub run "
                f"({len(prog['done'])} of {len(prog['hours'])} hours done).")
        job.update(proc=True, what="starting", started=time.time(), line="", cancelled=False)
        start_thread(run_full_job, prog["url"], prog["per_hour"])
    else:
        offer_resume(only_if_any=True)   # a stream that was stopped half-way? offer to continue it
    threading.Thread(target=autopost_loop, daemon=True).start()
    start_thread(lambda: log(f"cleanup: removed {store.cleanup()} old reels"))

    def code_mtime() -> float:   # bot.py and the modules it loads (facecam, campaigns, campaign_wizard, ...)
        return max(p.stat().st_mtime for p in ROOT.glob("*.py"))
    started_mtime = code_mtime()
    started = time.time()
    max_min = float(os.environ.get("BOT_MAX_MINUTES", "0") or 0)   # GitHub: stop before the 6 h job limit
    last_persist = time.time()
    while True:
        idle = not job["proc"] and uploads["active"] == 0
        # code updated? restart (run_bot.bat starts it again) - but only when nothing is running
        if not on_github and code_mtime() != started_mtime and idle:
            log("code changed - restarting to load the new version")
            send("🔄 Updating to the new version...")
            sys.exit(0)
        # GitHub: hand over to the next run near the time limit (a half-done stream continues via Resume)
        if max_min and time.time() - started > max_min * 60:
            overdue = time.time() - started > (max_min + 20) * 60
            if idle or overdue:
                if not idle and job["proc"] not in (None, True):
                    job["cancelled"] = True
                    kill_tree(job["proc"])
                    time.sleep(5)
                if not idle or unfinished():
                    state["auto_resume"] = True       # the next run continues the stream by itself
                save_state(state)
                store.persist("Bot state (handing over to the next run)")
                log("time limit reached - exiting so the next GitHub run takes over")
                sys.exit(0)
        if on_github and time.time() - last_persist > 600:
            save_state(state)
            store.persist("Bot state")
            last_persist = time.time()
        try:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 50, "offset": state.get("offset", 0)},
                             timeout=65).json()
        except requests.RequestException as e:
            log(f"poll error: {e}")
            time.sleep(5)
            continue
        for u in r.get("result", []):
            state["offset"] = u["update_id"] + 1
            save_state(state)
            cq = u.get("callback_query")
            if cq:
                if cq.get("from", {}).get("id") == OWNER:
                    try:
                        handle_button(cq)
                    except Exception:
                        log(traceback.format_exc())
                else:
                    tg("answerCallbackQuery", callback_query_id=cq["id"])
                continue
            msg = u.get("message")
            if not msg:
                continue
            if msg.get("from", {}).get("id") != OWNER:
                log(f"ignored message from {msg.get('from', {}).get('id')}")
                continue
            try:
                handle(msg)
            except Exception:
                log(traceback.format_exc())
                send("❌ " + traceback.format_exc().splitlines()[-1])
        if shutdown["now"]:            # "⏹ Turn off completely" was confirmed
            save_state(state)
            store.persist("Bot turned off")
            no_restart.touch()
            log("turned off from Telegram")
            sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped")
