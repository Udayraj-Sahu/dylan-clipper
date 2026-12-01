"""
Where the bot keeps things so they survive restarts (GitHub runs start on a fresh computer every ~6 hours):

  state/                  small files, committed to the repo (bot memory, posting history, reel details)
  GitHub release "media"  the reel videos, as release files with a public link Instagram can fetch

On the laptop (no GitHub token) videos just stay in output/, and posting falls back to uploading the file.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
STATE_DIR = ROOT / "state"
REELS_META = STATE_DIR / "reels"
RELEASE = "media"
KEEP_DAYS = 4


def repo() -> str | None:
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    try:
        return json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("github_repo")
    except Exception:
        return None


def _gh(*args: str, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args, "-R", repo()], capture_output=True, text=True, timeout=timeout)


def enabled() -> bool:
    """Release storage needs the gh CLI with a token (always true on GitHub Actions)."""
    return bool(repo()) and shutil.which("gh") is not None


def asset_name(folder: str, clip: int) -> str:
    return f"{Path(folder).name}__clip_{clip:02d}.mp4"


def public_url(folder: str, clip: int) -> str:
    return f"https://github.com/{repo()}/releases/download/{RELEASE}/{asset_name(folder, clip)}"


def put_video(folder: str, clip: int) -> str | None:
    """Uploads the reel so it has a public link. Returns the link, or None if storage isn't available."""
    if not enabled():
        return None
    src = OUT / Path(folder).name / f"clip_{clip:02d}.mp4"
    if not src.exists():
        return None
    tmp = ROOT / ".tmp" / asset_name(folder, clip)
    tmp.parent.mkdir(exist_ok=True)
    shutil.copyfile(src, tmp)
    r = _gh("release", "upload", RELEASE, str(tmp), "--clobber")
    tmp.unlink(missing_ok=True)
    return public_url(folder, clip) if r.returncode == 0 else None


def delete_video(folder: str, clip: int) -> None:
    if enabled():
        _gh("release", "delete-asset", RELEASE, asset_name(folder, clip), "-y", timeout=120)


def save_meta(folder: str) -> None:
    """Keeps a batch's small files (manifest, stream info, captions) in state/ so it survives restarts."""
    src = OUT / Path(folder).name
    dst = REELS_META / src.name
    dst.mkdir(parents=True, exist_ok=True)
    for f in ["manifest.json", "source.json", "posted.json"] + [p.name for p in src.glob("clip_*.txt")]:
        if (src / f).exists():
            shutil.copyfile(src / f, dst / f)


def ensure_folder(folder: str, clip: int | None = None) -> str:
    """Path of a reel batch on this computer, rebuilt from state/ and the release if this is a new run."""
    name = Path(folder).name
    local = OUT / name
    if not (local / "manifest.json").exists() and (REELS_META / name).exists():
        local.mkdir(parents=True, exist_ok=True)
        for p in (REELS_META / name).iterdir():
            shutil.copyfile(p, local / p.name)
    if clip and not (local / f"clip_{clip:02d}.mp4").exists() and enabled():
        subprocess.run(["curl", "-sfL", "-o", str(local / f"clip_{clip:02d}.mp4"), public_url(name, clip)], timeout=600)
    return str(local)


def cleanup() -> int:
    """Deletes reel videos and details older than KEEP_DAYS. Returns how many were removed."""
    removed = 0
    cutoff = time.time() - KEEP_DAYS * 86400
    if REELS_META.exists():
        for d in REELS_META.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    if enabled():
        r = _gh("release", "view", RELEASE, "--json", "assets", timeout=120)
        if r.returncode == 0:
            from datetime import datetime
            for a in json.loads(r.stdout).get("assets", []):
                made = datetime.fromisoformat(a["createdAt"].replace("Z", "+00:00")).timestamp()
                if made < cutoff:
                    _gh("release", "delete-asset", RELEASE, a["name"], "-y", timeout=120)
                    removed += 1
    return removed


def persist(message: str = "Bot state") -> None:
    """On GitHub: commit state/ (memory, posting history, campaigns) so the next run continues from here."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=120)
    run("add", "state", "campaigns")
    if run("diff", "--cached", "--quiet").returncode == 0:
        return
    run("-c", "user.name=clip-bot", "-c", "user.email=clip-bot@users.noreply.github.com", "commit", "-m", message)
    for _ in range(3):
        if run("pull", "--rebase", "-X", "theirs").returncode == 0 and run("push").returncode == 0:
            return
        time.sleep(5)
