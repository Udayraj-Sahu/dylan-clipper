"""
Finds where a streamer's facecam is, from a few frames of their stream (free, runs locally with OpenCV).

  1. grab ~6 frames from different points of the stream
  2. detect faces; faces that keep showing up in the same small area = a facecam overlay
     (one big face filling the screen = a camera-only stream -> whole-frame layout)
  3. find the overlay's straight border lines around those faces (they stay put while everything else changes)
  4. make a preview image: the frame with the found box + what a 9:16 reel would look like

Result is a layout dict for a campaign profile, e.g.
  {"layout": "auto", "facecam": {...}, "gameplay": {...}, "split_top_height": 608}   or   {"layout": "fit"}
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import cv2
import numpy as np

W, H = 1280, 720          # analysis size
EDGE_T = 18               # gradient strength that counts as an edge pixel


# --------------------------------------------------------------------------- frames
def frame_from_video(video: Path, t: float) -> np.ndarray | None:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                          "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(H, W, 3).copy() if len(raw) == W * H * 3 else None


def frames_from_url(url: str, duration: float, work: Path, n: int = 6) -> list[np.ndarray]:
    """n short pieces spread over the stream (10%..90%), one frame from each. Downloads only ~3 s each."""
    import sys
    from concurrent.futures import ThreadPoolExecutor
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import clipper

    times = [duration * (0.1 + 0.8 * k / max(1, n - 1)) for k in range(n)]
    work.mkdir(parents=True, exist_ok=True)

    def one(t: float):
        try:
            piece = clipper.cut_from_url(url, t, 3, work / f"fc_{abs(hash(url)) % 10**8}_{int(t)}.mp4")
            return frame_from_video(piece, 1.0)
        except BaseException:   # one failed piece shouldn't stop the others (cut_from_url raises SystemExit)
            return None

    with ThreadPoolExecutor(n) as pool:
        return [f for f in pool.map(one, times) if f is not None]


# --------------------------------------------------------------------------- detection
_cascade = None


def faces_in(img: np.ndarray) -> list[tuple[float, float, float, float]]:
    """Faces as (cx, cy, w, h), all 0..1 of the frame."""
    global _cascade
    if _cascade is None:
        _cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    # facecam faces can be tiny (~25 px at 1280 wide), so look at 2x size
    gray = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    big = cv2.resize(gray, (W * 2, H * 2), interpolation=cv2.INTER_CUBIC)
    found = _cascade.detectMultiScale(big, scaleFactor=1.08, minNeighbors=6, minSize=(36, 36))
    return [((x + w / 2) / (2 * W), (y + h / 2) / (2 * H), w / (2 * W), h / (2 * H)) for x, y, w, h in found]


def _distinct(frames: list[np.ndarray]) -> list[int]:
    """Indexes of frames that look different from each other (a repeated pause screen counts once)."""
    small = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (160, 90)).astype(np.float32) for f in frames]
    keep: list[int] = []
    for i, s in enumerate(small):
        if all(np.abs(s - small[j]).mean() > 6 for j in keep):
            keep.append(i)
    return keep


def _persistent_faces(per_frame: list[list[tuple]]) -> list[tuple]:
    """Faces that appear (roughly in the same place) in at least 2 frames."""
    allf = [(i, f) for i, fs in enumerate(per_frame) for f in fs]
    keep = []
    for i, f in allf:
        frames = {j for j, g in allf if abs(g[0] - f[0]) < 0.05 and abs(g[1] - f[1]) < 0.08}
        if len(frames) >= 2:
            keep.append(f)
    return keep


def _static_gradients(frames: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames]
    gx = np.median([np.abs(np.diff(g, axis=1)) for g in grays], axis=0)   # H x W-1
    gy = np.median([np.abs(np.diff(g, axis=0)) for g in grays], axis=0)   # H-1 x W
    return gx, gy


def _best_line(scores: dict[int, float], min_score: float = 0.6) -> int | None:
    good = {k: v for k, v in scores.items() if v >= min_score}
    return max(good, key=lambda k: good[k]) if good else None


def find_box(frames: list[np.ndarray]) -> dict:
    """Each frame votes for a facecam box (faces + a straight border around them in that frame);
    a box only counts if it shows up in the same place in at least 3 frames (or half, if fewer frames).
    Intros, 'starting soon' screens and false face hits get outvoted."""
    idx = _distinct(frames)                 # identical frames (pause screens) only get one vote
    per_frame = {i: faces_in(frames[i]) for i in idx}
    n_faces = sum(len(x) for x in per_frame.values())
    big = [f for fs in per_frame.values() for f in fs if f[2] > 0.11]
    votes = []   # (frame index, box, edges)
    for i in idx:
        small = [f for f in per_frame[i] if f[2] <= 0.11]
        if not small:
            continue
        r = _box_around_faces([frames[i]], small)
        if r["mode"] == "split" and r["edges_found"] >= 2:
            votes.append((i, r["facecam"], r["edges_found"]))

    need = max(2, min(3, (len(frames) + 1) // 2))
    best, best_frames = None, set()
    for _, b, _ in votes:
        agree = [(j, c) for j, c, _ in votes if _iou(b, c) > 0.75]
        frames_ok = {j for j, _ in agree}
        if len(frames_ok) > len(best_frames):
            best, best_frames = [c for _, c in agree], frames_ok
    if best and len(best_frames) >= need:
        box = {k: round(float(np.median([c[k] for c in best])), 3) for k in ("x", "y", "w", "h")}
        return {"mode": "split", "facecam": box, "edges_found": 4, "frames": sorted(best_frames),
                "reason": f"facecam found (same box in {len(best_frames)} of {len(frames)} frames)"}
    # no bordered box: try the 4 corners for a borderless corner facecam (like Lacy's / Bendadon's).
    # A corner only counts if its edge lines are strong AND a face shows up inside it in 2+ frames,
    # so HUD boxes like the minimap don't get picked.
    corner = best_corner(frames, per_frame)
    if corner:
        return corner
    if len(big) >= need:
        return {"mode": "fit", "facecam": None, "edges_found": 0,
                "reason": "the streamer fills the screen (camera-only stream) - using the whole frame"}
    why = "no facecam box found" if n_faces else "no face found"
    return {"mode": "fit", "facecam": None, "edges_found": 0,
            "reason": f"{why} in enough frames - using the whole frame"}


def best_corner(frames: list[np.ndarray], per_frame: dict | None = None, min_score: float = 0.45) -> dict | None:
    if per_frame is None:
        per_frame = {i: faces_in(f) for i, f in enumerate(frames)}
    found = []
    for c in CORNERS:
        r = corner_box(frames, c)
        if r["mode"] != "split" or r["score"] < min_score:
            continue
        b = r["facecam"]
        aspect = (b["w"] * W) / max(1.0, b["h"] * H)
        if not 1.1 <= aspect <= 2.4:     # facecams are roughly 4:3 .. 16:9; chat strips / tickers aren't
            continue
        with_face = sum(any(b["x"] <= f[0] <= b["x"] + b["w"] and b["y"] <= f[1] <= b["y"] + b["h"] for f in fs)
                        for fs in per_frame.values())
        if with_face >= 2:
            found.append((r["score"], with_face, r))
    if not found:
        return None
    score, with_face, r = max(found, key=lambda t: (t[0], t[1]))
    r["reason"] = f"facecam found in the {CORNERS[r['corner']]} corner (face seen there in {with_face} frames)"
    return r


def _iou(a: dict, b: dict) -> float:
    ax1, ay1, bx1, by1 = a["x"] + a["w"], a["y"] + a["h"], b["x"] + b["w"], b["y"] + b["h"]
    iw = max(0.0, min(ax1, bx1) - max(a["x"], b["x"]))
    ih = max(0.0, min(ay1, by1) - max(a["y"], b["y"]))
    inter = iw * ih
    union = a["w"] * a["h"] + b["w"] * b["h"] - inter
    return inter / union if union > 0 else 0.0


def _box_around_faces(frames: list[np.ndarray], faces: list[tuple]) -> dict:
    """Border lines of the overlay around these faces, using the given frame(s)."""
    fw = float(np.median([f[2] for f in faces]))
    # the biggest group of faces close together = the people in the facecam
    anchor = max(faces, key=lambda f: sum(abs(g[0] - f[0]) < 0.30 and abs(g[1] - f[1]) < 0.25 for g in faces))
    group = [f for f in faces if abs(f[0] - anchor[0]) < 0.30 and abs(f[1] - anchor[1]) < 0.25]
    fx0 = min(f[0] - f[2] / 2 for f in group) * W
    fx1 = max(f[0] + f[2] / 2 for f in group) * W
    fy0 = min(f[1] - f[3] / 2 for f in group) * H
    fy1 = max(f[1] + f[3] / 2 for f in group) * H
    fwp, fhp = fw * W, float(np.median([f[3] for f in group])) * H

    gx, gy = _static_gradients(frames)
    rows = slice(int(max(0, fy0 - fhp)), int(min(H - 1, fy1 + fhp)))

    def vscore(c: int) -> float:
        return float((gx[rows, c] > EDGE_T).mean())

    left = _best_line({c: vscore(c) for c in range(max(0, int(fx0 - 7 * fwp)), int(fx0 - 0.3 * fwp))})
    right = _best_line({c: vscore(c) for c in range(int(fx1 + 0.3 * fwp), min(W - 1, int(fx1 + 7 * fwp)))})
    # a facecam touching the frame edge has no border line there
    x0 = left + 1 if left is not None else (0 if fx0 < 4 * fwp else fx0 - 2 * fwp)
    x1 = right if right is not None else (W if W - fx1 < 4 * fwp else fx1 + 2 * fwp)

    cols = slice(int(x0 + 3), int(x1 - 3))

    def hscore(r: int) -> float:
        return float((gy[r, cols] > EDGE_T).mean())

    top = _best_line({r: hscore(r) for r in range(max(0, int(fy0 - 6 * fhp)), int(fy0 - 0.2 * fhp))})
    bottom = _best_line({r: hscore(r) for r in range(int(fy1 + 0.2 * fhp), min(H - 1, int(fy1 + 6 * fhp)))})
    y0 = top + 1 if top is not None else (0 if fy0 < 3 * fhp else fy0 - 1.5 * fhp)
    y1 = bottom if bottom is not None else (H if H - fy1 < 3 * fhp else fy1 + 2.5 * fhp)

    inner = sum(e is not None for e in (left, right, top, bottom))
    # a side lying on the screen edge (corner facecams, like Bendadon's) counts as a border too
    screen = sum([left is None and x0 == 0, right is None and x1 == W, top is None and y0 == 0, bottom is None and y1 == H])
    edges = inner + screen
    if inner < 2:   # faces, but no overlay frame around them = people filmed in a room, not a facecam box
        return {"mode": "fit", "facecam": None, "edges_found": edges,
                "reason": "people on camera but no facecam box around them - using the whole frame"}
    # 2 px inside the border so the overlay's frame line isn't in the reel
    box = {"x": round((x0 + 2) / W, 3), "y": round((y0 + 2) / H, 3),
           "w": round((x1 - x0 - 4) / W, 3), "h": round((y1 - y0 - 4) / H, 3)}
    box = {k: float(np.clip(v, 0, 1)) for k, v in box.items()}
    return {"mode": "split", "facecam": box, "edges_found": edges, "faces": len(group),
            "reason": f"facecam found ({len(group)} face(s), {edges} of 4 border lines)"}


CORNERS = {"tl": "top-left", "tr": "top-right", "bl": "bottom-left", "br": "bottom-right"}


def corner_box(frames: list[np.ndarray], corner: str) -> dict:
    """Facecam in a known corner: find its two inner edges as the straight lines that stay put across frames
    (the camera picture meets the game there). Works for borderless corner facecams too."""
    grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames]
    ex = np.array([np.abs(np.diff(g, axis=1)) > EDGE_T for g in grays], dtype=np.float32)   # n x H x W-1
    ey = np.array([np.abs(np.diff(g, axis=0)) > EDGE_T for g in grays], dtype=np.float32)   # n x H-1 x W
    # some frames have no facecam (intro, menus, pause screens): use the stronger half of the frames per pixel
    k = max(1, (len(grays) + 1) // 2)
    px = np.sort(ex, axis=0)[-k:].mean(axis=0)
    py = np.sort(ey, axis=0)[-k:].mean(axis=0)
    flip_x, flip_y = corner in ("tr", "br"), corner in ("bl", "br")
    if flip_x:
        px, py = px[:, ::-1], py[:, ::-1]
    if flip_y:
        px, py = px[::-1, :], py[::-1, :]
    # cumulative sums so every (x, y) candidate is cheap: the box spans [0, x] x [0, y] after flipping
    cpx = np.cumsum(px, axis=0)      # down the rows, per column
    cpy = np.cumsum(py, axis=1)      # along the columns, per row
    best, bx, by = 0.0, None, None
    for x in range(int(0.12 * W), int(0.6 * W), 2):
        xs = slice(max(0, x - 2), min(px.shape[1], x + 3))
        for y in range(int(0.12 * H), int(0.7 * H), 2):
            ys = slice(max(0, y - 2), min(py.shape[0], y + 3))
            v = (cpx[y, xs] / (y + 1)).max()           # vertical line from the top down to y, at column x
            h = (cpy[ys, x] / (x + 1)).max()           # horizontal line from the side to x, at row y
            s = min(v, h)                              # both lines must be there
            if s > best:
                best, bx, by = s, x, y
    if bx is None or best < 0.35:
        return {"mode": "fit", "facecam": None, "edges_found": 0, "score": round(best, 2),
                "reason": f"couldn't find the facecam edges in the {CORNERS[corner]} corner - using the whole frame"}
    w, h = (bx - 2) / W, (by - 2) / H
    x0 = 1 - w if flip_x else 0.0
    y0 = 1 - h if flip_y else 0.0
    box = {"x": round(x0, 3), "y": round(y0, 3), "w": round(w, 3), "h": round(h, 3)}
    return {"mode": "split", "facecam": box, "edges_found": 4, "score": round(best, 2), "corner": corner,
            "reason": f"facecam found in the {CORNERS[corner]} corner (edge strength {best:.2f})"}


def layout_for(result: dict) -> dict:
    """Campaign 'layout' block from a find_box result."""
    if result["mode"] != "split":
        return {"layout": "fit"}
    fc = result["facecam"]
    aspect = (fc["w"] * W) / max(1.0, fc["h"] * H)
    top = int(np.clip(1080 / aspect, 420, 960)) // 2 * 2
    bottom_aspect = 1080 / (1920 - top)
    gh = 0.90
    gw = min(0.95, bottom_aspect * gh * H / W)
    # centre the gameplay crop, but slide it off the facecam box if they overlap
    cx = 0.5
    if fc["x"] >= 0.5 and cx + gw / 2 > fc["x"] - 0.01:                  # facecam on the right
        cx = max(gw / 2, fc["x"] - 0.01 - gw / 2)
    elif fc["x"] + fc["w"] <= 0.5 and cx - gw / 2 < fc["x"] + fc["w"] + 0.01:   # facecam on the left
        cx = min(1 - gw / 2, fc["x"] + fc["w"] + 0.01 + gw / 2)
    gameplay = {"x": round(cx - gw / 2, 3), "y": 0.05, "w": round(gw, 3), "h": gh}
    # "auto" re-checks the box every clip (needs real border lines); otherwise always split
    mode = "auto" if result.get("edges_found", 0) >= 2 else "split"
    return {"layout": mode, "facecam": fc, "gameplay": gameplay, "split_top_height": top}


# --------------------------------------------------------------------------- preview
def preview(frame: np.ndarray, result: dict, out: Path) -> Path:
    """Left: the frame with the found facecam box. Right: what a 9:16 reel would look like."""
    left = frame.copy()
    lay = layout_for(result)
    if result["mode"] == "split":
        b = result["facecam"]
        p0 = (int(b["x"] * W), int(b["y"] * H))
        p1 = (int((b["x"] + b["w"]) * W), int((b["y"] + b["h"]) * H))
        cv2.rectangle(left, p0, p1, (0, 255, 0), 4)
        cv2.putText(left, "FACECAM", (p0[0] + 6, max(30, p0[1] - 10)), cv2.FONT_HERSHEY_SIMPLEX, 1.1,
                    (0, 255, 0), 3)

    def crop(r: dict) -> np.ndarray:
        x, y = int(r["x"] * W), int(r["y"] * H)
        return frame[y:y + max(2, int(r["h"] * H)), x:x + max(2, int(r["w"] * W))]

    def cover(img: np.ndarray, w: int, h: int) -> np.ndarray:
        s = max(w / img.shape[1], h / img.shape[0])
        r = cv2.resize(img, (int(img.shape[1] * s + 1), int(img.shape[0] * s + 1)))
        y, x = (r.shape[0] - h) // 2, (r.shape[1] - w) // 2
        return r[y:y + h, x:x + w]

    if lay["layout"] == "fit":
        bg = cv2.GaussianBlur(cover(frame, 1080, 1920), (0, 0), 25) // 2 + 20
        fg = cv2.resize(frame, (1080, 608))
        bg[656:656 + 608] = fg
        reel = bg
    else:
        top = lay["split_top_height"]
        reel = np.vstack([cover(crop(lay["facecam"]), 1080, top), cover(crop(lay["gameplay"]), 1080, 1920 - top)])
    reel = cv2.resize(reel, (540, 960))
    left = cv2.resize(left, (int(W * 960 / H), 960))
    sheet = np.hstack([left, np.full((960, 24, 3), 30, np.uint8), reel])
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return out


def detect_from_url(url: str, duration: float, work: Path) -> tuple[dict, Path | None, list]:
    """-> (result, preview image, frames). Keep the frames: a corner can be searched in them later."""
    frames = frames_from_url(url, duration, work, n=10)
    if len(frames) < 2:
        return {"mode": "fit", "facecam": None, "edges_found": 0,
                "reason": "couldn't grab enough frames - using the whole frame"}, None, frames
    result = find_box(frames)
    show = frames[result["frames"][0]] if result.get("frames") else frames[len(frames) // 2]
    pv = preview(show, result, work / f"facecam_preview_{abs(hash(url)) % 10**8}.jpg")
    return result, pv, frames


def corner_preview(frames: list, corner: str, work: Path) -> tuple[dict, Path]:
    result = corner_box(frames, corner)
    # show a frame where the facecam is clearly there (strongest lines), not an intro/menu frame
    show = frames[len(frames) // 2]
    if result["mode"] == "split":
        b = result["facecam"]

        def strength(f):
            g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
            xr = min(W - 2, int((b["x"] + b["w"]) * W)) if b["x"] == 0 else max(1, int(b["x"] * W))
            yb = min(H - 2, int((b["y"] + b["h"]) * H)) if b["y"] == 0 else max(1, int(b["y"] * H))
            return (np.abs(np.diff(g, axis=1))[:, xr] > EDGE_T).mean() + (np.abs(np.diff(g, axis=0))[yb, :] > EDGE_T).mean()
        show = max(frames, key=strength)
    return result, preview(show, result, work / f"facecam_corner_{corner}.jpg")
