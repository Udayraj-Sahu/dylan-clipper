"""
Telegram wizard that creates a new campaign profile (campaigns/<id>.json) step by step:
  1. a YouTube link from the streamer -> channel id + name
  2. a name for the campaign
  3. the campaign's rules text -> hashtags and start date are read out of it
  4. summary with buttons: Save / change hashtags / change start / change end / cancel

New campaigns start with layout "fit" (whole frame, nobody cropped). The facecam split layout needs the
streamer's facecam position, which is set later from a screenshot.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

DIR = Path(__file__).resolve().parent / "campaigns"
DEFAULT_TZ = "+05:30"   # India time, as chosen for the Dylan Page campaign

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})


def find_hashtags(text: str) -> list[str]:
    seen, out = set(), []
    for t in re.findall(r"#\w+", text):
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def parse_date(text: str) -> str | None:
    """'November 19, 2026' / 'Nov 19 2026' / '19 November 2026' / '2026-11-19' / '19/11/2026' -> '2026-11-19'."""
    t = text.lower()
    m = re.search(r"(20\d\d)-(\d{1,2})-(\d{1,2})", t)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.search(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)", t)
        if m and m.group(1) in MONTHS:
            mo, d, y = MONTHS[m.group(1)], int(m.group(2)), int(m.group(3))
        else:
            m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\.?,?\s+(20\d\d)", t)
            if m and m.group(2) in MONTHS:
                d, mo, y = int(m.group(1)), MONTHS[m.group(2)], int(m.group(3))
            else:
                m = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)", t)   # day/month/year (Indian style)
                if not m:
                    return None
                d, mo, y = map(int, m.groups())
    try:
        return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def start_date_from_rules(rules: str) -> str | None:
    """Prefer a date next to words like 'starting' / 'from'; otherwise the first date in the text."""
    for m in re.finditer(r"(start\w*|from|begin\w*|launch\w*)[^.\n]{0,40}", rules, re.I):
        d = parse_date(m.group(0))
        if d:
            return d
    return parse_date(rules)


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "campaign"
    base, n = s, 2
    while (DIR / f"{s}.json").exists():
        s = f"{base}-{n}"
        n += 1
    return s


def build_profile(d: dict) -> dict:
    streamer = d["channel_name"]
    return {
        "name": d["name"],
        "channel_ids": [d["channel_id"]],
        "channel_name": streamer,
        "footage_from": f"{d['start']}T00:00:00{DEFAULT_TZ}" if d.get("start") else None,
        "footage_to": f"{d['end']}T23:59:59{DEFAULT_TZ}" if d.get("end") else None,
        "required_hashtags": d.get("hashtags", []),
        "blocked_caption_words": [],
        "caption_line": f"{streamer} stream clip",
        "english_only": bool(re.search(r"english", d.get("rules", ""), re.I)) or True,
        "clip_seconds": 40,
        "layout": d.get("layout") or {"layout": "fit"},
        "reminders": [f"{streamer} is the main focus the whole clip", "Nothing misleading or out of context"],
        "rules_text": d.get("rules", ""),
        "created_from": "telegram wizard",
    }


def save(d: dict) -> Path:
    DIR.mkdir(exist_ok=True)
    path = DIR / f"{slug(d['name'])}.json"
    path.write_text(json.dumps(build_profile(d), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def summary(d: dict) -> str:
    return (f"New campaign:\n\n"
            f"🎯 Name: {d.get('name', '-')}\n"
            f"📺 Channel: {d.get('channel_name', '-')}\n"
            f"📅 Footage from: {d.get('start') or 'any date'} (India time)\n"
            f"📅 Footage until: {d.get('end') or 'no end date'}\n"
            f"#️⃣ Hashtags added to every post: {' '.join(d.get('hashtags', [])) or 'none'}\n"
            f"🎬 Reels: 40 s, {layout_text(d)}\n\n"
            f"Check it, then Save.")


def layout_text(d: dict) -> str:
    if d.get("detect") == "running":
        return "still looking for the facecam (about 1 min)..."
    lay = d.get("layout") or {}
    if lay.get("facecam"):
        return "facecam on top, gameplay below (see the preview)"
    return "whole frame (nobody cropped)"


SUMMARY_BUTTONS = {"inline_keyboard": [
    [{"text": "✅ Save", "callback_data": "w:save"}],
    [{"text": "#️⃣ Change hashtags", "callback_data": "w:tags"}, {"text": "📅 Change start", "callback_data": "w:start"}],
    [{"text": "📅 Set end date", "callback_data": "w:end"}, {"text": "❌ Cancel", "callback_data": "w:cancel"}],
]}
