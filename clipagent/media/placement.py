"""Where to put the opening title so it covers as little of the subject as possible.

Works on the rendered 1080x1920 picture (before titles and captions). Frames are sampled at 2 fps and turned
into two maps:
  subject  people and faces: OpenCV face boxes when OpenCV is installed, plus a skin-tone mask
  busy     edge density: on-screen text, HUD, detailed action (blurred backgrounds score ~0)
Captions don't move: they have one fixed spot (captions.CAPTION_Y), which the title keeps free.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from . import ffmpeg as ff
from .captions import CAPTION_Y

W, H = 1080, 1920
SW, SH = 135, 240                 # sample size (1/8)
FPS = 2.0
SAFE_TOP, SAFE_BOTTOM = 230, 1460  # Reels safe zone (top bar, caption/UI rows at the bottom)
CAPTION_H = 150                   # caption word incl. outline and a little air


def _frames(video: Path) -> np.ndarray:
    """RGB frames of a finished 1080x1920 video at FPS, SWxSH."""
    cmd = [ff._bin("ffmpeg"), "-v", "error", "-i", str(video), "-vf", f"fps={FPS},scale={SW}:{SH}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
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


def _box_mean(m: np.ndarray, x: int, y: int, bw: int, bh: int) -> float:
    sx, sy = SW / W, SH / H
    x0, x1 = int((x - bw / 2) * sx), int((x + bw / 2) * sx)
    y0, y1 = int((y - bh / 2) * sy), int((y + bh / 2) * sy)
    return float(m[..., max(0, y0):max(y0 + 1, y1), max(0, x0):max(x0 + 1, x1)].mean())


def plan_title(video: Path, until: float, width: int, height: int) -> int:
    """Centre line (y) for a title that stays put from 0 to `until`: the spot that covers the least of any
    face, person or card in ANY of those frames. Higher wins when two spots are about as good."""
    try:
        frames = _frames(video)[: int(until * FPS) + 1]
    except (subprocess.CalledProcessError, OSError, ValueError):
        frames = np.zeros((0, SH, SW, 3), np.uint8)
    if not len(frames):
        return SAFE_TOP + 20 + height // 2
    _, busy = _maps(frames)
    faces = np.stack([_faces(f, up=.1, down=.92) for f in frames])      # forehead to mouth; a chin or neck is fine
    best, best_cost = None, 1e9
    for y in range(SAFE_TOP + 20 + height // 2, SAFE_BOTTOM - height // 2, 20):
        if abs(y - CAPTION_Y) < (height + CAPTION_H) / 2:           # the captions are there
            continue
        per = [20 * _box_mean(faces[k], W // 2, y, width, height) + 10 * _box_mean(_skin(frames[k]), W // 2, y, width, height)
               + 20 * _box_mean(busy[k], W // 2, y, width, height) for k in range(len(frames))]
        cost = max(per) + sum(per) / len(per) + 0.6 * y / H
        if cost < best_cost:
            best, best_cost = y, cost
    return best
