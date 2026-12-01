"""
Dylan Page GTA 6 marathon clipper.

  python clipper.py run <VOD url or local file> [--start 1:00:00 --end 3:00:00] [--top 15]
  python clipper.py calibrate <VOD url or local file> [--at 0:30:00]

Pipeline for a URL (never downloads the whole video):
  1. live chat (once per VOD, cached) + audio-only of the section  -> score every second
  2. pick the top moments
  3. download ONLY those 40 s pieces of video, cut straight from YouTube
  4. 9:16 facecam/gameplay layout + local Whisper subtitles + unique thumbnail + caption draft
  5. review.html.  Nothing is posted automatically: review every clip.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
WORK = ROOT / "work"
OUT = ROOT / "output"
# keep the Whisper model next to the script (C: is nearly full on this PC)
os.environ.setdefault("HF_HOME", str(ROOT / "models"))
# once the model is downloaded, don't ask Hugging Face again (no "unauthenticated requests" warning)
if any((ROOT / "models").glob("hub/models--Systran--faster-whisper-*")):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")

# A JS runtime lets yt-dlp solve YouTube's speed challenge; without one YouTube throttles to ~8 KB/s.
YDL_BASE = {"quiet": True, "no_warnings": True, "js_runtimes": {"deno": {}, "node": {}}}
# YouTube often blocks datacenter computers (GitHub) with "confirm you're not a bot": a cookies.txt from a
# spare, signed-in Google account gets past that. On GitHub it's written from the YT_COOKIES secret.
COOKIES = ROOT / "cookies.txt"


class ytdl:
    """yt_dlp.YoutubeDL with the YouTube cookies when needed. yt-dlp writes the cookie file back after every
    download, and many downloads run at once - so each one gets its own copy (a shared file got corrupted)."""

    def __init__(self, opts: dict, source: str = ""):
        self.opts, self.copy = dict(opts), None
        if COOKIES.exists() and re.search(r"youtu\.?be", source or ""):
            import uuid
            self.copy = ROOT / ".tmp" / f"cookies_{uuid.uuid4().hex}.txt"
            self.copy.parent.mkdir(exist_ok=True)
            shutil.copyfile(COOKIES, self.copy)
            self.opts["cookiefile"] = str(self.copy)

    def __enter__(self):
        import yt_dlp
        self.ydl = yt_dlp.YoutubeDL(self.opts).__enter__()
        return self.ydl

    def __exit__(self, *exc):
        try:
            return self.ydl.__exit__(*exc)
        finally:
            if self.copy:
                self.copy.unlink(missing_ok=True)
VIDEO_FMT = "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]/b"

HYPE = re.compile(
    r"\b(lol+|lmf?ao+|kekw|omegalul|lul|w+|clip( it)?|omg|wtf|no way|bro+|hahah+|💀|😂|🤣)\b",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- utils
def log(msg: str) -> None:
    print(f"[clipper] {msg}", flush=True)


def run(cmd: list[str], cwd: Path | None = None) -> None:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        sys.stderr.write(r.stderr[-3000:])
        raise SystemExit(f"command failed: {' '.join(cmd[:4])} ...")


def parse_time(t: str | None) -> float | None:
    if t is None:
        return None
    secs = 0.0
    for p in t.split(":"):
        secs = secs * 60 + float(p)
    return secs


def fmt_time(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def probe_duration(path: Path) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    return float(r.stdout.strip())


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- sources
def get_chat(source: str, info: dict, want: bool) -> Path | None:
    if not want:
        return None
    import yt_dlp

    vid, key = info["id"], info.get("extractor_key", "").lower()
    if key.startswith("youtube"):
        chat = WORK / f"{vid}.live_chat.json"
        if not chat.exists():
            log("downloading live chat (once per VOD - cached after this) ...")
            opts = {**YDL_BASE, "skip_download": True, "writesubtitles": True, "subtitleslangs": ["live_chat"],
                    "outtmpl": str(WORK / "%(id)s.%(ext)s")}
            try:
                with ytdl(opts, source) as ydl:
                    ydl.download([source])
            except Exception as e:  # chat replay can be disabled on a VOD
                log(f"live chat unavailable ({type(e).__name__})")
        return chat if chat.exists() else None
    if "twitch" in key:
        chat = WORK / f"{vid}.chat.json"
        cli = shutil.which("TwitchDownloaderCLI")
        if not chat.exists() and cli:
            log("downloading Twitch chat with TwitchDownloaderCLI ...")
            run([cli, "chatdownload", "--id", vid, "-o", str(chat)])
        if chat.exists():
            return chat
        log("no Twitch chat (install TwitchDownloaderCLI for chat-based scoring)")
    return None


PARALLEL = 16         # YouTube caps each connection at ~2x playback speed, so download pieces side by side
AUDIO_CHUNK = 120     # minimum seconds per audio piece (long VODs use bigger pieces, ~3 rounds of PARALLEL)


def _download_range(source: str, fmt: str, a: float, b: float, stem: Path) -> Path:
    import yt_dlp
    from yt_dlp.utils import download_range_func

    def finished() -> list[Path]:  # "stem.mp4" yes; "stem.f299.mp4" (merge temp) / ".part" no
        return [p for p in stem.parent.glob(stem.name + ".*")
                if p.name[len(stem.name):].count(".") == 1 and p.suffix not in (".part", ".ytdl")]

    done = finished()
    if done:
        return done[0]
    opts = {**YDL_BASE, "format": fmt, "outtmpl": str(stem) + ".%(ext)s", "merge_output_format": "mp4",
            "download_ranges": download_range_func(None, [(a, b)])}
    with ytdl(opts, source) as ydl:
        ydl.download([source])
    done = finished()
    if not done:
        raise SystemExit(f"download of {fmt_time(a)}-{fmt_time(b)} failed")
    return done[0]


def get_audio(source: str, vid: str, s: float, e: float) -> list[tuple[Path, float]]:
    """Low-bitrate audio of [s, e] in parallel pieces. Returns [(file, piece length)] in order."""
    from concurrent.futures import ThreadPoolExecutor

    # fewer, bigger pieces on long VODs: each piece costs a page fetch + JS challenge, so don't make hundreds
    chunk = max(AUDIO_CHUNK, int(-(-(e - s) // (PARALLEL * 3))))
    pieces = []
    t = s
    while t < e:
        pieces.append((t, min(t + chunk, e)))
        t += chunk
    log(f"downloading audio {fmt_time(s)}-{fmt_time(e)} for scoring ({len(pieces)} pieces, {PARALLEL} at a time) ...")
    fmt = "139/249/250/ba[ext=m4a]/ba"  # ~48 kbps is plenty for loudness
    with ThreadPoolExecutor(PARALLEL) as pool:
        files = list(pool.map(lambda r: _download_range(source, fmt, r[0], r[1],
                                                        WORK / f"{vid}_a{int(r[0])}-{int(r[1])}"), pieces))
    return [(f, b - a) for f, (a, b) in zip(files, pieces)]


def open_source(source: str, start: float | None, end: float | None, chat: bool, audio: str) -> dict:
    """Everything needed to score and cut. Times in moments are relative to `offset`."""
    WORK.mkdir(exist_ok=True)
    p = Path(source)
    if p.exists():
        c = next((x for x in [p.with_suffix(".chat.json"), p.with_suffix(".live_chat.json")] if x.exists()), None)
        d = probe_duration(p)
        return {"local": True, "path": p, "id": p.stem, "chat": c if chat else None, "offset": 0.0,
                "dur": d, "media": [(p, d)]}

    import yt_dlp

    with ytdl({**YDL_BASE, "format": VIDEO_FMT}, source) as ydl:
        info = ydl.extract_info(source, download=False)
    vid = info["id"]
    log(f"{info.get('title', vid)}  ({fmt_time(info.get('duration') or 0)})")
    s = start or 0.0
    e = end or float(info.get("duration") or 0)
    if e <= s:
        raise SystemExit("could not tell the VOD length - pass --start and --end")

    c = get_chat(source, info, chat)
    # audio: yes = always, no = never, auto = when a section is given (cheap) or there is no chat
    use_audio = audio == "yes" or (audio == "auto" and (start is not None or end is not None or c is None))
    if audio == "auto" and use_audio and start is None and end is None:
        log("no chat and no --start/--end: downloading the whole stream's audio, this can take a while")
    media = get_audio(source, vid, s, e) if use_audio else None
    return {"local": False, "info": info, "source": source, "id": vid, "chat": c, "offset": s, "dur": e - s,
            "media": media}


def write_source_info(outdir: Path, src: dict) -> None:
    """Facts about the stream, used by publish.py's campaign checks (channel, when it was live)."""
    sys.path.insert(0, str(ROOT))
    import campaigns
    info = src.get("info") or {}
    (outdir / "source.json").write_text(json.dumps({
        "id": src["id"], "url": src.get("source"), "title": info.get("title"),
        "channel": campaigns.channel_name(info), "channel_id": campaigns.channel_key(info),
        "live_start_ts": info.get("release_timestamp") or info.get("timestamp"),
        "live_status": info.get("live_status"), "local_file": src["local"],
        "campaign": src.get("campaign"),
    }, indent=2), encoding="utf-8")


def cut_from_url(source: str, start: float, length: float, out: Path) -> Path:
    """Downloads only [start, start+length] of the VOD via yt-dlp's section downloader."""
    return _download_range(source, VIDEO_FMT, start, start + length, out.with_suffix(""))


# --------------------------------------------------------------------------- scoring
def chat_signal(chat: Path, offset: float, n: int) -> np.ndarray:
    sig = np.zeros(n)

    def add(t: float, text: str) -> None:
        i = int(t - offset)
        if 0 <= i < n:
            sig[i] += 1.0 + (1.5 if HYPE.search(text or "") else 0.0)

    raw = chat.read_text(encoding="utf-8", errors="replace")
    if chat.name.endswith(".live_chat.json"):  # YouTube: JSON lines
        for line in raw.splitlines():
            try:
                act = json.loads(line)["replayChatItemAction"]
                t = int(act["videoOffsetTimeMsec"]) / 1000
                item = act["actions"][0].get("addChatItemAction", {}).get("item", {})
                runs = item.get("liveChatTextMessageRenderer", {}).get("message", {}).get("runs", [])
                text = "".join(r.get("text", "") or r.get("emoji", {}).get("shortcuts", [""])[0] for r in runs)
                add(t, text)
            except (KeyError, ValueError, IndexError, TypeError):
                continue
    else:  # TwitchDownloaderCLI JSON
        for c in json.loads(raw).get("comments", []):
            add(float(c.get("content_offset_seconds", -1)), c.get("message", {}).get("body", ""))
    log(f"chat: {int(sig.sum())} weighted messages in this section")
    return sig


def _loudness(media: Path, secs: int) -> np.ndarray:
    """Per-second loudness (dB) of one file, padded/trimmed to `secs`."""
    sr = 8000
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(media), "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        stdout=subprocess.PIPE,
    )
    out = []
    while True:
        buf = proc.stdout.read(sr * 2)
        if not buf:
            break
        x = np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768
        out.append(20 * np.log10(np.sqrt(np.mean(x * x)) + 1e-6))
    proc.wait()
    sig = np.full(secs, -60.0)
    sig[: min(secs, len(out))] = out[:secs]
    return sig


def audio_signal(media: list[tuple[Path, float]], n: int) -> np.ndarray:
    sig = np.concatenate([_loudness(p, int(round(d))) for p, d in media])
    return np.pad(sig, (0, max(0, n - len(sig))), constant_values=-60.0)[:n]


def smooth(x: np.ndarray, w: int) -> np.ndarray:
    if w <= 1 or len(x) < w:
        return x
    return np.convolve(x, np.ones(w) / w, mode="same")


def zscore(x: np.ndarray) -> np.ndarray:
    sd = x.std()
    return (x - x.mean()) / sd if sd > 1e-9 else np.zeros_like(x)


def find_moments(src: dict, cfg: dict, top: int) -> list[dict]:
    dur = src["dur"]
    n = int(dur)
    log(f"scoring {fmt_time(dur)} of footage ...")
    parts = []
    has_chat = False
    if src["chat"]:
        c = smooth(chat_signal(src["chat"], src["offset"], n), 8)
        has_chat = c.sum() > 0
        if has_chat:
            parts.append((0.65, zscore(c)))
    if src["media"]:
        a = audio_signal(src["media"], n)
        # loudness relative to the surrounding 2 minutes, so a loud game section isn't one long "moment"
        parts.append((0.35, zscore(smooth(a, 3) - smooth(a, 120))))
    if not parts:
        raise SystemExit("nothing to score: no chat and no audio")
    wsum = sum(w for w, _ in parts)
    score = sum(w * s for w, s in parts) / wsum

    L, pre = cfg["clip_seconds"], cfg["seconds_before_peak"]
    lag = cfg["chat_lag_seconds"] if has_chat else 0  # chat reacts a few seconds after the moment
    chosen: list[int] = []
    for i in np.argsort(score)[::-1]:
        if len(chosen) >= top or score[i] <= 0.5:
            break
        if all(abs(i - j) >= L for j in chosen):
            chosen.append(int(i))
    moments = []
    for i in sorted(chosen):
        peak = max(0, i - lag)
        start = max(0.0, min(peak - pre, dur - L))
        moments.append({"peak": float(peak), "start": float(start), "end": float(min(dur, start + L)),
                        "score": round(float(score[i]), 2)})
    return moments


# --------------------------------------------------------------------------- subtitles
_whisper = None


def transcribe(wav: Path, model_name: str) -> list[dict]:
    global _whisper
    import wave
    from faster_whisper import WhisperModel

    def load(device: str):
        return WhisperModel(model_name, device=device, compute_type="float16" if device == "cuda" else "int8")

    with wave.open(str(wav)) as w:  # 16 kHz mono s16 written by ffmpeg; skips faster-whisper's av decoder
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768

    if _whisper is None:
        # only try the graphics card if the computer has an NVIDIA one (GitHub's computers don't)
        if shutil.which("nvidia-smi"):
            try:
                _whisper = load("cuda")
                list(_whisper.transcribe(audio[:16000], language="en")[0])  # forces CUDA libs to load
            except Exception:
                _whisper = None
        if _whisper is None:
            _whisper = load("cpu")
    segs, _ = _whisper.transcribe(audio, language="en", word_timestamps=True, vad_filter=True)
    words = [{"start": w.start, "end": w.end, "word": w.word.strip()} for s in segs for w in (s.words or [])]
    return drop_repeats(words)


def drop_repeats(words: list[dict], max_run: int = 2) -> list[dict]:
    """Whisper sometimes 'hears' one word over and over in music/noise ("EXCEPT EXCEPT EXCEPT ...").
    Any run of the same word longer than max_run is removed entirely."""
    def norm(w: str) -> str:
        return re.sub(r"[^\w']", "", w.lower())

    out, i = [], 0
    while i < len(words):
        j = i
        while j + 1 < len(words) and norm(words[j + 1]["word"]) == norm(words[i]["word"]) != "":
            j += 1
        if j - i + 1 <= max_run:
            out.extend(words[i:j + 1])
        i = j + 1
    return out


def ass_time(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_ass(words: list[dict], path: Path, y: int, cfg: dict) -> None:
    st = cfg["subtitles"]
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= st["max_words"] or w["start"] - cur[-1]["end"] > 0.6):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Cap,{st['font']},{st['size']},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,"
        f"{st['outline']},2,5,60,60,0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for ch in chunks:
        text = " ".join(w["word"] for w in ch).replace("{", "(").replace("}", ")")
        if st["uppercase"]:
            text = text.upper()
        lines.append(f"Dialogue: 0,{ass_time(ch[0]['start'])},{ass_time(ch[-1]['end'] + 0.1)},Cap,,0,0,0,,"
                     f"{{\\pos(540,{y})}}{text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- render
def crop_expr(r: dict) -> str:
    return f"crop=iw*{r['w']}:ih*{r['h']}:iw*{r['x']}:ih*{r['y']}"


def cover(w: int, h: int) -> str:
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def _gray_frames(video: Path, start: float, length: float, n: int = 6, w: int = 480, h: int = 270) -> list:
    out = []
    for k in range(n):
        t = start + length * (k + 0.5) / n
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                              "-vf", f"scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                             capture_output=True).stdout
        if len(raw) == w * h:
            out.append(np.frombuffer(raw, np.uint8).reshape(h, w).astype(np.float32))
    return out


def has_facecam_box(img: np.ndarray, box: dict) -> bool:
    """The stream's facecam overlay has hard straight top/bottom edges at fixed spots; camera shots don't.
    Measured on this stream: overlay frames score 0.53-0.97, full-screen camera/IRL frames 0.05-0.18."""
    h, w = img.shape
    gy = np.abs(np.diff(img, axis=0))
    gx = np.abs(np.diff(img, axis=1))
    x0, x1 = int(box["x"] * w) + 4, min(int((box["x"] + box["w"]) * w) - 4, w - 2)
    y0, y1 = box["y"] * h, (box["y"] + box["h"]) * h
    ya, yb = int(y0) + 4, min(int(y1) - 4, h - 2)

    def hedge(y: float) -> float:
        rows = range(max(0, int(y) - 6), min(h - 2, int(y) + 7))
        return max((gy[r, x0:x1] > 18).mean() for r in rows)

    def vedge(x: float) -> float:
        cols = range(max(0, int(x) - 6), min(w - 2, int(x) + 7))
        return max((gx[ya:yb, c] > 18).mean() for c in cols)

    def inner(v: float, size: int) -> bool:   # a side lying on the screen edge has no border line
        return 0.01 * size < v < 0.99 * size

    if inner(y0, h) and inner(y1, h):        # boxed overlay (like Dylan's): its top and bottom lines
        return (hedge(y0) + hedge(y1)) / 2 >= 0.4
    # corner facecam (like Bendadon's): check only the sides that aren't on the screen edge
    scores = [hedge(y) for y in (y0, y1) if inner(y, h)] + \
             [vedge(x) for x in (box["x"] * w, (box["x"] + box["w"]) * w) if inner(x, w)]
    return bool(scores) and sum(scores) / len(scores) >= 0.4


def detect_layout(video: Path, start: float, length: float, cfg: dict) -> str:
    """'split' when the facecam box is on screen most of the clip, otherwise 'fit' (whole frame, nobody cropped)."""
    frames = _gray_frames(video, start, length)
    if not frames:
        return "split"
    votes = sum(has_facecam_box(f, cfg["facecam"]) for f in frames)
    return "split" if votes * 2 >= len(frames) else "fit"


def build_filter(cfg: dict, ass_name: str | None) -> tuple[str, int]:
    """Returns (filter_complex, subtitle y position)."""
    layout = cfg["layout"]
    if layout == "fit":
        # whole 16:9 frame across the width, over a blurred, darkened copy filling 9:16
        f = (f"[0:v]split=2[a][b];[a]{cover(1080, 1920)},boxblur=24:2,eq=brightness=-0.12[bg];"
             f"[b]scale=1080:-2,setsar=1[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
        y = 1450
    elif layout == "split":
        top = cfg["split_top_height"]
        f = (f"[0:v]split=2[a][b];[a]{crop_expr(cfg['facecam'])},{cover(1080, top)}[t];"
             f"[b]{crop_expr(cfg['gameplay'])},{cover(1080, 1920 - top)}[g];[t][g]vstack=2[v0]")
        y = top
    elif layout == "facecam":
        f = f"[0:v]{crop_expr(cfg['facecam'])},{cover(1080, 1920)}[v0]"
        y = 1400
    else:  # center
        f = f"[0:v]{cover(1080, 1920)}[v0]"
        y = 1400
    f += f";[v0]fps=30,ass={ass_name}[v]" if ass_name else ";[v0]fps=30[v]"
    return f, y


def render_clip(video: Path, m: dict, idx: int, outdir: Path, cfg: dict, subs: bool) -> dict:
    """m: start/end/peak are seconds inside `video`; src_start/src_end are VOD times for display."""
    name = f"clip_{idx:02d}"
    L = m["end"] - m["start"]
    tmp = outdir / f".{name}"
    tmp.mkdir(exist_ok=True)
    if cfg["layout"] == "auto":
        cfg = {**cfg, "layout": detect_layout(video, m["start"], L, cfg)}
        log(f"{name}: layout {cfg['layout']}")

    words: list[dict] = []
    ass_name = None
    _, sub_y = build_filter(cfg, None)
    if subs:
        wav = tmp / "a.wav"
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(m["start"]), "-t", str(L), "-i", str(video),
             "-vn", "-ac", "1", "-ar", "16000", str(wav)])
        words = transcribe(wav, cfg["whisper_model"])
        if words:
            write_ass(words, tmp / "subs.ass", sub_y, cfg)
            ass_name = "subs.ass"  # relative: ffmpeg runs in tmp, avoids Windows path escaping in filters

    fc, _ = build_filter(cfg, ass_name)
    mp4 = outdir / f"{name}.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(m["start"]), "-t", str(L), "-i", str(video.resolve()),
         "-filter_complex", fc, "-map", "[v]", "-map", "0:a?",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(mp4.resolve())], cwd=tmp)

    thumb = outdir / f"{name}.jpg"
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(max(0.0, m["peak"] - m["start"])), "-i", str(mp4),
         "-frames:v", "1", "-q:v", "2", str(thumb)])
    shutil.rmtree(tmp, ignore_errors=True)

    transcript = " ".join(w["word"] for w in words)
    caption = quote_caption(words, m["peak"] - m["start"], cfg)
    (outdir / f"{name}.txt").write_text(
        f"CAPTION (a line said in the clip - hashtags are added when posting):\n{caption}\n\n"
        f"SOURCE TIME: {fmt_time(m['src_start'])} - {fmt_time(m['src_end'])}  (score {m['score']})\n\n"
        f"TRANSCRIPT:\n{transcript}\n", encoding="utf-8")
    return {"name": name, "start": m["src_start"], "end": m["src_end"], "score": m["score"], "video": mp4.name,
            "thumb": thumb.name, "caption": caption, "transcript": transcript,
            "peak_in_clip": m["peak"] - m["start"],  # publish.py uses this as the Reel cover frame
            "layout": cfg["layout"]}


# --------------------------------------------------------------------------- captions (free, no AI)
REACTION = re.compile(r"\b(no way|oh my god|oh my gosh|bro|wait|what|let'?s go|insane|crazy|dude|hold on|why|how)\b", re.I)


def split_sentences(words: list[dict]) -> list[list[dict]]:
    out, cur = [], []
    for w in words:
        cur.append(w)
        if w["word"].endswith((".", "!", "?")) or len(cur) >= 12:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


WEAK_EDGE = {"the", "a", "an", "and", "of", "to", "but", "that", "like", "my", "we", "so", "or", "in", "on",
             "is", "it's", "for", "with", "be", "cuz", "uh", "um", "ah", "yeah"}


def _candidates(words: list[dict]) -> list[list[dict]]:
    """Whole short sentences, plus 3-7 word windows starting at reaction words (Whisper often leaves
    fast talk unpunctuated, so 'sentences' can be one long run-on)."""
    # real sentences only: they must start right after . ! ? (or at the very start)
    cands, cur, clean_start = [], [], True
    for w in words:
        cur.append(w)
        if w["word"].endswith((".", "!", "?")):
            if clean_start and 3 <= len(cur) <= 10:
                cands.append(cur)
            cur, clean_start = [], True
        elif len(cur) >= 12:
            cur, clean_start = [], False
    plain = [re.sub(r"[^\w']", "", w["word"].lower()) for w in words]
    for i in range(len(words)):
        two = " ".join(plain[i:i + 2])
        three = " ".join(plain[i:i + 3])
        if REACTION.fullmatch(plain[i]) or REACTION.fullmatch(two) or REACTION.fullmatch(three):
            for k in range(3, 8):
                if i + k <= len(words):
                    cands.append(words[i:i + k])
    return cands


def quote_caption(words: list[dict], peak: float | None, cfg: dict) -> str:
    """Caption = the best line actually said in the clip, in quotes, + a tag line. No AI, never invents.
    Prefers short complete-sounding lines with reaction words, said close to the peak moment."""
    tagline = cfg.get("caption_line", "Dylan Page's GTA 6 marathon")

    def score(s: list[dict]) -> float:
        text = " ".join(x["word"] for x in s)
        first = re.sub(r"[^\w']", "", s[0]["word"].lower())
        last = re.sub(r"[^\w']", "", s[-1]["word"].lower())
        n = len(s)
        fit = 2.0 if 4 <= n <= 8 else (1.2 if 3 <= n <= 10 else 0.0)
        react = 1.5 if REACTION.search(text) else 0.0
        ends = 1.0 if s[-1]["word"].endswith((".", "!", "?")) else 0.0
        bang = 0.6 if text.endswith("!") else 0.0
        weak = -1.2 * ((first in WEAK_EDGE) + (last in WEAK_EDGE))
        repeat = -1.5 if len(set(re.sub(r"[^\w']", "", x["word"].lower()) for x in s)) < n * 0.7 else 0.0
        near = 0.0
        if peak is not None and s[0].get("start") is not None:
            near = 2.0 / (1.0 + abs(s[0]["start"] - peak) / 6)
        return fit + react + ends + bang + weak + repeat + near

    cands = _candidates(words)
    if not cands:
        return tagline
    best = max(cands, key=score)
    if score(best) < 1.5:  # nothing quotable - don't force a bad fragment
        return tagline
    line = " ".join(x["word"] for x in best).strip(" ,;:-")
    line = line[0].upper() + line[1:]
    if line[-1] not in ".!?":
        line += "..."
    emoji = " 😂" if REACTION.search(line) or line.endswith("!") else ""
    return f"\"{line}\"{emoji}\n\n{tagline}"


def caption_from_transcript(transcript: str, cfg: dict) -> str:
    """Same picker for clips made before captions existed (no word timings)."""
    return quote_caption([{"word": w, "start": None} for w in transcript.split()], None, cfg)


def write_review(outdir: Path, clips: list[dict]) -> None:
    cards = "\n".join(
        f"""<div class=c><video src="{c['video']}" poster="{c['thumb']}" controls preload=none></video>
<b>{c['name']}</b> · {fmt_time(c['start'])}–{fmt_time(c['end'])} · score {c['score']}
<textarea>{html.escape(c['caption'])}</textarea><details><summary>transcript</summary>{html.escape(c['transcript'])}</details></div>"""
        for c in clips)
    checklist = ("Dylan is the main focus the whole clip · not misleading / out of context · caption accurate & English "
                 "· #DylanPage in caption · no added watermark · post from your own gaming/streamer account")
    (outdir / "review.html").write_text(f"""<!doctype html><meta charset=utf-8><title>Clip review</title>
<style>body{{font:14px system-ui;background:#111;color:#eee;margin:16px}}.g{{display:flex;flex-wrap:wrap;gap:16px}}
.c{{width:280px;display:flex;flex-direction:column;gap:6px}}video{{width:280px;aspect-ratio:9/16;background:#000}}
textarea{{height:70px;background:#222;color:#eee;border:1px solid #444}}.k{{background:#332;padding:8px;margin-bottom:12px}}</style>
<div class=k>Before posting each clip: {checklist}</div><div class=g>{cards}</div>""", encoding="utf-8")


# --------------------------------------------------------------------------- commands
def cmd_run(a: argparse.Namespace) -> None:
    sys.path.insert(0, str(ROOT))
    import campaigns
    cfg = load_config()
    src = open_source(a.source, parse_time(a.start), parse_time(a.end), chat=not a.no_chat, audio=a.audio)
    # campaign: named with --campaign, or matched from the stream's channel; its layout/length apply
    camp = campaigns.get(a.campaign) or campaigns.match_info(src.get("info") or {})
    src["campaign"] = camp["id"] if camp else None
    log(f"campaign: {camp['name'] if camp else 'none (no profile matches this channel)'}")
    cfg = campaigns.apply_to_config(cfg, camp)
    if a.layout:
        cfg["layout"] = a.layout
    if a.seconds:
        cfg["clip_seconds"] = a.seconds
        cfg["seconds_before_peak"] = round(a.seconds * 0.67)
    moments = find_moments(src, cfg, a.top)
    if not moments:
        raise SystemExit("no strong moments found - try a longer section")
    off = src["offset"]
    for i, m in enumerate(moments, 1):
        log(f"moment {i}: {fmt_time(m['start'] + off)} (score {m['score']})")
    if a.dry_run:
        return

    # one folder per run (with a timestamp), so re-running an hour never overwrites reels already sent
    stamp = time.strftime("%m%d-%H%M%S")
    outdir = OUT / (f"{src['id']}_{int(off)}_{stamp}" if not src["local"] else f"{src['id']}_{stamp}")
    outdir.mkdir(parents=True, exist_ok=True)
    write_source_info(outdir, src)

    pieces: list[Path] = []
    if not src["local"]:
        from concurrent.futures import ThreadPoolExecutor
        log(f"downloading {len(moments)} video pieces, {PARALLEL} at a time ...")
        with ThreadPoolExecutor(PARALLEL) as pool:
            pieces = list(pool.map(
                lambda m: cut_from_url(src["source"], m["start"] + off, m["end"] - m["start"],
                                       WORK / f"{src['id']}_{int(m['start'] + off)}_{int(m['end'] - m['start'])}.mp4"),
                moments))

    clips = []
    for i, m in enumerate(moments, 1):
        L = m["end"] - m["start"]
        s_abs = m["start"] + off
        if src["local"]:
            video, rel = src["path"], dict(m)
        else:
            video = pieces[i - 1]
            rel = {**m, "start": 0.0, "end": L, "peak": m["peak"] - m["start"]}
        rel.update(src_start=s_abs, src_end=s_abs + L)
        log(f"clip {i}/{len(moments)}: rendering ...")
        clips.append(render_clip(video, rel, i, outdir, cfg, subs=not a.no_subs))
    (outdir / "manifest.json").write_text(json.dumps(clips, indent=2), encoding="utf-8")
    write_review(outdir, clips)
    log(f"done -> {outdir / 'review.html'}")


def cmd_calibrate(a: argparse.Namespace) -> None:
    at = parse_time(a.at) or 0
    out = ROOT / "calibrate.png"
    p = Path(a.source)
    if p.exists():
        video, seek = p, at
    else:
        WORK.mkdir(exist_ok=True)
        video, seek = cut_from_url(a.source, at, 3, WORK / f"calib_{int(at)}.mp4"), 1
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(seek), "-i", str(video), "-frames:v", "1",
         "-vf", "drawgrid=w=iw/10:h=ih/10:t=2:c=yellow@0.8", str(out)])
    log(f"saved {out} - each yellow line is 0.1 of the width/height. Read the facecam box off it and put "
        f"x, y, w, h (as fractions) into config.json")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="make clips")
    r.add_argument("source", help="VOD URL (YouTube/Twitch) or local video file")
    r.add_argument("--start", help="only look in this part of the VOD, e.g. 2:00:00")
    r.add_argument("--end", help="e.g. 4:30:00")
    r.add_argument("--top", type=int, default=12, help="max clips (default 12)")
    r.add_argument("--seconds", type=int, help="clip length (default from the campaign / config.json)")
    r.add_argument("--campaign", help="campaign profile name in campaigns/ (default: matched by channel)")
    r.add_argument("--layout", choices=["auto", "split", "fit", "facecam", "center"], help="override config layout")
    r.add_argument("--audio", choices=["auto", "yes", "no"], default="auto",
                   help="use loudness for scoring (auto: yes when --start/--end given or no chat)")
    r.add_argument("--no-chat", action="store_true", help="don't use live chat for scoring")
    r.add_argument("--no-subs", action="store_true")
    r.add_argument("--dry-run", action="store_true", help="only list the moments")
    r.set_defaults(fn=cmd_run)
    c = sub.add_parser("calibrate", help="save a gridded frame to find the facecam box")
    c.add_argument("source")
    c.add_argument("--at", help="timestamp to grab, e.g. 0:10:00")
    c.set_defaults(fn=cmd_calibrate)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
