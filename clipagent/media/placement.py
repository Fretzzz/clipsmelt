"""Where to put the caption so it never covers the subject or the content.

Works on the rendered 1080x1920 picture (before captions). Frames are sampled at 2 fps and turned
into two maps:
  subject  people and faces: OpenCV face boxes when OpenCV is installed, plus a skin-tone mask
  busy     edge density: on-screen text, HUD, detailed action (blurred backgrounds score ~0)
The clip is split into stretches (a new stretch at every hard cut, and at least every ~3 s);
each stretch gets the caption spot with the lowest cost inside the Reels safe zone:
  cost = 12 x subject under the box + 2 x busy under the box
         + distance from the preferred spot (lower-middle, as in the reference clips)
         + a small penalty for moving, so the caption does not jump around
Returns a list of Spot(t0, t1, x, y): caption centre in 1080x1920 pixels.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import ffmpeg as ff

W, H = 1080, 1920
SW, SH = 135, 240                 # sample size (1/8)
FPS = 2.0
SAFE_TOP, SAFE_BOTTOM = 230, 1460  # Reels safe zone (top bar, caption/UI rows at the bottom)
SAFE_SIDE, SAFE_RIGHT_LOW = 40, 110
BOX_H = 150                       # caption box incl. outline, for a ~96 px word
BOX_W = 620
PREFERRED_Y = 0.60 * H
YS = list(range(SAFE_TOP + BOX_H // 2 + 10, SAFE_BOTTOM - BOX_H // 2, 30))
XS = [W // 2, int(W * 0.34), int(W * 0.66)]


@dataclass
class Spot:
    t0: float
    t1: float
    x: int
    y: int


def _frames(video: Path | None, duration: float, inp: list[str] | None = None,
            filter_complex: str | None = None) -> np.ndarray:
    """RGB frames at FPS, SWxSH. Either a finished 1080x1920 `video`, or `inp` (ffmpeg input args)
    plus the render's `filter_complex` (ending in [v]) so the analysis sees the exact framing."""
    if filter_complex:
        fc = filter_complex[: filter_complex.rfind("[v]")] + f",fps={FPS},scale={SW}:{SH}[v]"
        args = [*(inp or []), "-filter_complex", fc, "-map", "[v]"]
    else:
        args = ["-i", str(video), "-vf", f"fps={FPS},scale={SW}:{SH}"]
    cmd = [ff._bin("ffmpeg"), "-v", "error", *args, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    n = len(raw) // (SW * SH * 3)
    return np.frombuffer(raw[: n * SW * SH * 3], dtype=np.uint8).reshape(n, SH, SW, 3)


def _skin(rgb: np.ndarray) -> np.ndarray:
    r, g, b = (rgb[..., i].astype(np.float32) for i in range(3))
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cr = (r - y) * 0.713 + 128
    cb = (b - y) * 0.564 + 128
    m = (y > 50) & (cr > 136) & (cr < 175) & (cb > 85) & (cb < 128)
    return m.astype(np.float32)


def _dilate(m: np.ndarray, r: int = 2) -> np.ndarray:
    out = m.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            out = np.maximum(out, np.roll(np.roll(m, dy, 0), dx, 1))
    return out


def _box(m: np.ndarray, r: int) -> np.ndarray:
    """Mean over a (2r+1)^2 window."""
    out = np.zeros_like(m)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            out += np.roll(np.roll(m, dy, 0), dx, 1)
    return out / (2 * r + 1) ** 2


def _faces(rgb: np.ndarray, up: float = .25, down: float = 1.2) -> np.ndarray:
    """Face boxes (expanded to head + neck by default) as a mask, if OpenCV is available."""
    m = np.zeros(rgb.shape[:2], np.float32)
    try:
        import cv2  # type: ignore
        cv2.CascadeClassifier
    except (ImportError, AttributeError):   # not installed, or OpenCV 5 without the Haar cascades
        return m
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    big = cv2.resize(gray, (SW * 3, SH * 3))
    for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
        cas = cv2.CascadeClassifier(cv2.data.haarcascades + name)
        for (x, y, w, h) in cas.detectMultiScale(big, 1.1, 5, minSize=(30, 30)):
            x, y, w, h = x / 3, y / 3, w / 3, h / 3
            m[int(max(0, y - up * h)):int(min(SH, y + down * h)), int(max(0, x - .15 * w)):int(min(SW, x + 1.15 * w))] = 1
    return m


def _maps(frames: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    subj, busy = [], []
    faces = [_faces(f) for f in frames]
    # a face seen in one frame is still there half a second either side (the detector blinks)
    faces = [np.maximum.reduce(faces[max(0, i - 1):i + 2]) for i in range(len(faces))]
    for f, fc in zip(frames, faces):
        g = f.mean(axis=2).astype(np.float32)
        e = np.clip((np.abs(np.diff(g, axis=0, prepend=g[:1])) + np.abs(np.diff(g, axis=1, prepend=g[:, :1]))) / 40.0, 0, 1)
        sharp = (_box(e, 3) > 0.16).astype(np.float32)     # blurred backdrops are not the subject
        s = _dilate(_skin(f), 2) * (0.03 + 0.97 * sharp)
        if fc.any():          # real faces found: they matter most, warm light makes skin over-fire
            s = np.minimum(0.5 * s + 1.5 * fc, 1.5)
        busy.append(e)
        subj.append(s)
    return np.stack(subj), np.stack(busy)


def _cuts(frames: np.ndarray, thresh: float = 55.0, min_gap: int = 2) -> list[int]:
    """Hard cuts only: handheld shake and flashes are not cuts, and stretches stay >= 1 s."""
    if len(frames) < 2:
        return []
    d = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16)).mean(axis=(1, 2, 3))
    out: list[int] = []
    for i, v in enumerate(d):
        if v > thresh and (not out or i + 1 - out[-1] >= min_gap):
            out.append(i + 1)
    return out


def _box_mean(m: np.ndarray, x: int, y: int, bw: int = BOX_W, bh: int = BOX_H) -> float:
    sx, sy = SW / W, SH / H
    x0, x1 = int((x - bw / 2) * sx), int((x + bw / 2) * sx)
    y0, y1 = int((y - bh / 2) * sy), int((y + bh / 2) * sy)
    return float(m[..., max(0, y0):max(y0 + 1, y1), max(0, x0):max(x0 + 1, x1)].mean())


def _box_max(m: np.ndarray, x: int, y: int, bw: int, bh: int = BOX_H) -> float:
    sx, sy = SW / W, SH / H
    x0, x1 = int((x - bw / 2) * sx), int(np.ceil((x + bw / 2) * sx))
    y0, y1 = int((y - bh / 2) * sy), int(np.ceil((y + bh / 2) * sy))
    reg = m[..., max(0, y0):max(y0 + 1, y1), max(0, x0):max(x0 + 1, x1)]
    return float(reg.max()) if reg.size else 0.0


def _allowed(x: int, y: int, forbid: list[tuple[int, int, int, int]]) -> bool:
    x0, x1, y0, y1 = x - BOX_W / 2, x + BOX_W / 2, y - BOX_H / 2, y + BOX_H / 2
    if x0 < SAFE_SIDE or x1 > W - SAFE_SIDE or y0 < SAFE_TOP or y1 > SAFE_BOTTOM:
        return False
    if y1 > 1155 and x1 > W - SAFE_RIGHT_LOW:       # like/comment/share column
        return False
    return not any(x0 < fx1 and x1 > fx0 and y0 < fy1 and y1 > fy0 for fx0, fy0, fx1, fy1 in forbid)


def plan(video: Path | None, duration: float, forbid: list[tuple[int, int, int, int]] | None = None,
         max_stretch: float = 3.0, inp: list[str] | None = None, filter_complex: str | None = None,
         content: tuple[int, int, int, int] | None = None, prefer_y: float | None = None,
         breaks: list[float] | None = None) -> list[Spot]:
    """`breaks`: extra times (s) where the framing changes, so no stretch spans two layouts."""
    """Caption spots for the whole clip. `forbid`: boxes (x0, y0, x1, y1) already taken, e.g. a tag."""
    forbid = forbid or []
    pref = prefer_y if prefer_y is not None else PREFERRED_Y
    ys = sorted(set(YS) | ({int(prefer_y)} if prefer_y is not None else set()))
    try:
        frames = _frames(video, duration, inp, filter_complex)
    except (subprocess.CalledProcessError, OSError, ValueError):
        frames = np.zeros((0, SH, SW, 3), np.uint8)
    if not len(frames):
        return [Spot(0, duration, W // 2, int(PREFERRED_Y))]
    subj, busy = _maps(frames)
    if content:      # outside the sharp picture (blurred fill bands) nothing can be covered
        x0, y0, x1, y1 = content
        keep = np.zeros((SH, SW), np.float32)
        keep[int(y0 * SH / H):int(np.ceil(y1 * SH / H)), int(x0 * SW / W):int(np.ceil(x1 * SW / W))] = 1
        subj, busy = subj * keep, busy * keep
    extra = {int(round(b * FPS)) for b in breaks or [] if 0 < b * FPS < len(frames)}
    bounds = sorted({0, len(frames), *_cuts(frames), *extra})
    stretches: list[tuple[int, int]] = []
    step = max(1, int(max_stretch * FPS))
    for a, b in zip(bounds, bounds[1:]):
        for s in range(a, b, step):
            stretches.append((s, min(b, s + step)))
    spots: list[Spot] = []
    prev: tuple[int, int] | None = None
    for a, b in stretches:
        best, best_cost = None, 1e9
        for y in ys:
            for x in XS:
                if not _allowed(x, y, forbid):
                    continue
                cost = 12 * _box_mean(subj[a:b], x, y) + 2 * _box_mean(busy[a:b], x, y)
                cost += abs(y - pref) / H * (3.0 if prefer_y is not None else 1.2) + (0.6 if x != W // 2 else 0)
                if prev and (x, y) != prev:
                    cost += 0.15 + abs(y - prev[1]) / H * 0.5
                if cost < best_cost:
                    best, best_cost = (x, y), cost
        best = best or (W // 2, int(PREFERRED_Y))
        spots.append(Spot(a / FPS, b / FPS, *best))
        prev = best
    spots[-1].t1 = max(spots[-1].t1, duration)
    # merge neighbours that ended up in the same place
    merged = [spots[0]]
    for sp in spots[1:]:
        if (sp.x, sp.y) == (merged[-1].x, merged[-1].y):
            merged[-1].t1 = sp.t1
        else:
            merged.append(sp)
    return merged


def plan_words(video: Path | None, intervals: list[tuple], duration: float,
               forbid: list[tuple[int, int, int, int]] | None = None, content: tuple[int, int, int, int] | None = None,
               prefer_y: float | None = None, inp: list[str] | None = None,
               filter_complex: str | None = None, also_y: list[int] | None = None) -> list[Spot]:
    """One spot per caption word: (start, end, width, areas to avoid for this word only). `also_y` are extra
    lines to try. A face under the box at ANY moment
    the word is up rules the spot out in practice; otherwise people, detail, the preferred line and
    staying put (when the shot doesn't change) decide."""
    forbid = forbid or []
    pref = prefer_y if prefer_y is not None else PREFERRED_Y
    ys = sorted(set(YS) | set(also_y or []) | ({int(prefer_y)} if prefer_y is not None else set()))
    try:
        frames = _frames(video, duration, inp, filter_complex)
    except (subprocess.CalledProcessError, OSError, ValueError):
        frames = np.zeros((0, SH, SW, 3), np.uint8)
    if not len(frames):
        return [Spot(iv[0], iv[1], W // 2, int(pref)) for iv in intervals]
    subj, busy = _maps(frames)
    faces = np.stack([_faces(f) for f in frames])
    if content:
        x0, y0, x1, y1 = content
        keep = np.zeros((SH, SW), np.float32)
        keep[int(y0 * SH / H):int(np.ceil(y1 * SH / H)), int(x0 * SW / W):int(np.ceil(x1 * SW / W))] = 1
        subj, busy, faces = subj * keep, busy * keep, faces * keep
    cuts = set(_cuts(frames))
    out: list[Spot] = []
    prev: tuple[int, int] | None = None
    prev_end = -1
    n = len(frames)
    for iv in intervals:
        a, b = iv[0], iv[1]
        keep_off = forbid + (list(iv[3]) if len(iv) > 3 else [])
        bw = int(iv[2]) if len(iv) > 2 else BOX_W            # the word's own width, plus margin
        i0 = min(n - 1, max(0, int(round(a * FPS))))
        i1 = min(n, max(i0 + 1, int(round(b * FPS)) + 1))
        same_shot = prev is not None and not any(prev_end < k <= i1 for k in cuts)
        best, best_cost = None, 1e9
        for y in ys:
            for x in XS:
                if not _allowed(x, y, keep_off):
                    continue
                # share of the word's frames with a face under it (faces carried +-1 frame: the detector blinks)
                hits = [max(_box_max(faces[k], x, y, bw + 60) for k in range(max(0, j - 1), min(n, j + 2)))
                        for j in range(i0, i1)]
                fshare = sum(hits) / len(hits)
                cost = 40 * fshare + 12 * _box_mean(subj[i0:i1], x, y) + 2 * _box_mean(busy[i0:i1], x, y)
                cost += abs(y - pref) / H * (3.0 if prefer_y is not None else 1.2) + (0.6 if x != W // 2 else 0)
                if same_shot and (x, y) != prev:
                    cost += 0.35 + abs(y - prev[1]) / H
                if cost < best_cost:
                    best, best_cost = (x, y), cost
        best = best or (W // 2, int(pref))
        out.append(Spot(a, b, *best))
        prev, prev_end = best, i1
    return out


def plan_title(video: Path, until: float, width: int, height: int) -> int:
    """Centre line (y) for a title that stays put from 0 to `until`: the spot that covers the least of any
    face, person or card in ANY of those frames. Higher wins when two spots are about as good."""
    try:
        frames = _frames(video, until)[: int(until * FPS) + 1]
    except (subprocess.CalledProcessError, OSError, ValueError):
        frames = np.zeros((0, SH, SW, 3), np.uint8)
    if not len(frames):
        return SAFE_TOP + 20 + height // 2
    _, busy = _maps(frames)
    faces = np.stack([_faces(f, up=.1, down=.92) for f in frames])      # forehead to mouth; a chin or neck is fine
    best, best_cost = None, 1e9
    for y in range(SAFE_TOP + 20 + height // 2, SAFE_BOTTOM - height // 2, 20):
        per = [20 * _box_mean(faces[k], W // 2, y, width, height) + 10 * _box_mean(_skin(frames[k]), W // 2, y, width, height)
               + 20 * _box_mean(busy[k], W // 2, y, width, height) for k in range(len(frames))]
        cost = max(per) + sum(per) / len(per) + 0.6 * y / H
        if cost < best_cost:
            best, best_cost = y, cost
    return best


def at(spots: list[Spot], t: float) -> Spot:
    for sp in spots:
        if sp.t0 <= t < sp.t1:
            return sp
    return spots[-1]
