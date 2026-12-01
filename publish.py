"""
Post one reel to Instagram (official Instagram Graph API, Reels resumable upload).
Caption and hashtags are given at upload time:

  python publish.py output\\akHGlswhaYI_10800 --clip 1 --caption "They crash-landed on a cruise ship" --tags "#GTA6 #Funny"
  ... add --dry-run to only check without posting

The campaign's required hashtags (e.g. #DylanPage) are added automatically, and its rules are checked first. A clip that was already posted is never
posted again (remembered in posted.json in the clip's folder).

Needs a .env file next to this script (see ig_setup.py):
  IG_USER_ID=...
  IG_ACCESS_TOKEN=...
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
import sys  # noqa: E402
sys.path.insert(0, str(ROOT))  # so campaigns.py is found however this script is started
for _s in (sys.stdout, sys.stderr):  # ✅/❌ in the check list must not crash a Windows console
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
API = "https://graph.facebook.com/v22.0"  # replaced in main() by graph.instagram.com for Instagram-Login tokens


def load_env() -> dict:
    env = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def campaign_for(folder: Path) -> dict | None:
    import campaigns
    try:
        src = json.loads((folder / "source.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return campaigns.get(src.get("campaign")) or campaigns.match_channel(src.get("channel_id"))


def build_caption(text: str, tags: str, required: list[str] | None = None) -> str:
    words = [t if t.startswith("#") else f"#{t}" for t in tags.replace(",", " ").split()]
    have = [w.lower() for w in words]
    for r in reversed(required or []):   # the campaign's required hashtags always go first
        if r.lower() not in have:
            words.insert(0, r)
    seen, uniq = set(), []
    for w in words:
        if w.lower() not in seen:
            seen.add(w.lower())
            uniq.append(w)
    return f"{text.strip()}\n\n{' '.join(uniq)}".strip()


def check_video(mp4: Path) -> tuple[float, list[str]]:
    if not mp4.exists():
        return 0, [f"{mp4.name} not found"]
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "json", str(mp4)],
                       capture_output=True, text=True)
    info = json.loads(r.stdout or "{}")
    st = (info.get("streams") or [{}])[0]
    dur = float(info.get("format", {}).get("duration", 0))
    problems = []
    if (st.get("width"), st.get("height")) != (1080, 1920):
        problems.append(f"not 9:16 1080x1920 ({st.get('width')}x{st.get('height')})")
    if not 3 <= dur <= 900:
        problems.append(f"length {dur:.0f}s outside Instagram's 3s-15min")
    return dur, problems


LEDGER = ROOT / "state" / "posted_all.json"   # every post, across all batches - stops re-posting a moment


def load_ledger() -> list:
    try:
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    except Exception:
        return []


def campaign_checks(folder: Path, n: int, caption: str) -> tuple[list[str], list[str]]:
    """The campaign rules that code can check. Returns (passed, failed) as readable lines."""
    ok, bad = [], []
    src = {}
    try:
        src = json.loads((folder / "source.json").read_text(encoding="utf-8"))
    except Exception:
        bad.append("Stream info missing - can't confirm which stream this footage is from")
    cfg = campaign_for(folder) or {}
    if cfg:
        ok.append(f"Campaign: {cfg['name']}")
    elif src:
        bad.append(f"No campaign profile for '{src.get('channel')}' - send the campaign's rules to add one")
    clip = {}
    try:
        clip = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))[n - 1]
    except Exception:
        bad.append("Clip details missing")

    # campaign footage: right channel, recorded inside the campaign's dates
    if src and cfg:
        if src.get("channel_id") in cfg.get("channel_ids", []):
            ok.append(f"Footage from {src.get('channel')}'s channel")
        else:
            bad.append(f"Footage is from '{src.get('channel')}', not {cfg.get('channel_name')}'s channel")
        start_ts = src.get("live_start_ts")
        if start_ts and clip and (cfg.get("footage_from") or cfg.get("footage_to")):
            recorded = datetime.fromtimestamp(start_ts + clip.get("start", 0), tz=timezone.utc)
            lo = datetime.fromisoformat(cfg["footage_from"]) if cfg.get("footage_from") else None
            hi = datetime.fromisoformat(cfg["footage_to"]) if cfg.get("footage_to") else None
            tz = (lo or hi).tzinfo
            when = recorded.astimezone(tz).strftime("%b %d %H:%M")
            if lo and recorded < lo:
                bad.append(f"Recorded {when}, before the campaign start {lo.strftime('%b %d %H:%M')} "
                           f"('footage_from' in campaigns/{cfg['id']}.json)")
            elif hi and recorded > hi:
                bad.append(f"Recorded {when}, after the campaign end {hi.strftime('%b %d %H:%M')}")
            else:
                ok.append(f"Footage recorded {when}, inside the campaign dates")
        elif not start_ts:
            bad.append("Can't tell when this footage was recorded")

    # required hashtags
    for tag in cfg.get("required_hashtags", []):
        (ok if tag.lower() in caption.lower() else bad).append(f"{tag} in caption")

    # rule 7: no false claims we can spot - another game's name
    low = caption.lower()
    hits = [w for w in cfg.get("blocked_caption_words", []) if re.search(rf"(?<![\w]){re.escape(w)}(?![\w])", low)]
    if hits:
        bad.append(f"Caption mentions '{hits[0]}' - not allowed for {cfg.get('name', 'this campaign')}")
    elif cfg.get("blocked_caption_words"):
        ok.append("No blocked words in caption")

    # English caption (emoji, numbers and hashtags are fine)
    if cfg.get("english_only", True):
        letters = [ch for ch in re.sub(r"#\S+", "", caption) if ch.isalpha()]
        foreign = [ch for ch in letters if ord(ch) > 0x24F]
        if letters and len(foreign) / len(letters) > 0.1:
            bad.append("Caption doesn't look like English")
        else:
            ok.append("English caption")

    # rule 9: never post the same moment twice (same thumbnail / clip)
    vid = src.get("id") or folder.name.rsplit("_", 1)[0]
    if clip:
        dup = next((p for p in load_ledger() if p.get("video_id") == vid
                    and abs(p.get("start", -999) - clip.get("start", 0)) < 20), None)
        if dup:
            bad.append(f"This moment was already posted: {dup.get('url')}")
        else:
            ok.append("Not posted before (unique clip and thumbnail)")
    return ok, bad


def thumb_offset_ms(folder: Path, n: int) -> int:
    """Cover frame = the clip's peak moment, so every reel gets a different cover."""
    try:
        m = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))[n - 1]
        return int(max(0.0, m.get("peak_in_clip", 10)) * 1000)
    except Exception:
        return 10_000


def api(method: str, path: str, token: str, **params) -> dict:
    r = requests.request(method, f"{API}/{path}", params={**params, "access_token": token}, timeout=60)
    data = r.json()
    if "error" in data:
        raise SystemExit(f"Instagram API error: {data['error'].get('message')}")
    return data


def post_reel(mp4: Path, caption: str, thumb_ms: int, env: dict, video_url: str | None = None) -> str:
    """With video_url Instagram fetches the reel from that public link (reliable - what abapcodevault uses);
    without it the file is uploaded directly (Instagram has been refusing those for this account)."""
    uid, token = env["IG_USER_ID"], env["IG_ACCESS_TOKEN"]
    if video_url:
        c = api("POST", f"{uid}/media", token, media_type="REELS", video_url=video_url,
                caption=caption, share_to_feed="true", thumb_offset=str(thumb_ms))
        cid = c["id"]
    else:
        # 1. create a resumable REELS container
        c = api("POST", f"{uid}/media", token, media_type="REELS", upload_type="resumable",
                caption=caption, share_to_feed="true", thumb_offset=str(thumb_ms))
        cid, uri = c["id"], c["uri"]
        # 2. upload the file bytes
        data = mp4.read_bytes()
        r = requests.post(uri, data=data, timeout=600, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))})
        if r.status_code != 200:
            raise SystemExit(f"upload failed: {r.status_code} {r.text[:300]}")
    # 3. wait for Instagram to process the video
    for _ in range(60):
        s = api("GET", cid, token, fields="status_code,status")
        if s.get("status_code") == "FINISHED":
            break
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise SystemExit(f"Instagram could not process the video: {s.get('status')}")
        time.sleep(10)
    else:
        raise SystemExit("Instagram is still processing after 10 minutes - try again later")
    # 4. publish
    media_id = api("POST", f"{uid}/media_publish", token, creation_id=cid)["id"]
    return api("GET", media_id, token, fields="permalink").get("permalink", media_id)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", help="an output folder, e.g. output\\akHGlswhaYI_10800")
    p.add_argument("--clip", type=int, required=True, help="clip number, e.g. 1 for clip_01")
    p.add_argument("--caption", required=True, help="what happens in the reel, in English")
    p.add_argument("--tags", default="", help='hashtags, e.g. "#GTA6 #Funny"')
    p.add_argument("--dry-run", action="store_true", help="only check, don't post")
    a = p.parse_args()

    folder = Path(a.folder)
    if not folder.is_absolute():
        folder = ROOT / folder
    key = f"clip_{a.clip:02d}"
    mp4 = folder / f"{key}.mp4"
    posted_file = folder / "posted.json"
    posted = json.loads(posted_file.read_text(encoding="utf-8")) if posted_file.exists() else {}
    if key in posted:
        raise SystemExit(f"{key} was already posted -> {posted[key]['url']}")

    camp = campaign_for(folder) or {}
    caption = build_caption(a.caption, a.tags, camp.get("required_hashtags", []))
    dur, problems = check_video(mp4)
    ok: list[str] = []
    if len(caption) > 2200:
        problems.append("caption longer than Instagram's 2200 characters")
    print(f"{key} ({dur:.0f}s)\n--- caption ---\n{caption}\n---------------")
    if caption.count("#") > 5:
        print("note: Instagram may limit posts to 5 hashtags - if the post is refused, use fewer")
    if not problems:
        ok.append("9:16 vertical, length OK")
    passed, failed = campaign_checks(folder, a.clip, caption)
    print("CAMPAIGN CHECK:")
    for line in ok + passed:
        print(f"  ✅ {line}")
    for line in problems + failed:
        print(f"  ❌ {line}")
    for r in camp.get("reminders", []):
        print(f"  👀 Your check: {r}")
    if problems or failed:
        raise SystemExit("NOT POSTED - fix the ❌ above")
    if a.dry_run:
        print("dry run: checks passed, nothing posted")
        return

    env = load_env()
    if not (env.get("IG_USER_ID") and env.get("IG_ACCESS_TOKEN")):
        raise SystemExit("no .env with IG_USER_ID / IG_ACCESS_TOKEN - run ig_setup.py first")
    if env.get("IG_API") == "instagram":
        global API
        API = "https://graph.instagram.com/v22.0"
    print("uploading ...")
    import store
    thumb = thumb_offset_ms(folder, a.clip)
    link = store.put_video(str(folder), a.clip)      # public link via the GitHub release (None on a laptop)
    try:
        url = post_reel(mp4, caption, thumb, env, video_url=link) if link else post_reel(mp4, caption, thumb, env)
    except SystemExit as e:
        if not link:
            raise
        print(f"posting by link failed ({e}) - trying a direct upload")
        url = post_reel(mp4, caption, thumb, env)
    posted[key] = {"url": url, "at": datetime.now().isoformat(timespec="seconds"), "caption": caption}
    posted_file.write_text(json.dumps(posted, indent=2), encoding="utf-8")
    record_in_ledger(folder, a.clip, url)
    store.save_meta(str(folder))
    if link:
        store.delete_video(str(folder), a.clip)       # posted - the public copy isn't needed any more
    print(f"posted -> {url}")


def record_in_ledger(folder: Path, n: int, url: str) -> None:
    try:
        clip = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))[n - 1]
        vid = json.loads((folder / "source.json").read_text(encoding="utf-8")).get("id")
    except Exception:
        clip, vid = {}, folder.name.rsplit("_", 1)[0]
    led = load_ledger()
    led.append({"video_id": vid, "start": clip.get("start"), "end": clip.get("end"), "url": url,
                "folder": folder.name, "clip": n, "at": datetime.now().isoformat(timespec="seconds")})
    LEDGER.parent.mkdir(exist_ok=True)
    LEDGER.write_text(json.dumps(led, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
