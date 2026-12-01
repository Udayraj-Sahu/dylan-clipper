"""
Campaign profiles: one JSON file per campaign in campaigns/. The bot picks the profile whose
channel_ids contain the link's YouTube channel. Each profile holds the rules publish.py checks
and the streamer's layout (facecam position) used when cutting reels.
"""
from __future__ import annotations

import json
from pathlib import Path

DIR = Path(__file__).resolve().parent / "campaigns"


def load_all() -> dict[str, dict]:
    out = {}
    for f in sorted(DIR.glob("*.json")):
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:  # a broken file shouldn't take the others down
            print(f"[campaigns] can't read {f.name}: {e}")
            continue
        c["id"] = f.stem
        out[f.stem] = c
    return out


def get(campaign_id: str | None) -> dict | None:
    return load_all().get(campaign_id) if campaign_id else None


def channel_key(info: dict) -> str | None:
    """One id per channel for both sites: YouTube's channel_id (UC...), or 'twitch:<login>' for Twitch."""
    if info.get("channel_id"):
        return info["channel_id"]
    login = info.get("uploader_id")
    site = (info.get("extractor_key") or info.get("extractor") or "").lower()
    if login and "twitch" in site:
        return f"twitch:{login.lower()}"
    return None


def channel_name(info: dict) -> str:
    return info.get("channel") or info.get("uploader") or info.get("uploader_id") or "unknown channel"


def match_info(info: dict) -> dict | None:
    return match_channel(channel_key(info))


def match_channel(channel_id: str | None) -> dict | None:
    if not channel_id:
        return None
    for c in load_all().values():
        if channel_id.lower() in [x.lower() for x in c.get("channel_ids", [])]:
            return c
    return None


def apply_to_config(cfg: dict, camp: dict | None) -> dict:
    """Campaign values override config.json (layout, clip length, caption line)."""
    if not camp:
        return cfg
    cfg = {**cfg}
    cfg.update(camp.get("layout", {}))
    for k in ("clip_seconds", "caption_line"):
        if k in camp:
            cfg[k] = camp[k]
    if "clip_seconds" in camp:
        cfg["seconds_before_peak"] = round(camp["clip_seconds"] * 0.67)
    return cfg


def summary(c: dict) -> str:
    when = c.get("footage_from", "any time")
    lines = [f"🎯 {c['name']}",
             f"   Channel: {c.get('channel_name', '?')}",
             f"   Footage from: {when}" + (f" to {c['footage_to']}" if c.get("footage_to") else ""),
             f"   Hashtags added: {' '.join(c.get('required_hashtags', [])) or '-'}",
             f"   Reel length: {c.get('clip_seconds', 40)} s"]
    for r in c.get("reminders", []):
        lines.append(f"   👀 {r}")
    return "\n".join(lines)
