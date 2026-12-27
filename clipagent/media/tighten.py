"""Cut the silent parts out of a clip, so it only holds footage where somebody is talking or reacting.

A stretch is silent when no word is spoken, the speech detector hears no voice, and it is quieter than the speech in
the same clip. Screams and cheers are not words, but they are not silence either: they stay.
Always kept: a hand-picked best moment, and the last second, which shows how it ended.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import ffmpeg as ff

FPS = 30                   # cuts land on whole video frames, so picture and sound stay together
BEFORE, AFTER = 0.12, 0.22  # breathing room around speech
MIN_CUT = 0.45             # shorter pauses are natural rhythm
MIN_KEEP = 0.30            # no flashes between two cuts
QUIETER_DB = 3.0           # a reaction without words stays only when it is about as loud as the talking
MIN_LOUD = 0.5             # and lasts at least this long
FAINT_DB = 14.0            # voices this far under the talking are in the background, not the subject
LATE_S = 0.8               # transcripts start a word up to this long before it is heard
LAST_S = 1.0
RATE = 16000
STEP = 0.05


def _sound(video: Path):
    import numpy as np
    pcm = subprocess.run([ff._bin("ffmpeg"), "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                         capture_output=True).stdout
    return np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768


def voices(sound) -> list[tuple[float, float]]:
    """Where the speech detector that ships with faster-whisper hears a voice ([] without it)."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        found = get_speech_timestamps(sound, VadOptions(min_silence_duration_ms=250, speech_pad_ms=60))
    except Exception:  # noqa: BLE001  (optional: words and loudness still work alone)
        return []
    return [(f["start"] / RATE, f["end"] / RATE) for f in found]


def _merge(spans, gap: float = 0.0) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _levels(sound, spans):
    """Loudness per step (smoothed over a quarter second, so a click isn't a reaction) and which steps are inside `spans`."""
    import numpy as np
    n = int(RATE * STEP)
    k = len(sound) // n
    db = 20 * np.log10(np.sqrt((sound[: k * n].reshape(k, n) ** 2).mean(1)) + 1e-5)
    if k:
        db = np.convolve(np.pad(db, 2, mode="edge"), np.ones(5) / 5, mode="valid")
    at = (np.arange(k) + .5) * STEP
    inside = np.zeros(k, bool)
    for a, b in spans:
        inside |= (at >= a) & (at <= b)
    return db, inside


def _above(db, limit, where=None) -> list[tuple[float, float]]:
    import numpy as np
    on = db > limit if where is None else (db > limit) & where
    return _merge([(float(i * STEP), float((i + 1) * STEP)) for i in np.flatnonzero(on)], 1e-6)


def heard(sound, speech) -> list[tuple[float, float]]:
    """The part of `speech` you can actually hear the subject in."""
    import numpy as np
    db, talk = _levels(sound, speech)
    if not talk.any():
        return []
    return [p for p in _merge(_above(db, np.percentile(db[talk], 65) - FAINT_DB, talk), 0.25) if p[1] - p[0] >= 0.1]


def loud_parts(sound, speech, quieter_db: float = QUIETER_DB) -> list[tuple[float, float]]:
    import numpy as np
    db, talk = _levels(sound, speech)
    return _above(db, np.median(db[talk]) - quieter_db) if talk.any() else []


def plan(video: Path, words: list[dict], dur: float, min_len: float = 0.0, keep: list[tuple[float, float]] = ()) -> list[tuple[float, float]]:
    """-> the parts to keep, in seconds from the start of `video`. `words` are on the same clock. One part = nothing to cut."""
    whole = [(0.0, dur)]
    sound = _sound(video)
    spoken = [(w["s"], w["e"]) for w in words if not w.get("hype") and w["e"] > 0 and w["s"] < dur]
    speech = heard(sound, _merge([*spoken, *voices(sound)]))
    if sum(b - a for a, b in speech) < 0.10 * dur:            # a clip without talking isn't edited by its talking
        return whole
    spans = [(a - BEFORE, b + AFTER) for a, b in speech] + [p for p in loud_parts(sound, speech) if p[1] - p[0] >= MIN_LOUD]
    spans += [*keep, (dur - LAST_S, dur)]
    parts = _merge([(max(0.0, a), min(dur, b)) for a, b in spans if min(dur, b) > max(0.0, a)], MIN_CUT)
    if parts[0][0] < MIN_CUT:
        parts[0] = (0.0, parts[0][1])
    parts = [p for p in parts if p[1] - p[0] >= MIN_KEEP] or whole
    short = min_len - sum(b - a for a, b in parts)
    if short > 0:                                             # too short for the campaign: every cut gives back its share
        gone = dur - sum(b - a for a, b in parts)
        if gone <= short:
            return whole
        ends = [*(a for a, _ in parts[1:]), dur]
        parts = _merge([(a if i else a * (1 - short / gone), b + (nxt - b) * short / gone)
                        for i, ((a, b), nxt) in enumerate(zip(parts, ends))], MIN_CUT / 2)
    return [(round(a * FPS) / FPS, round(b * FPS) / FPS) for a, b in parts]


def moved(t: float, parts) -> float:
    """Where the moment t ends up once only `parts` are left."""
    return sum(min(max(t - a, 0.0), b - a) for a, b in parts)


def move_words(words: list[dict], parts) -> list[dict]:
    out = []
    for i, w in enumerate(words):
        if w["e"] - w["s"] < .1:                               # transcripts give some words no length at all
            w = {**w, "e": max(w["e"], min(w["s"] + .3, words[i + 1]["s"] if i + 1 < len(words) else w["s"] + .3))}
        late = next((a for a, b in parts if w["s"] < a <= max(w["e"], w["s"]) + LATE_S), None)
        if late is not None and not any(a <= w["s"] <= b - .1 for a, b in parts):       # written down before it is heard
            nxt = words[i + 1]["s"] if i + 1 < len(words) else late + 1
            if nxt > late + .08:
                w = {**w, "s": late + min(BEFORE, .1, (nxt - late) / 3), "e": min(late + .1 + max(.35, min(w["e"] - w["s"], .6)), nxt)}
        s, e = moved(w["s"], parts), moved(w["e"], parts)
        if e - s >= 0.04 and max(min(b, w["e"]) - max(a, w["s"]) for a, b in parts) >= min(.06, (w["e"] - w["s"]) / 2):
            out.append({**w, "s": s, "e": e})                  # heard, even if the transcript ends it late
    return out


def move_spans(spans, parts) -> list[tuple[float, float]]:
    return [(a, b) for a, b in ((moved(a, parts), moved(b, parts)) for a, b in spans) if b - a > 0.1]


def apply(video: Path, words: list[dict], start: float, end: float, min_len: float = 0.0, stacked=(), teaser: float | None = None):
    """-> (video, words, end, stacked, teaser, seconds removed); `words` are on the source's clock, the rest on the clip's."""
    dur = end - start
    rel = [{**w, "s": w["s"] - start, "e": w["e"] - start} for w in words]
    best = [(max(0.0, teaser), min(dur, teaser + 1.5))] if teaser is not None else []
    parts = plan(video, rel, dur, min_len, best)
    if len(parts) == 1 and parts[0][1] - parts[0][0] > dur - MIN_CUT:
        return video, words, end, list(stacked), teaser, 0.0
    out = cut(video, parts, video.with_name(video.stem + "_tight.mp4"))
    left = sum(b - a for a, b in parts)
    return (out, [{**w, "s": w["s"] + start, "e": w["e"] + start} for w in move_words(rel, parts)], start + left,
            move_spans(stacked, parts), None if teaser is None else moved(teaser, parts), dur - left)


def cut(video: Path, parts, out: Path) -> Path:
    v = [f"[0:v]trim={a:.4f}:{b:.4f},setpts=PTS-STARTPTS[v{i}]" for i, (a, b) in enumerate(parts)]
    s = [f"[0:a]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS,afade=t=in:d=0.012,afade=t=out:st={b - a - .012:.4f}:d=0.012[a{i}]"
         for i, (a, b) in enumerate(parts)]
    both = "".join(f"[v{i}][a{i}]" for i in range(len(parts)))
    ff.ffmpeg("-i", str(video), "-filter_complex", ";".join([*v, *s, f"{both}concat=n={len(parts)}:v=1:a=1[v][a]"]), "-map", "[v]", "-map", "[a]",
              "-c:v", "libx264", "-crf", "16", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-r", str(FPS), "-c:a", "aac", "-b:a", "192k",
              "-ar", "48000", "-movflags", "+faststart", str(out))
    return out
