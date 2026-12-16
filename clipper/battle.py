#!/usr/bin/env python3
"""String-battle reel generator for clip.pingpro.

Coloured balls bounce inside a ring. Each ball is tied to the wall by a fan of
strings. Crossing an enemy string cuts it, every wall bounce ties a new string,
and a ball with no strings left is knocked out. Last ball standing wins.

    python clipper/battle.py --seed 123 --out queue/x      -> reel.mp4, cover.jpg, meta.json
"""
import argparse
import json
import math
import os
import random
import subprocess
import wave

import cairocffi as cairo
import numpy as np

W, H = 1080, 1920
FPS = 30
SUB = 4                      # physics steps per frame
CX, CY, R = W / 2, 930.0, 470.0
BALL_R = 17.0
SR = 44100

THEMES = [
    # name, bg top, bg bottom, arena, ring
    ("navy",   (0.10, 0.17, 0.27), (0.04, 0.07, 0.12), (0.035, 0.06, 0.10), (0.93, 0.83, 0.58)),
    ("plum",   (0.18, 0.09, 0.24), (0.06, 0.03, 0.09), (0.05, 0.025, 0.08), (0.95, 0.72, 0.85)),
    ("forest", (0.06, 0.18, 0.15), (0.02, 0.06, 0.05), (0.02, 0.05, 0.045), (0.78, 0.95, 0.80)),
    ("ink",    (0.12, 0.12, 0.14), (0.03, 0.03, 0.04), (0.02, 0.02, 0.025), (0.92, 0.92, 0.95)),
    ("ember",  (0.24, 0.10, 0.07), (0.07, 0.03, 0.02), (0.06, 0.025, 0.02), (1.00, 0.78, 0.50)),
]
COLORS = [
    ("GOLD",   (0.96, 0.76, 0.35)), ("PURPLE", (0.72, 0.48, 0.95)),
    ("GREEN",  (0.36, 0.86, 0.62)), ("BLUE",   (0.45, 0.72, 0.98)),
    ("WHITE",  (0.92, 0.90, 0.86)), ("RED",    (0.95, 0.30, 0.36)),
]
HOOKS = [
    "Which color survives?", "Pick a color before it ends", "Only one keeps its strings",
    "Who wins this one?", "Lock in your color", "Last one standing wins",
]
# C major pentatonic across a few octaves: pleasant whatever the order
SCALE = [261.63, 293.66, 329.63, 392.00, 440.00, 523.25, 587.33, 659.25, 783.99, 880.00, 1046.5]


# ---------------------------------------------------------------- simulation
class Ball:
    def __init__(self, i, name, rgb, pos, vel, anchors):
        self.i, self.name, self.rgb = i, name, rgb
        self.p = np.array(pos, float)
        self.v = np.array(vel, float)
        self.anchors = list(anchors)       # wall angles (radians) of this ball's strings
        self.alive = True
        self.out_t = None


def seg_dist(p, a, b):
    """Distance from point p to each segment a[i]-b (b is one point, a is Nx2)."""
    ab = b - a
    ap = p - a
    t = np.clip((ap * ab).sum(1) / np.maximum((ab * ab).sum(1), 1e-9), 0, 1)
    d = a + ab * t[:, None] - p
    return np.sqrt((d * d).sum(1)), t


def simulate(seed, n_balls, fan, speed, max_s=110.0, record=True):
    rng = random.Random(seed)
    cols = rng.sample(COLORS, n_balls)
    base = rng.uniform(0, 2 * math.pi)
    balls = []
    span = 2 * math.pi / n_balls
    for k, (name, rgb) in enumerate(cols):
        ang = base + k * span
        pos = (CX + math.cos(ang) * R * 0.38, CY + math.sin(ang) * R * 0.38)
        th = rng.uniform(0, 2 * math.pi)
        vel = (math.cos(th) * speed, math.sin(th) * speed)
        anchors = [ang - span * 0.42 + span * 0.84 * j / (fan - 1) for j in range(fan)]
        balls.append(Ball(k, name, rgb, pos, vel, anchors))
    dt = 1.0 / (FPS * SUB)
    frames, events = [], []      # events: (t, kind, ball index, extra)
    t, f = 0.0, 0
    cooldown = {}
    winner_t = None
    while True:
        boost = 1.0 + max(0.0, t - 55.0) * 0.012          # slowly speeds up late games
        cut_this_frame = {k for k, v in cooldown.items() if v > f}   # ~8 cuts/s per attacker/victim pair
        for _ in range(SUB):
            live = [b for b in balls if b.alive]
            for b in live:
                b.p += b.v * dt * boost
                d = b.p - (CX, CY)
                dist = math.hypot(*d)
                if dist > R - BALL_R:                       # wall bounce -> new string
                    n = d / dist
                    b.v -= 2 * (b.v @ n) * n
                    b.p = np.array((CX, CY)) + n * (R - BALL_R - 0.5)
                    b.anchors.append(math.atan2(n[1], n[0]))
                    events.append((t, "bounce", b.i, len(b.anchors)))
            for x in range(len(live)):                       # ball-ball collisions
                for y in range(x + 1, len(live)):
                    a, c = live[x], live[y]
                    d = c.p - a.p
                    dist = math.hypot(*d)
                    if 0 < dist < 2 * BALL_R:
                        n = d / dist
                        rel = (a.v - c.v) @ n
                        if rel > 0:
                            a.v -= rel * n
                            c.v += rel * n
                            events.append((t, "clack", a.i, c.i))
                        ov = 2 * BALL_R - dist
                        a.p -= n * ov / 2
                        c.p += n * ov / 2
            for b in live:                                   # cutting enemy strings
                for o in live:
                    if o is b or not o.anchors or (b.i, o.i) in cut_this_frame:
                        continue
                    ang = np.array(o.anchors)
                    a = np.stack([CX + np.cos(ang) * R, CY + np.sin(ang) * R], 1)
                    d, tt = seg_dist(b.p, a, o.p)
                    hit = (d < BALL_R * 0.9) & (tt < 0.93)
                    if hit.any():
                        j = int(np.argmin(np.where(hit, d, 1e9)))
                        o.anchors.pop(j)
                        cut_this_frame.add((b.i, o.i))
                        cooldown[(b.i, o.i)] = f + 4
                        events.append((t, "cut", b.i, 1))
                        if not o.anchors and o.alive:
                            o.alive, o.out_t = False, t
                            events.append((t, "out", o.i, b.i))
            t += dt
        if record:
            frames.append([(b.p.copy(), list(b.anchors), b.alive) for b in balls])
        f += 1
        alive = [b for b in balls if b.alive]
        if len(alive) == 1 and winner_t is None:
            winner_t = t
        if winner_t is not None and t > winner_t + 3.5:
            break
        if t > max_s:
            return None
    return {"balls": balls, "frames": frames, "events": events,
            "winner": alive[0], "winner_t": winner_t, "duration": t}


def find_game(seed, lo=40.0, hi=95.0):
    """Try seeds from `seed` until a game ends in a watchable time."""
    rng = random.Random(seed)
    for k in range(400):
        s = seed * 1000 + k
        n = rng.choice([3, 4, 4, 5, 5, 6, 6, 6])
        fan = rng.choice([40, 55, 70])
        speed = rng.uniform(430, 560)
        g = simulate(s, n, fan, speed, max_s=hi + 4, record=False)
        if not g or not lo <= g["winner_t"] <= hi:
            continue
        outs = [e[0] for e in g["events"] if e[1] == "out"]
        gaps = np.diff([0.0] + outs)
        # watchable: nobody dies in the first 8 s, no endless duel, knock-outs spread out
        if outs[0] >= 8 and gaps.max() <= 30 and (len(outs) < 3 or gaps[1:-1].max(initial=0) >= 2):
            return simulate(s, n, fan, speed, max_s=hi + 4), dict(sim_seed=s, n=n, fan=fan, speed=speed)
    raise RuntimeError("no game found")


# ---------------------------------------------------------------- rendering
def font(ctx, size, bold=True):
    ctx.select_font_face("Inter", cairo.FONT_SLANT_NORMAL,
                         cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    ctx.set_font_size(size)


def centered(ctx, txt, x, y):
    xb, _, w, _, _, _ = ctx.text_extents(txt)
    ctx.move_to(x - w / 2 - xb, y)
    ctx.show_text(txt)


def make_background(theme, handle):
    _, top, bot, arena, ring = theme
    s = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
    c = cairo.Context(s)
    g = cairo.LinearGradient(0, 0, 0, H)
    g.add_color_stop_rgb(0, *top)
    g.add_color_stop_rgb(1, *bot)
    c.set_source(g)
    c.paint()
    for k in range(14, 0, -1):                                # soft glow around the ring
        c.arc(CX, CY, R + k * 2.2, 0, 2 * math.pi)
        c.set_source_rgba(*ring, 0.012 * (15 - k) / 3)
        c.fill()
    rg = cairo.RadialGradient(CX, CY - R * 0.3, R * 0.1, CX, CY, R)
    rg.add_color_stop_rgb(0, *[min(1, v * 1.5) for v in arena])
    rg.add_color_stop_rgb(1, *arena)
    c.arc(CX, CY, R, 0, 2 * math.pi)
    c.set_source(rg)
    c.fill()
    c.set_source_rgba(1, 1, 1, 0.10)
    font(c, 26, False)
    centered(c, handle, CX, CY + 9)
    return s


def draw_ball(c, x, y, rgb, r=BALL_R, alpha=1.0):
    g = cairo.RadialGradient(x - r * 0.35, y - r * 0.4, r * 0.1, x, y, r)
    g.add_color_stop_rgba(0, *[min(1, v + 0.45) for v in rgb], alpha)
    g.add_color_stop_rgba(0.55, *rgb, alpha)
    g.add_color_stop_rgba(1, *[v * 0.55 for v in rgb], alpha)
    c.arc(x, y, r, 0, 2 * math.pi)
    c.set_source(g)
    c.fill()


def render(game, theme, hook, handle, out_mp4, cover_jpg):
    bg = make_background(theme, handle)
    ring = theme[4]
    balls = game["balls"]
    n_frames = len(game["frames"])
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
    c = cairo.Context(surf)
    c.set_line_cap(cairo.LINE_CAP_ROUND)
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{W}x{H}",
         "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", out_mp4 + ".video.mp4"], stdin=subprocess.PIPE)
    winner = game["winner"]
    out_frame = {b.i: int(b.out_t * FPS) for b in balls if b.out_t is not None}
    win_f = int(game["winner_t"] * FPS)
    for f, state in enumerate(game["frames"]):
        c.set_source_surface(bg)
        c.paint()
        # strings
        c.set_line_width(1.6)
        for (p, anchors, alive), b in zip(state, balls):
            if not anchors:
                continue
            c.set_source_rgba(*b.rgb, 0.85)
            for a in anchors:
                c.move_to(CX + math.cos(a) * R, CY + math.sin(a) * R)
                c.line_to(p[0], p[1])
            c.stroke()
        # ring
        c.arc(CX, CY, R, 0, 2 * math.pi)
        c.set_line_width(4)
        c.set_source_rgb(*ring)
        c.stroke()
        # balls (knocked-out balls pop and fade over 0.4 s)
        for (p, anchors, alive), b in zip(state, balls):
            if alive:
                pulse = 1.0
                if b is winner and f >= win_f:
                    pulse = 1 + 0.25 * abs(math.sin((f - win_f) / FPS * 5))
                draw_ball(c, p[0], p[1], b.rgb, BALL_R * pulse)
            elif f - out_frame[b.i] < 12:
                k = (f - out_frame[b.i]) / 12
                draw_ball(c, p[0], p[1], b.rgb, BALL_R * (1 + 1.6 * k), 1 - k)
        # hook text
        c.set_source_rgb(1, 1, 1)
        font(c, 64)
        centered(c, hook, CX, 250)
        # scoreboard: one chip per colour with its string count
        n = len(balls)
        gap = min(150, (W - 120) / n)
        x0 = CX - gap * (n - 1) / 2
        for k, ((p, anchors, alive), b) in enumerate(zip(state, balls)):
            x, y = x0 + k * gap, 1530
            a = 1.0 if alive else 0.25
            draw_ball(c, x, y, b.rgb, 22, a)
            c.set_source_rgba(1, 1, 1, a)
            font(c, 34)
            centered(c, str(len(anchors)), x, y + 66)
        # winner banner
        if f >= win_f:
            k = min(1, (f - win_f) / 10)
            c.set_source_rgba(*winner.rgb, k)
            font(c, 96)
            centered(c, f"{winner.name} WINS", CX, 1760)
        ff.stdin.write(bytes(surf.get_data()))
        if f == min(n_frames - 1, int(1.2 * FPS)):
            surf.write_to_png(cover_jpg + ".png")
    ff.stdin.close()
    ff.wait()


# ---------------------------------------------------------------- sound
def synth(game, out_wav):
    dur = len(game["frames"]) / FPS + 0.5
    buf = np.zeros(int(dur * SR), np.float32)
    rng = random.Random(7)

    def add(t, freq, length, vol, harm=(1, 0.5, 0.25), decay=6.0):
        i = int(t * SR)
        n = min(int(length * SR), len(buf) - i)
        if n <= 0:
            return
        tt = np.arange(n) / SR
        w = sum(h * np.sin(2 * np.pi * freq * (j + 1) * tt) for j, h in enumerate(harm))
        env = np.exp(-tt * decay) * np.minimum(1, tt * 400)
        buf[i:i + n] += (w * env * vol).astype(np.float32)

    note = {}
    last_cut = -1
    for t, kind, a, extra in game["events"]:
        if kind == "bounce":
            idx = note.get(a, a * 2) % len(SCALE)
            note[a] = idx + rng.choice([1, 2, -1, 3])
            add(t, SCALE[idx], 0.9, 0.16, decay=5.0)
        elif kind == "cut" and t - last_cut > 0.03:
            last_cut = t
            add(t, 2400 + rng.uniform(-200, 200), 0.08, 0.05, harm=(1,), decay=60)
        elif kind == "clack":
            add(t, 180, 0.15, 0.12, harm=(1, 0.3), decay=30)
        elif kind == "out":
            add(t, 98, 1.2, 0.35, harm=(1, 0.6, 0.3, 0.15), decay=3.0)
            add(t, 196, 0.6, 0.15, decay=6)
    wt = game["winner_t"]
    for k, fr in enumerate([523.25, 659.25, 783.99, 1046.5]):     # win arpeggio
        add(wt + 0.12 * k, fr, 1.6, 0.18, decay=2.5)
    peak = np.abs(buf).max() or 1
    buf = np.tanh(buf / peak * 1.4) * 0.85
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((buf * 32767).astype(np.int16).tobytes())


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--handle", default=os.environ.get("CLIPPER_HANDLE", "clip.pingpro"))
    ap.add_argument("--seconds", type=float, default=0, help="cut the reel short (for tests)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rng = random.Random(a.seed)
    theme = rng.choice(THEMES)
    hook = rng.choice(HOOKS)
    game, params = find_game(a.seed)
    if a.seconds:
        game["frames"] = game["frames"][: int(a.seconds * FPS)]
    mp4 = os.path.join(a.out, "reel.mp4")
    cover = os.path.join(a.out, "cover.jpg")
    render(game, theme, hook, a.handle, mp4, cover)
    synth(game, mp4 + ".wav")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", mp4 + ".video.mp4", "-i", mp4 + ".wav",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
                    "-movflags", "+faststart", mp4], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", cover + ".png", "-q:v", "3", cover], check=True)
    for x in (mp4 + ".video.mp4", mp4 + ".wav", cover + ".png"):
        os.remove(x)
    meta = dict(params, theme=theme[0], hook=hook, winner=game["winner"].name,
                colors=[b.name for b in game["balls"]], seconds=round(len(game["frames"]) / FPS, 1))
    json.dump(meta, open(os.path.join(a.out, "meta.json"), "w"), indent=2)
    print(json.dumps(meta))


if __name__ == "__main__":
    main()
