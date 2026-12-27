"""Choose how to fit a landscape source into 9:16 (plan §6.3).

With OpenCV installed (pip install opencv-python-headless) faces are detected on sampled
frames; if one subject sits steadily, the clip is a 9:16 crop that follows them. Otherwise
(no face, two wide subjects, OpenCV missing) it falls back to the blurred-background fit.
"""
from __future__ import annotations

import os
import statistics
from dataclasses import dataclass
from pathlib import Path

from . import ffmpeg as ff


@dataclass
class Reframe:
    mode: str               # "crop" | "blurfit" | "square" | "vertical" | "stack"
    center_x: float = 0.5   # crop centre as a fraction of source width
    reason: str = ""
    segments: tuple = ()    # stack: (start, end) seconds, clip-relative, where the app panel shows
    panel_frac: float = 0.295   # stack: width of the left app panel as a fraction of source width


PANEL_FRAC = 0.295


def panel_segments(src: Path, start: float, end: float, panel_frac: float = PANEL_FRAC,
                   fps: float = 4.0, min_len: float = 0.75, max_gap: float = 0.5) -> list[tuple[float, float]]:
    """Where a navy app screen-recording panel fills the left of the frame (promo videos that put
    the app's screen beside the footage). Clip-relative (start, end) pairs."""
    import subprocess
    import numpy as np
    w, h = 192, 108
    raw = subprocess.run([ff._bin("ffmpeg"), "-v", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
                          "-i", str(src), "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True).stdout
    if not raw:
        return []
    fr = np.frombuffer(raw, np.uint8).reshape(-1, h, w, 3).astype(np.int16)
    reg = fr[:, :, 2:int(w * panel_frac) - 2]
    r, g, b = reg[..., 0], reg[..., 1], reg[..., 2]
    on = ((b > r + 6) & (b > g + 3) & (r + g + b < 200)).mean(axis=(1, 2)) > 0.55
    segs: list[list[float]] = []
    for i, v in enumerate(on):
        t = i / fps
        if not v:
            continue
        if segs and t - segs[-1][1] <= max_gap + 1e-6:
            segs[-1][1] = t + 1 / fps
        else:
            segs.append([t, t + 1 / fps])
    dur = end - start
    return [(round(a, 2), round(min(b, dur), 2)) for a, b in segs if b - a >= min_len]


def for_rules(src: Path, start: float, end: float, width: int | None, height: int | None, rules: dict) -> Reframe:
    """The framing a campaign asks for, else the automatic choice."""
    fit = (rules or {}).get("fit")
    if fit == "stack_panel" and width and height and width > height:
        segs = panel_segments(src, start, end)
        return Reframe("stack", segments=tuple(segs),
                       reason=f"app panel on top, footage below ({len(segs)} stretches); full-height crop between")
    rf = choose(src, start, end, width, height)
    if rf.mode == "blurfit" and fit == "square":
        rf = Reframe("square", reason="campaign fit: square centre crop")
    return rf


def choose(src: Path, start: float, end: float, width: int | None, height: int | None,
           samples: int = 8) -> Reframe:
    if not width or not height:
        return Reframe("blurfit", reason="unknown dimensions")
    if width / height <= 9 / 16 + 0.01:
        return Reframe("vertical", reason="source already vertical")
    if os.environ.get("CLIPAGENT_FACE_CROP", "0") != "1":
        # OpenCV is installed for caption placement; face-tracked crops stay opt-in so the
        # framing of every clip doesn't change behind the operator's back.
        return Reframe("blurfit", reason="face-tracked crop is off (CLIPAGENT_FACE_CROP=1 turns it on)")
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
        cv2.CascadeClassifier
    except (ImportError, AttributeError):
        return Reframe("blurfit", reason="OpenCV not installed")

    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    w_small = 320
    h_small = int(round(height * w_small / width / 2) * 2)
    times = [start + (end - start) * (i + 0.5) / samples for i in range(samples)]
    centers: list[float] = []
    multi = 0
    for raw in ff.gray_frames(src, times, w_small, h_small):
        img = np.frombuffer(raw, dtype=np.uint8).reshape(h_small, w_small)
        faces = cascade.detectMultiScale(img, scaleFactor=1.1, minNeighbors=5, minSize=(24, 24))
        if len(faces) == 0:
            continue
        if len(faces) > 1:
            xs = sorted((x + fw / 2) / w_small for x, y, fw, fh in faces)
            if xs[-1] - xs[0] > 0.5625 * height / width:   # subjects wider than a 9:16 crop
                multi += 1
                continue
        x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
        centers.append((x + fw / 2) / w_small)
    if len(centers) < samples // 2:
        return Reframe("blurfit", reason="no stable face" if not multi else "subjects too far apart")
    if statistics.pstdev(centers) > 0.12:
        return Reframe("blurfit", reason="subject moves too much for a fixed crop")
    return Reframe("crop", center_x=statistics.median(centers), reason="face-tracked crop")
