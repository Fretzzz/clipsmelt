"""Card auctions: read the bids and the countdown off the stream, and cut the clip around them.

The stream shows its price in tiny print at the bottom, under YouTube's own buttons. This reads it with Windows' text
reader and shows it big: the app's price box on top, then a title that builds suspense, then the live bid with the
countdown, then the card filling the rest of the screen.
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import bold_edit as be
from . import ffmpeg as ff
from . import render as rd
from . import tighten

READ_FPS = 2
LATE = 0.25                                # a reading shows a bid up to half a second after it came in
CAPTION_Y = 1440                           # every spoken word, always here in this look
SPLIT_Y = 672                              # price box, title and bid above; the card below
BOX_W, BOX_TOP = 790, 40
OPEN_ZOOM = 1.3                            # "open on the jump": how much closer the card is
TITLE_CHARS = 36                           # one line
TARGET_S = 40.0                            # longer auctions lose their quiet stretches first
BASE_LUFS = -24.0                          # room for the sounds; the finished clip is brought to the usual loudness
SFX = {"whoosh-short": .17, "pop": .20, "impact-bass-1": .059}      # against BASE_LUFS, level with the voice
OCR = Path(__file__).with_name("ocr.ps1")
MONEY = re.compile(r"^(?:US)?\$?(\d{1,3}(?:[,.]\d{3})+|\d+)$", re.I)


def _stills(video: Path, n: int, folder: Path, vf: str = "null") -> list[Path]:
    """n pictures spread over the video. Jumps to each one instead of decoding everything in between."""
    dur = ff.probe(video).duration or 1
    out = []
    for i in range(n):
        p = folder / f"{i:02d}.png"
        subprocess.run([ff._bin("ffmpeg"), "-v", "error", "-y", "-ss", f"{dur * (i + .5) / n:.2f}", "-i", str(video), "-an", "-vf", vf,
                        "-frames:v", "1", str(p)], check=True)
        if p.exists():
            out.append(p)
    return out


def layout(video: Path) -> dict | None:
    """Where the footage (without black bars) and the green price box are, in the video's own pixels. None = no price box."""
    import cv2
    import numpy as np
    pr = ff.probe(video)
    W, H = pr.width, pr.height
    w, h = W // 4 * 2, H // 4 * 2
    with tempfile.TemporaryDirectory() as d:
        f = np.stack([cv2.cvtColor(cv2.imread(str(p)), cv2.COLOR_BGR2RGB) for p in _stills(video, 12, Path(d), f"scale={w}:{h}")])
    boxes = [b for b in map(be._green_box, f) if b]
    if len(boxes) < 3:
        return None
    kx, ky = W / w, H / h
    q = np.median(np.array(boxes), axis=0)
    bright = f.max(axis=3).max(axis=0) > 40                    # lit at least once: not a black bar
    cols, rows = np.flatnonzero(bright.mean(axis=0) > .25), np.flatnonzero(bright.mean(axis=1) > .25)
    return {"box": tuple(round(float(v) * k) for v, k in zip(q, (kx, ky, kx, ky))),
            "pic": (round(cols[0] * kx), round(rows[0] * ky), round((cols[-1] + 1) * kx), round((rows[-1] + 1) * ky)), "size": (W, H)}


def _ocr(pictures: list[Path]) -> list[list[tuple[int, int, int, int, str]]]:
    if os.name != "nt":
        raise RuntimeError("reading the bids needs Windows")
    out: list[list] = [[] for _ in pictures]
    with tempfile.TemporaryDirectory() as d:
        lst = Path(d) / "list.txt"
        lst.write_text("\n".join(str(p.resolve()) for p in pictures), encoding="utf-8")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(OCR), str(lst)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    if r.returncode:
        raise RuntimeError(f"text reader failed: {r.stderr.strip()[:300]}")
    for ln in r.stdout.splitlines():
        p = ln.split("\t", 5)
        if len(p) == 6:
            out[int(p[0])].append((*map(int, p[1:5]), p[5]))
    return out


def on_top(lay: dict) -> bool:
    return (lay["box"][1] + lay["box"][3]) / 2 < lay["size"][1] / 2


def over(text: str) -> bool:
    """The bid button is gone and "Awaiting Next Item" (its left part is cut off here) stands in its place."""
    return bool(re.search(r"\b[it]tem\W*$", text, re.I)) and not re.search(r"\bBid\b", text)


def read(video: Path, lay: dict) -> list[dict]:
    """Twice a second: {"t", "bid", "left", "sold"}; a value it couldn't read is None."""
    x0, y0, x1, y1 = lay["pic"]
    bx = lay["box"]
    ya = round(y0 + (y1 - y0) * .68) if on_top(lay) else bx[1]
    xa = round(x0 + (x1 - x0) * .55)                                    # the price stands at the right edge
    w, h = (x1 - xa) // 2 * 2, (y1 - ya) // 2 * 2
    out = []
    with tempfile.TemporaryDirectory() as d:
        k = 1080 / (x1 - x0) * 1.6
        subprocess.run([ff._bin("ffmpeg"), "-v", "error", "-i", str(video), "-an", "-vf",
                        f"fps={READ_FPS}:start_time=0:round=near,crop={w}:{h}:{xa}:{ya},scale={round(w * k / 2) * 2}:-2:flags=lanczos", f"{d}/%05d.png"], check=True)
        pics = sorted(Path(d).glob("*.png"))
        for i, words in enumerate(_ocr(pics)):
            right = round(w * k) * .60
            row: dict = {"t": i / READ_FPS, "bid": None, "left": None, "sold": False, "raw": " ".join(x[4] for x in words)}
            for x, y, ww, hh, text in sorted(words, key=lambda e: e[1]):
                px, py = xa + x / k, ya + y / k                         # back to the video's own pixels
                if x + ww < right or (bx[0] < px < bx[2] - 14 and bx[1] < py < bx[3]):
                    continue
                if (m := re.match(r"^0?0:(\d\d)$|^(\d?\d):(\d\d)$", text)):
                    row["left"] = int(m[1]) if m[1] else int(m[2]) * 60 + int(m[3])
                elif text.lower().startswith("sold"):
                    row["sold"] = True
                elif row["bid"] is None and "$" in text and (m := MONEY.match(text.strip(".,"))):
                    row["bid"] = int(re.sub(r"\D", "", m[1]))
            # "Awaiting Next Item" is easier to read than the small red "Sold", which gets lost on a busy picture
            row["sold"] = row["sold"] or over(row["raw"])
            out.append(row)
    return out


def worth(video: Path, lay: dict) -> float | None:
    """The app's near-mint price: the leftmost amount in the box."""
    x0, y0, x1, y1 = lay["box"]
    with tempfile.TemporaryDirectory() as d:
        pics = _stills(video, 6, Path(d), f"crop={(x1 - x0) // 2 * 2}:{(y1 - y0) // 2 * 2}:{x0}:{y0},scale=1200:-2")
        seen = []
        for words in _ocr(pics):
            cash = sorted((x, t) for x, y, w, h, t in words if x < 330 and re.match(r"^\$[\d,]+(\.\d\d)?$", t))
            if cash:
                seen.append(float(cash[0][1].strip("$").replace(",", "")))
    return max(set(seen), key=seen.count) if seen else None


def money(v: float) -> str:
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"


def clean(rows: list[dict]) -> list[dict]:
    """Readings -> auctions: [{"bids": [(t, amount)], "timer": [(t, seconds)], "sold": t | None}]. A misread number is
    dropped: bids only go up, and a real one is still there in the next readings."""
    got = [(r["t"], r["bid"]) for r in rows if r["bid"] is not None]
    auctions: list[dict] = []
    cur, last = 0, 0.0
    for i, (t, v) in enumerate(got):
        nxt = [x for _, x in got[i + 1:i + 5]]
        if auctions and v == cur:
            continue
        if auctions and not nxt and v > cur * 3:                      # one last odd number, nothing after it
            continue
        over = auctions and any(r["sold"] for r in rows if last <= r["t"] < t)     # sold: the next number is the next card's
        if over and nxt and nxt[0] >= v or auctions and v < cur:
            if over or len(nxt) >= 3 and v < cur * .5 and all(x < cur * .5 for x in nxt[:3]):
                auctions.append({"bids": [(t, v)]})
                cur, last = v, t
            continue
        if nxt and sum(x >= v for x in nxt) * 2 < len(nxt):
            continue
        if not auctions:
            auctions.append({"bids": []})
        auctions[-1]["bids"].append((t, v))
        cur, last = v, t
    ends = [*(a["bids"][0][0] for a in auctions[1:]), rows[-1]["t"] + 1]
    for a, end in zip(auctions, ends):
        start = a["bids"][0][0]
        a["sold"] = next((r["t"] for r in rows if a["bids"][-1][0] <= r["t"] < end and r["sold"]), None)
        a["timer"] = _timer([r for r in rows if start <= r["t"] < end], a)
    return auctions


def _timer(rows, a) -> list[tuple[float, int]]:
    seen = [r for r in rows if r["left"] is not None]
    if len(seen) < .35 * max(1, sum(1 for r in rows if a["sold"] is None or r["t"] < a["sold"])):
        return []
    out: list[tuple[float, int]] = []
    val, at = None, 0.0
    for i, r in enumerate(rows):
        if a["sold"] is not None and r["t"] >= a["sold"]:
            break
        due = None if val is None else max(0, val - int(r["t"] - at))
        v = r["left"] if (r["left"] or 0) < 1800 else None
        if v is not None:
            later = [q["left"] for q in rows[i + 1:i + 6] if q["left"] is not None]
            # another number than expected has to keep counting down from there: an 8 read as a 3 doesn't
            holds = bool(later) and sum(0 <= v - n <= 3 for n in later) * 2 > len(later)
            fresh = any(0 <= r["t"] - t <= 1.5 for t, _ in a["bids"])
            if due is None or abs(v - due) <= 1 or (v > due and fresh) or holds:
                if due is None or v != due:
                    val, at = v, r["t"]
                due = v
        if due is not None and (not out or out[-1][1] != due):
            out.append((r["t"], due))
    return out


def measure(video: Path) -> dict | None:
    """Everything above for one recording, kept next to it: reading takes a minute or two."""
    memo = video.with_name("auction.json")
    if memo.exists():
        return json.loads(memo.read_text(encoding="utf-8")) or None
    lay = layout(video)
    got = {"layout": lay, "worth": worth(video, lay), "auctions": clean(read(video, lay))} if lay else {}
    memo.write_text(json.dumps(got), encoding="utf-8")
    return got or None


def main_auction(auctions: list[dict], start: float, end: float) -> dict | None:
    """The auction this clip is about: most bids inside it, then the later one."""
    def inside(a):
        return sum(start - 1 <= t <= end for t, _ in a["bids"]), a["bids"][0][0]
    hit = [a for a in auctions if a["bids"][0][0] < end and (a["sold"] or a["bids"][-1][0] + 60) > start]
    return max(hit, key=inside) if hit else None


def jump(bids, value: float | None) -> int | None:
    """Index of the one bid worth making noise about."""
    best = None
    for i in range(1, len(bids)):
        a, b = bids[i - 1][1], bids[i][1]
        if b >= 20 and (b >= 3 * a or (value and value >= 20 and b - a >= .35 * value)) and (best is None or b - a > bids[best][1] - bids[best - 1][1]):
            best = i
    return best


def saves(a: dict) -> list[tuple[float, int]]:
    """Bids that came in with 2 seconds or less on the clock."""
    out = []
    for t, _ in a["bids"][1:]:
        left = next((n for at, n in reversed(a["timer"]) if at < t - .3), None)
        if left is not None and left <= 2:
            out.append((t, left))
    return out


def pick_parts(a: dict, value, talk: list[tuple[float, float]], start: float, end: float, min_len: float) -> list[tuple[float, float]]:
    """Keep what is said and every bid that matters; an auction longer than TARGET_S loses its uneventful talk first."""
    bids = [b for b in a["bids"] if start <= b[0] <= end]
    big = jump(a["bids"], value)
    must = [(start, start + 1.2)]
    if big is not None:
        must.append((a["bids"][big][0] - 1.4, a["bids"][big][0] + 1.6))
    must += [(t - 1.6, t + 1.2) for t, _ in saves(a)[-3:]]
    if bids:
        must.append((bids[-1][0] - 1.0, bids[-1][0] + 1.2))
    if a["sold"]:
        must.append((a["sold"] - 3.0, a["sold"] + 2.2))
    must = tighten._merge([(max(start, x), min(end, y)) for x, y in must if min(end, y) > max(start, x)], tighten.MIN_CUT)
    rest = [p for p in talk if not any(x <= p[0] and p[1] <= y for x, y in must)]
    length = lambda ps: sum(y - x for x, y in tighten._merge(ps, tighten.MIN_CUT))
    news = lambda p: sum(p[0] - .5 <= t <= p[1] + .5 for t, _ in bids)
    parts = list(must)
    for p in sorted(rest, key=lambda p: (-news(p), p[0])):
        if length([*parts, p]) <= TARGET_S:
            parts.append(p)
    parts = tighten._merge(parts, tighten.MIN_CUT)
    while length(parts) < min(min_len, end - start) - .02:              # too short for the campaign: the parts grow
        parts = tighten._merge([(max(start, x - .2), min(end, y + .2)) for x, y in parts], tighten.MIN_CUT)
    return [(round(x * tighten.FPS) / tighten.FPS, round(y * tighten.FPS) / tighten.FPS) for x, y in parts]


def titles(a: dict, value: float | None, parts) -> list[tuple[float, str]]:
    """(moment in the recording, text). Only things the footage shows, and never the final price before it falls."""
    end = parts[-1][1]
    seen = lambda t: any(x - .3 <= t <= y for x, y in parts)
    out = [(parts[0][0], f"Worth {money(value)}. How high will it go?" if value else "How high will this card go?")]
    big = jump(a["bids"], value)
    if big is not None and seen(a["bids"][big][0]):
        t, b = a["bids"][big]
        out.append((t, f"Someone jumped from {money(a['bids'][big - 1][1])} to {money(b)}!"))
    if value:
        over = next((t for t, b in a["bids"] if b > value), None)
        if over is not None and over > parts[0][0] + 1 and (big is None or abs(over - a["bids"][big][0]) > 2):
            out.append((over, "It just passed its price!"))
    before = 0
    for t, left in saves(a):
        if seen(t) and not (big is not None and t == a["bids"][big][0]):      # the jump is the bigger news
            unit = f"{left} second{'' if left == 1 else 's'} left"
            out.append((t, f"{unit}… and a new bid!" if before % 2 else f"Saved with {unit}!"))
            before += 1
    if a["sold"] and a["sold"] < end:
        last = max((t for t, n in a["timer"] if n == 3), default=a["sold"] - 3)
        if last > a["bids"][-1][0]:
            out.append((last, "Last chance to bid"))
        d = a["bids"][-1][1] - (value or 0)
        out.append((a["sold"], "Would you pay that?" if not value or abs(d) < .1 * value else
                    f"{money(abs(round(d) or d))} over! Would you pay that?" if d > 0 else f"{money(abs(round(d) or d))} under! Good deal?"))
    out.sort()
    keep: list[tuple[float, str]] = []
    for t, x in out:                                          # each stays long enough to be read
        if keep and tighten.moved(t, parts) - tighten.moved(keep[-1][0], parts) < 1.3:
            if len(keep) > 1 and (a["sold"] and t >= a["sold"]):
                keep[-1] = (t, x)
            continue
        keep.append((t, x))
    return keep


def steps(a: dict, parts) -> list[dict]:
    """What the counter shows, on the finished clip's clock: {"t", "bid", "left", "sold", "new"}."""
    dur = sum(y - x for x, y in parts)
    ev = [(max(0.0, t - LATE), "bid", n) for t, n in a["bids"]] + [(max(0.0, t - LATE), "left", n) for t, n in a["timer"]]
    if a["sold"] is not None:
        ev.append((a["sold"] - LATE, "sold", True))
    cur = {"bid": None, "left": None, "sold": False}
    out: list[dict] = []
    for t, k, v in sorted(ev, key=lambda e: e[0]):
        cur[k] = v
        at = tighten.moved(t, parts)
        if at >= dur or cur["bid"] is None:
            continue
        row = {"t": round(at, 3), **cur}
        if out and at - out[-1]["t"] < .04:                    # same moment, or it happened inside a cut
            out[-1] = row
        else:
            out.append(row)
    was, sold = None, False
    for x in out:
        x["new"] = x["t"] > .05 and was is not None and (x["bid"] != was or x["sold"] != sold)
        was, sold = x["bid"], x["sold"]
    return out


def outer_box(video: Path, lay: dict) -> tuple[int, int, int, int]:
    """The price box with its round corners: the reader only sees the straight part of its border."""
    import cv2
    import numpy as np
    x0, y0, x1, y1 = lay["box"]
    W, H = lay["size"]
    m, k = round((x1 - x0) * .10), round((y1 - y0) * .25)
    with tempfile.TemporaryDirectory() as d:
        f = np.median(np.stack([cv2.imread(str(p)) for p in _stills(video, 7, Path(d))]), axis=0).astype(int)
    band = f[y0 + k:y1 - k]
    green = ((band[..., 1] > 90) & (band[..., 1] - band[..., 2] > 40) & (band[..., 1] - band[..., 0] > 40)).mean(axis=0) > .6
    left = np.flatnonzero(green[max(0, x0 - m):x0 + 6])
    right = np.flatnonzero(green[x1 - 6:min(W, x1 + m)])
    a = max(0, x0 - m) + int(left[0]) if len(left) else max(0, x0 - round(m * .5))
    b = x1 - 6 + int(right[-1]) + 1 if len(right) else min(W, x1 + round(m * .5))
    return max(0, a - 1), max(0, y0 - 2), min(W, b + 1), min(H, y1 + 2)


def _base(video: Path, lay: dict, parts, out: Path, opening: float = 0.0) -> Path:
    """Price box untouched on top, over a dark blurred copy of the stream; the card big below it.
    `opening`: seconds before the price box slides in; the card starts closer."""
    import cv2
    import numpy as np
    x0, y0, x1, y1 = lay["pic"]
    bx = outer_box(video, lay)
    even = lambda v: round(v / 2) * 2
    bw, bh = bx[2] - bx[0], bx[3] - bx[1]
    k = min(BOX_W / bw, 424 / bh)
    BW, BH = even(bw * k), even(bh * k)
    top, bottom = (bx[3] + 12, y0 + .735 * (y1 - y0)) if on_top(lay) else (y0 + .12 * (y1 - y0), bx[1] - 8)
    low = 1920 - SPLIT_Y
    if not on_top(lay):                                          # the stream's own buttons are up there, but the card matters more
        top = max(y0, min(top, bottom - .8 * (x1 - x0) * low / 1080))
    cw = min(x1 - x0, (bottom - top) * 1080 / low)
    ch = cw * low / 1080
    ty = top if on_top(lay) else bottom - ch                     # stay next to the box: that's where the card is held
    mask = np.zeros((BH, BW), np.uint8)
    rad = round(BW * .071)
    cv2.rectangle(mask, (rad, 0), (BW - rad - 1, BH), 255, -1)
    cv2.rectangle(mask, (0, rad), (BW, BH - rad - 1), 255, -1)
    for cx in (rad, BW - rad - 1):
        for cy in (rad, BH - rad - 1):
            cv2.circle(mask, (cx, cy), rad, 255, -1, cv2.LINE_AA)
    mp = out.with_name("mask.png")
    cv2.imwrite(str(mp), mask)
    f, lab = [], ""
    for i, (a, b) in enumerate(parts):
        z = OPEN_ZOOM if sum(y - x for x, y in parts[:i]) < opening - .2 else 1.09 if i % 2 else 1.0
        box_y = str(BOX_TOP)
        if opening:
            since = sum(y - x for x, y in parts[:i]) - opening
            box_y = f"'{BOX_TOP}-{BH + BOX_TOP}*pow(1-clip((t+{since:.4f})/0.28,0,1),3)'"
        w, h = even(cw / z), even(ch / z)
        x, y = x0 + round((x1 - x0 - w) / 2), round(ty + (ch - h) * .35)
        gh = even(min(ch, (x1 - x0) * SPLIT_Y / 1080))
        f.append(f"[0:v]trim={a:.4f}:{b:.4f},setpts=PTS-STARTPTS,split=3[p{i}][q{i}][r{i}];"
                 f"[q{i}]crop={w}:{h}:{x}:{y},scale=1080:{low}:flags=lanczos,setsar=1[c{i}];"
                 f"[r{i}]crop={even(x1 - x0) - 2}:{gh}:{x0}:{round(ty)},scale=270:168,boxblur=14:2,scale=1080:{SPLIT_Y},setsar=1,eq=brightness=-0.16:saturation=1.25[b{i}];"
                 f"[p{i}]crop={bw}:{bh}:{bx[0]}:{bx[1]},scale={BW}:{BH}:flags=lanczos,setsar=1,format=yuva420p[k{i}];[1:v]format=gray[m{i}];[k{i}][m{i}]alphamerge[x{i}];"
                 f"[b{i}][c{i}]vstack[t{i}];[t{i}][x{i}]overlay={(1080 - BW) // 2}:{box_y}:shortest=1,format=yuv420p[v{i}];"
                 f"[0:a]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS,afade=t=in:d=0.012,afade=t=out:st={b - a - .012:.4f}:d=0.012[a{i}]")
        lab += f"[v{i}][a{i}]"
    ff.ffmpeg("-i", str(video), "-loop", "1", "-i", str(mp), "-filter_complex", ";".join(f) + f";{lab}concat=n={len(parts)}:v=1:a=1[v][a]",
              "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-crf", "15", "-preset", "veryfast", "-r", str(tighten.FPS),
              "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(out))
    now = ff.loudness(out).get("integrated")
    if now is not None and now > -50:
        quiet = out.with_name("base_level.mp4")
        ff.ffmpeg("-i", str(out), "-c:v", "copy", "-af", f"volume={BASE_LUFS - now:.2f}dB", "-c:a", "aac", "-b:a", "192k", str(quiet))
        quiet.replace(out)
    return out


CSS = """
.ttl{position:absolute;left:0;right:0;top:474px;text-align:center;z-index:9}
.ttl span{display:inline-block;white-space:nowrap;background:#fff;color:#000;font-family:'Montserrat',sans-serif;font-weight:600;font-size:48px;line-height:1;padding:11px 24px 13px;border-radius:14px}
.cnt{position:absolute;left:0;right:0;top:558px;text-align:center;z-index:9}
.cnt .in{display:inline-flex;align-items:center;gap:22px;background:#fff;color:#000;border-radius:20px;padding:6px 30px;height:104px;box-shadow:0 10px 30px rgba(0,0,0,.45)}
.cnt i{font:600 40px 'Montserrat',sans-serif;color:#555}
.cnt b{font-family:'Inter Tight';font-weight:900;font-size:92px;letter-spacing:-.02em;line-height:1}
.cnt em{font:600 50px 'Montserrat',sans-serif;font-style:normal;color:#555;min-width:118px;text-align:right}
.cnt em.hot{color:#d3121f}
.opn{position:absolute;left:0;right:0;top:150px;text-align:center;z-index:9}
.opn .in{display:inline-block;background:#fff;color:#000;border-radius:44px;padding:20px 56px 30px;box-shadow:0 18px 50px rgba(0,0,0,.55)}
.opn i{display:block;font:600 52px 'Montserrat',sans-serif;color:#555;line-height:1}
.opn b{display:block;font-family:'Inter Tight';font-weight:900;font-size:330px;letter-spacing:-.03em;line-height:.98}
"""


def overlay(rows: list[dict], texts: list[tuple[float, str]], big: int | None, opening: float = 0.0) -> dict:
    """Title, counter and their sounds, as `extra` for bold_edit.compose. `big` = the amount that gets the impact.
    Until `opening` only the bid is on screen, huge; then it drops to its usual place and the title comes in."""
    body, tw, sfx = [], [], [("whoosh-short", opening or .10, SFX["whoosh-short"])]
    if opening:
        first = [r for r in rows if r["t"] < opening]
        rows = [{**first[-1], "t": opening, "new": False}] + [r for r in rows if r["t"] >= opening + .04]
        texts = [(max(t, opening), x) for t, x in texts]
        hit = [r["t"] for p, r in zip(first, first[1:]) if r["new"] and r["bid"] >= 2 * p["bid"]]          # real jumps, not steps
        for i, r in enumerate(first):
            body.append(f'<div class="opn" id="o{i}"><div class="in"><i>BID</i><b>{money(r["bid"])}</b></div></div>')
            tw.append(f"gsap.set('#o{i}',{{autoAlpha:0}});tl.set('#o{i}',{{autoAlpha:1}},{r['t']:.3f});"
                      f"tl.set('#o{i}',{{autoAlpha:0}},{first[i + 1]['t'] if i + 1 < len(first) else opening:.3f});")
            if r["new"]:
                tw.append(f"tl.fromTo('#o{i} .in',{{scale:{1.3 if r['t'] in hit else 1.12}}},{{scale:1,duration:.3,ease:'back.out(2)',immediateRender:false}},{r['t']:.3f});")
        if hit:
            body.append('<div id="flash"></div>')
            tw.append("gsap.set('#flash',{autoAlpha:0});")
            sfx.append(("whoosh-short", max(0.0, hit[0] - .42), SFX["whoosh-short"]))          # never open on silence
        for t in hit:
            tw.append(f"tl.fromTo('#flash',{{autoAlpha:.75}},{{autoAlpha:0,duration:.16,immediateRender:false}},{t:.3f});"
                      f"tl.fromTo('#stage',{{scale:1.12}},{{scale:1,duration:.4,ease:'power3.out',immediateRender:false}},{t:.3f});")
            sfx.append(("impact-bass-1", t, SFX["impact-bass-1"]))
        sfx += [("pop", r["t"], SFX["pop"]) for r in first if r["new"] and r["t"] not in hit]
        tw.append(f"tl.fromTo('#c0 .in',{{scale:2.2,y:-120}},{{scale:1,y:0,duration:.28,ease:'power3.out',immediateRender:false}},{opening:.3f});")
    for i, (t, x) in enumerate(texts):
        body.append(f'<div class="ttl" id="t{i}"><span>{html.escape(x)}</span></div>')
        tw.append(f"gsap.set('#t{i}',{{autoAlpha:0}});tl.set('#t{i}',{{autoAlpha:1}},{t:.3f});")
        if t:
            tw.append(f"tl.fromTo('#t{i} span',{{scale:1.18}},{{scale:1,duration:.16,ease:'back.out(2)',immediateRender:false}},{t:.3f});")
        if i + 1 < len(texts):
            tw.append(f"tl.set('#t{i}',{{autoAlpha:0}},{texts[i + 1][0]:.3f});")
    popped = -1.0
    for i, r in enumerate(rows):
        clock = "" if r["sold"] or r["left"] is None else f'<em class="{"hot" if r["left"] <= 3 else ""}">{r["left"] // 60}:{r["left"] % 60:02d}</em>'
        body.append(f'<div class="cnt" id="c{i}"><div class="in"><i>{"SOLD" if r["sold"] else "BID"}</i><b>{money(r["bid"])}</b>{clock}</div></div>')
        tw.append(f"gsap.set('#c{i}',{{autoAlpha:0}});tl.set('#c{i}',{{autoAlpha:1}},{r['t']:.3f});"
                  + (f"tl.set('#c{i}',{{autoAlpha:0}},{rows[i + 1]['t']:.3f});" if i + 1 < len(rows) else ""))
        if r["new"]:
            loud = r["sold"] or r["bid"] == big
            tw.append(f"tl.fromTo('#c{i} .in',{{scale:{1.45 if loud else 1.2}}},{{scale:1,duration:{.38 if loud else .22},ease:'back.out(2.2)',immediateRender:false}},{r['t']:.3f});")
            if loud:
                tw.append(f"tl.fromTo('#stage',{{scale:1.045}},{{scale:1,duration:.35,ease:'power3.out',immediateRender:false}},{r['t']:.3f});")
            if loud or r["t"] - popped > .3:
                name = "impact-bass-1" if loud else "pop"
                sfx.append((name, r["t"], SFX[name]))
                popped = r["t"]
    return {"css": CSS, "body": body, "tweens": tw, "sfx": sfx}


def make(src: Path, start: float, end: float, words: list[dict], rules: dict, proj: Path, final: Path, *,
         min_len: float = 10.0, max_len: float = 60.0, plan: dict | None = None) -> dict | None:
    """The whole edit. None = no price box or no bids to read: use the ordinary look.
    `plan` (hand-made) may give "parts", "titles" [(moment, text)], "auction" (corrected
    "bids", "timer" or "sold"), "worth", "fix" {heard: right} and "jump_open", the seconds at the
    start with nothing but the card and a huge bid: start the first part just before the bid jumps."""
    plan = plan or {}
    got = measure(src)
    if not got:
        return None
    if plan.get("parts"):
        start, end = plan["parts"][0][0], plan["parts"][-1][1]
    a = main_auction(got["auctions"], start, end)
    if not a:
        return None
    a = {**a, **(plan.get("auction") or {})}
    value = plan.get("worth", got["worth"])
    if plan.get("parts"):
        parts = [(round(x * tighten.FPS) / tighten.FPS, round(y * tighten.FPS) / tighten.FPS) for x, y in plan["parts"]]
    else:
        sound = src.with_name("speech.wav")
        ff.ffmpeg("-i", str(src), "-vn", "-ac", "1", str(sound))
        talk = tighten.plan(sound, words, ff.probe(src).duration)
        sound.unlink(missing_ok=True)
        talk = [(max(start, x), min(end, y)) for x, y in talk if min(end, y) - max(start, x) > tighten.MIN_KEEP]
        parts = pick_parts(a, value, talk, start, end, min_len + .3)
    opening = float(plan.get("jump_open") or 0)
    dur = sum(y - x for x, y in parts)
    if not min_len <= dur <= max_len:
        raise ValueError(f"the edit is {dur:.1f} s; the campaign allows {min_len:.0f} to {max_len:.0f} s")
    says = [(t, x) for t, x in (plan.get("titles") or titles(a, value, parts))]
    if long := [x for _, x in says if len(x) > TITLE_CHARS]:
        raise ValueError(f"title too long for one line: {long[0]}")
    texts = [(0.0 if not i else round(tighten.moved(max(0.0, t - LATE), parts), 3), x) for i, (t, x) in enumerate(says)]
    fix = plan.get("fix") or {}
    words = [{**w, "w": x} for w in words if (x := fix.get(w["w"].strip(), w["w"]))]          # "" = not a word anyone said
    proj.mkdir(parents=True, exist_ok=True)
    base = _base(src, got["layout"], parts, proj / "auction_base.mp4", opening)
    rows = steps(a, parts)
    big = jump(a["bids"], value)
    look = {**{k: v for k, v in rules.items() if not k.startswith("_")}, "caption_style": "box"}
    info = be.build_project(proj, base, tighten.move_words(words, parts), 0, dur, look, caption_y=CAPTION_Y,
                            extra=overlay(rows, texts, a["bids"][big][1] if big is not None else None, opening))
    be.render(proj, final, log=lambda *_: None)
    rd.level(final)
    return {**info, "punches": [r["t"] for r in rows if r["new"]], "parts": parts, "titles": texts, "worth": value}
