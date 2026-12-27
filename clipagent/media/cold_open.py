"""Cold open: start a clip with a second and a half of its best moment, then jump back to the beginning.

People decide in the first second whether to keep watching, and many clips start on a dark or quiet shot."""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import ffmpeg as ff

LENGTH = 1.5
FPS = 4


def pick(video: Path, dur: float) -> float | None:
    """Start of the loudest, best-lit stretch in the later part of the clip (the reaction or the prize)."""
    import numpy as np
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                         capture_output=True).stdout
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(video), "-an", "-vf", f"fps={FPS},scale=36:64,format=gray",
                          "-f", "rawvideo", "-"], capture_output=True).stdout
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(float)
    light = np.frombuffer(raw[: len(raw) // 2304 * 2304], np.uint8).reshape(-1, 2304).mean(1)
    step = 8000 // FPS
    n = min(len(a) // step, len(light))
    k = int(LENGTH * FPS)
    first, last = int(dur * 0.4 * FPS), n - k
    if last <= first:
        return None
    loud = np.sqrt((a[: n * step].reshape(n, step) ** 2).mean(1))
    norm = lambda v: (v - v.min()) / ((v.max() - v.min()) or 1)
    score = norm(loud) + 0.6 * norm(light[:n])
    return max(range(first, last + 1), key=lambda i: score[i:i + k].mean()) / FPS


def apply(video: Path, words: list[dict], start: float, end: float, max_len: float,
          teaser: float | None = None) -> tuple[Path, list[dict], float, float]:
    """-> (new video, words, end, seconds added). `teaser` is a hand-picked start, in seconds from the clip start.
    Unchanged when the clip is too short or the extra time would break the campaign's maximum."""
    dur = end - start
    if dur < 8 or dur + LENGTH > max_len:
        return video, words, end, 0.0
    t = pick(video, dur) if teaser is None else float(teaser)
    if t is None:
        return video, words, end, 0.0
    t = max(0.0, min(t, dur - LENGTH))
    out = video.with_name("base_open.mp4")
    fc = (f"[0:v]split[a][b];[a]trim={t:.3f}:{t + LENGTH:.3f},setpts=PTS-STARTPTS[v0];[b]setpts=PTS-STARTPTS[v1];"
          f"[0:a]asplit[c][d];[c]atrim={t:.3f}:{t + LENGTH:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.02,"
          f"afade=t=out:st={LENGTH - .04:.3f}:d=0.04[a0];[d]asetpts=PTS-STARTPTS[a1];[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][o]")
    ff.ffmpeg("-i", str(video), "-filter_complex", fc, "-map", "[v]", "-map", "[o]", "-c:v", "libx264", "-crf", "16",
              "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(out))
    a, b = start + t, start + t + LENGTH
    early = [{**w, "s": max(w["s"], a) - t, "e": min(w["e"], b) - t} for w in words if a - .05 <= w["s"] < b - .12]
    # a word already being said when the clip starts belongs after the jump, not in the opening moment
    main = [{**w, "s": max(w["s"], start) + LENGTH, "e": w["e"] + LENGTH} for w in words if w["e"] > start + .1]
    return out, early + main, end + LENGTH, LENGTH
