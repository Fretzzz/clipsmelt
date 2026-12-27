"""Finishing edit in the "bold" look of the video-edit skill (github.com/tenfoldmarc/video-edit-skill).

The pipeline renders a caption-free base (reframe + loudness), then this module writes a HyperFrames
composition on top of it using the skill's own fonts, look values, Reels safe zone and sound effects,
and renders it with the skill's pinned HyperFrames (`scripts/hf.py`).

Layout (1080x1920, stream footage in the square fit: picture spans y 420-1500):
  - campaign's required on-screen text: a pill at the top of the safe zone (y 250)
  - kinetic lowercase captions, word by word, in the top band above the faces (y 338-560),
    one yellow punch word now and then (brand words always), everything above y 1470
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import ffmpeg as ff

from . import captions

SKILL_DIR = Path(os.environ.get("VIDEO_EDIT_SKILL", Path.home() / ".claude" / "skills" / "video-edit"))
YEL = "#FAE67A"
BOLD_F = "contrast(1.07) saturate(.9) brightness(.97)"      # looks.md: bold grade
SFX_LEN = {"whoosh-short": .57, "pop": .72}
SFX_GAIN = 0.75                                             # SKILL.md hard rule 4
# Captions live in the top band, under the campaign tag: IRL selfie streams put the face in the
# lower half of the square, and the skill's hard rule is never to cover the face.
# One row only: the clean band between the tag (ends ~y 310) and the stream's own banner (~y 437).
MAX_ROWS = 1
ROW_TOP = (334,)
PUNCH_TOP = (318,)
MAX_ROW_CHARS = 20
MAX_PUNCH_CHARS = 10
WORD_PX = 96                                                # one-word captions (reference look)
STROKE_PX = 16                                              # paint-order:stroke -> ~8px visible outline
BOX_PX = 56                                                 # "box" style (brief: black text on a white box)
BOX_FONT = "'Montserrat',sans-serif"                     # TikTok Sans once its font file is installed
HOOK_ZONE = (35, 222, 1045, 470)                            # hook title box, top of the Reels safe zone
HOOK_LOW = (35, 1234, 970, 1400)                            # title spot when the price box is on top: between card and current bid
OPEN_TITLE_S = 3.2                                          # how long the opening title stays
PUNCH_GAP = 2.5                                             # seconds between punch words
STOP = set("""a an the and or but so to of in on at for with from by is are was were be been am i you he she it we
they me him her us them my your his its our their this that these those there here what who how why when where
just like yeah oh okay ok uh um gonna wanna gotta really very then than not no yes do does did have has had
can could would should will what's it's i'm you're that's don't can't""".split())


def skill_ready() -> bool:
    plat = SKILL_DIR / ".platform.json"
    if not plat.exists():
        return False
    rec = json.loads(plat.read_text(encoding="utf-8"))
    return bool(rec.get("ready")) and Path(rec.get("python", "")).exists()


def _platform() -> dict:
    return json.loads((SKILL_DIR / ".platform.json").read_text(encoding="utf-8"))


@dataclass
class Row:
    words: list[dict]
    punch: bool = False

    @property
    def text(self) -> str:
        return " ".join(w["t"] for w in self.words)


def _clean(words: list[dict], start: float, end: float, mask_profanity: bool) -> list[dict]:
    out = []
    for w in words:
        if w["e"] <= start or w["s"] >= end:
            continue
        t = (captions.mask(w["w"]) if mask_profanity else w["w"]).strip().lower()
        t = t.replace("—", " ").replace("–", " ").rstrip(",;:.?")   # no em dashes or end punctuation on screen
        if not t:
            continue
        out.append({"t": t, "s": max(w["s"], start) - start, "e": min(w["e"], end) - start})
    return out


def _is_punch(w: dict, brand: set[str], last_punch: float) -> bool:
    core = re.sub(r"[^a-z0-9']", "", w["t"])
    if core in brand or w["t"].startswith("$"):     # brand words and money amounts always pop
        return True
    if len(w["t"]) > MAX_PUNCH_CHARS or w["s"] - last_punch < PUNCH_GAP:
        return False
    if "'" in core:                     # contractions (there's, they're) never make good punch words
        return False
    return w["t"].endswith("!") or (len(core) >= 6 and core not in STOP)


def layout(words: list[dict], brand: set[str], words_per_caption: int = 1) -> list[list[Row]]:
    """Words -> caption groups. Default: one word on screen at a time (punch words in yellow).
    words_per_caption > 1: rows of a few words, a punch word gets its own row and closes its group."""
    if words_per_caption <= 1:
        out, last_punch = [], -99.0
        for w in words:
            punch = _is_punch(w, brand, last_punch)
            if punch:
                last_punch = w["s"]
            out.append([Row([w], punch=punch)])
        return out
    groups: list[list[Row]] = []
    group: list[Row] = []
    row: list[dict] = []
    last_punch = -99.0

    def close_row():
        nonlocal row
        if row:
            if len(group) >= MAX_ROWS:
                close_group()
            group.append(Row(row))
            row = []

    def close_group():
        nonlocal group
        if group:
            groups.append(group)
            group = []

    prev = None
    for w in words:
        if _is_punch(w, brand, last_punch):
            close_row()
            if len(group) >= MAX_ROWS:
                close_group()
            group.append(Row([w], punch=True))
            close_group()
            last_punch = w["s"]
        else:
            breaks = prev is not None and (w["s"] - prev["e"] > 0.5 or prev["t"][-1:] in ".?!")
            if row and (breaks or len(Row(row).text) + 1 + len(w["t"]) > MAX_ROW_CHARS):
                close_row()
                if breaks:
                    close_group()
            row.append(w)
        prev = w
    close_row()
    close_group()
    return groups


def _one_word(groups: list[list[Row]], dur: float, spots: list | None,
              box: bool = False) -> tuple[list[str], list[str], list[float]]:
    """Reference look: one heavy white uppercase word with a black outline, on every spoken word,
    placed per stretch where it does not cover the subject (see placement.py)."""
    body, tw, punches = [], [], []
    for g, rows in enumerate(groups):
        w = rows[0].words[0]
        a = w["s"]
        nxt = groups[g + 1][0].words[0]["s"] if g + 1 < len(groups) else dur
        b = min(nxt, w["e"] + 0.25)
        x, y = (540, 1150)
        if spots:                          # where the word spends most of its time on screen
            mid = (a + b) / 2
            sp = next((s for s in spots if s.t0 <= mid < s.t1), spots[-1])
            x, y = sp.x, sp.y
        if box:
            cls, text = "bw", w["t"]
        else:
            cls, text = ("ow pw" if rows[0].punch else "ow"), w["t"].upper()
        body.append(f'<div id="g{g}" class="grp1" style="left:{x}px;top:{y}px"><span id="w{g}" class="{cls}">'
                    f'{html.escape(text)}</span></div>')
        tw.append(f"gsap.set('#g{g}',{{autoAlpha:0}});")
        tw.append(f"tl.set('#g{g}',{{autoAlpha:1}},{a:.3f});")
        tw.append(f"tl.fromTo('#w{g}',{{scale:1.14}},{{scale:1,duration:.08,ease:'power2.out',immediateRender:false}},{a:.3f});")
        if b < dur - .01:
            tw.append(f"tl.set('#g{g}',{{autoAlpha:0}},{b:.3f});")
        if rows[0].punch:
            punches.append(a)
    return body, tw, punches


def compose(words: list[dict], dur: float, rules: dict, safe: bool = False,
            spots: list | None = None, hook_top: int = 250) -> tuple[str, list[float]]:
    """-> (index.html, punch times)."""
    brand = {re.sub(r"[^a-z0-9]", "", h.lower()) for h in rules.get("required_hashtags") or []}
    brand |= {re.sub(r"[^a-z0-9]", "", b.lower()) for b in rules.get("brand_words") or []}
    per = int(rules.get("caption_words", 1))
    box = rules.get("caption_style") == "box"
    groups = layout(words, brand, per)
    linger = 1.2
    body, tw, punches = [], [], []
    if per <= 1:
        body, tw, punches = _one_word(groups, dur, spots, box=box)
        groups = []
    for g, rows in enumerate(groups):
        a = rows[0].words[0]["s"]
        nxt = groups[g + 1][0].words[0]["s"] if g + 1 < len(groups) else dur
        b = min(nxt, rows[-1].words[-1]["e"] + linger)
        body.append(f'<div id="g{g}" class="grp">')
        for r, row in enumerate(rows):
            top = PUNCH_TOP[r] if row.punch else ROW_TOP[r]
            cls = "dw md y" if row.punch else "dw sm"
            if row.punch and len(rows) == 1:
                top = PUNCH_TOP[0]
            spans = "".join(f'<span id="w{g}-{r}-{k}" class="wd">{html.escape(w["t"])}</span>{" " if k < len(row.words) - 1 else ""}'
                            for k, w in enumerate(row.words))
            body.append(f'<div class="{cls}" style="left:0;right:0;text-align:center;top:{top}px">{spans}</div>')
            for k, w in enumerate(row.words):
                wid = f"#w{g}-{r}-{k}"
                tw.append(f"gsap.set('{wid}',{{autoAlpha:0}});")
                tw.append(f"tl.fromTo('{wid}',{{autoAlpha:0,scale:1.22,filter:'blur(22px)'}},{{autoAlpha:1,scale:1,"
                          f"filter:'blur(0px)',duration:.2,ease:'power3.out',immediateRender:false}},{max(a, w['s'] - .05):.3f});")
            if row.punch:
                punches.append(row.words[0]["s"])
        body.append("</div>")
        tw.append(f"gsap.set('#g{g}',{{autoAlpha:1}});")
        if b < dur - .01:
            tw.append(f"tl.to('#g{g}',{{autoAlpha:0,scale:.96,filter:'blur(16px)',duration:.12,ease:'power2.in'}},{b - .12:.3f});")
            tw.append(f"tl.set('#g{g}',{{autoAlpha:0}},{b:.3f});")
    tags = "".join(f'<div class="tag">{html.escape(t)}</div>' for t in rules.get("required_on_screen_text") or [])
    hook = (rules.get("_hook") or "").strip() if box or rules.get("open_title") else ""
    cold = float(rules.get("_cold_open_s") or 0)
    if hook:
        body.append(f'<div id="hook" style="top:{hook_top}px"><span>{html.escape(hook)}</span></div>')
        tw.append("tl.fromTo('#hook',{autoAlpha:0,y:-14},{autoAlpha:1,y:0,duration:.25,ease:'power2.out',immediateRender:false},0);")
        if not box:                    # it sells the first seconds, then leaves the picture free
            tw.append(f"tl.to('#hook',{{autoAlpha:0,y:-14,duration:.2,ease:'power2.in'}},{min(OPEN_TITLE_S, dur - .3):.3f});")
    if cold:                           # a quick flash marks the jump back to the start
        body.append('<div id="flash"></div>')
        tw.append(f"gsap.set('#flash',{{autoAlpha:0}});tl.set('#flash',{{autoAlpha:.75}},{cold:.3f});"
                  f"tl.to('#flash',{{autoAlpha:0,duration:.18}},{cold + .03:.3f});")

    sfx = [("whoosh-short", .10, .25)] + ([("whoosh-short", max(.7, cold - .12), .25)] if cold else []) + [("pop", t, .18) for t in punches]
    audio, lanes = [], []
    for k, (name, t, vol) in enumerate(sorted(sfx, key=lambda x: x[1])):
        d = min(SFX_LEN[name], dur - t)
        if d <= .05:
            continue
        lane = next((i for i, end in enumerate(lanes) if end <= t), None)
        if lane is None:
            lanes.append(0.0)
            lane = len(lanes) - 1
        lanes[lane] = t + d
        audio.append(f'<audio id="sfx{k}" src="assets/sfx/{name}.mp3" data-start="{t:.3f}" data-duration="{d:.3f}" '
                     f'data-track-index="{10 + lane}" data-volume="{vol * SFX_GAIN:.3f}"></audio>')

    lead = [] if box else [f"gsap.set('.g',{{filter:'{BOLD_F}'}});"]    # box style: no grade on the brand's price box
    tw = lead + ["tl.fromTo('#stage',{scale:1.05},{scale:1,duration:.32,ease:'power2.out',immediateRender:false},0);"] + tw
    nl = "\n"
    page = f'''<!doctype html>
<html lang="en" data-resolution="portrait">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920" />
<link rel="stylesheet" href="assets/fonts/fonts.css" />
<script src="https://cdn.jsdelivr.net/npm/gsap@3.14.2/dist/gsap.min.js"></script>
<style>{CSS}</style>
</head>
<body>
<div id="root" data-composition-id="main" data-start="0" data-duration="{dur:.3f}" data-width="1080" data-height="1920">
  <audio id="bga" src="assets/aroll.mp4" data-start="0" data-media-start="0" data-duration="{dur:.3f}" data-track-index="2" data-volume="1"></audio>
{nl.join(audio)}
  <div id="stage">
    <video id="bgv" class="full g" src="assets/aroll.mp4" muted playsinline data-start="0" data-media-start="0" data-duration="{dur:.3f}" data-track-index="0"></video>
  </div>
{'' if box else '  <div id="dtone" class="fx"></div><div id="dvig" class="fx"></div><div id="dgrad" class="fx"></div>'}
  <div id="tags">{tags}</div>
{nl.join(body)}
{SAFE_GUIDE if safe else ''}
</div>
<script>
const tl = gsap.timeline({{ paused: true }});
{nl.join(tw)}
tl.set({{}}, {{}}, {dur:.3f});
window.__timelines["main"] = tl;
</script>
</body>
</html>
'''
    return page, punches


CSS = f'''
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:1080px;height:1920px;overflow:hidden;background:#000}}
#root{{position:relative;width:1080px;height:1920px;overflow:hidden;background:#000}}
#stage{{position:absolute;inset:0;transform-origin:50% 45%}}
.full{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}}
.fx{{position:absolute;inset:0;pointer-events:none}}
#dtone{{z-index:7;background:linear-gradient(180deg,rgba(20,55,75,.16),rgba(60,40,20,.08));mix-blend-mode:soft-light}}
#dvig{{z-index:7;background:radial-gradient(95% 62% at 50% 46%,rgba(0,0,0,0) 55%,rgba(0,0,0,.42) 100%)}}
#dgrad{{z-index:7;background:linear-gradient(180deg,rgba(0,0,0,.34) 0%,rgba(0,0,0,0) 22%,rgba(0,0,0,0) 58%,rgba(0,0,0,.30) 100%)}}
#tags{{position:absolute;left:35px;right:35px;top:250px;z-index:9;display:flex;flex-direction:column;align-items:center;gap:10px}}
.tag{{padding:10px 22px;border-radius:99px;background:rgba(10,10,12,.72);color:#fff;font:600 38px Inter;letter-spacing:-.3px;
  white-space:nowrap;box-shadow:0 10px 30px rgba(0,0,0,.35)}}
.grp{{position:absolute;inset:0;z-index:8;pointer-events:none;transform-origin:50% 66%}}
.dw{{position:absolute;color:#fff;font-family:'Inter Tight';font-weight:900;letter-spacing:-.05em;line-height:.9;
  text-shadow:0 10px 40px rgba(0,0,0,.55),0 2px 8px rgba(0,0,0,.35);white-space:nowrap;padding:0 35px}}
.wd{{display:inline-block;transform-origin:50% 60%}}
.sm{{font-size:84px;font-weight:800;letter-spacing:-.04em}}
.md{{font-size:124px}}
.y{{color:{YEL}}}
.grp1{{position:absolute;z-index:8;pointer-events:none;transform:translate(-50%,-50%)}}
.ow{{display:inline-block;white-space:nowrap;color:#fff;font-family:'Inter Tight';font-weight:900;font-size:{WORD_PX}px;
  letter-spacing:-.01em;line-height:1;-webkit-text-stroke:{STROKE_PX}px #000;paint-order:stroke fill;
  text-shadow:0 6px 0 rgba(0,0,0,.55),0 10px 26px rgba(0,0,0,.45);transform-origin:50% 55%}}
.pw{{font-size:{WORD_PX + 12}px}}
.bw{{display:inline-block;white-space:nowrap;color:#000;background:#fff;font-family:{BOX_FONT};font-weight:600;
  font-size:{BOX_PX}px;line-height:1.15;padding:8px 22px 10px;border-radius:14px;box-shadow:0 6px 18px rgba(0,0,0,.35);
  transform-origin:50% 55%}}
#flash{{position:absolute;inset:0;z-index:20;background:#fff;pointer-events:none}}
#hook{{text-wrap:balance;position:absolute;left:60px;right:60px;top:250px;z-index:9;text-align:center;pointer-events:none}}
#hook span{{display:inline;color:#000;background:#fff;font-family:{BOX_FONT};font-weight:600;font-size:50px;
  line-height:1.42;padding:6px 20px;border-radius:12px;-webkit-box-decoration-break:clone;box-decoration-break:clone}}
'''

SAFE_GUIDE = ('<div style="position:absolute;inset:0;z-index:99;pointer-events:none">'
              '<div style="position:absolute;left:0;right:0;top:0;height:220px;background:rgba(255,0,0,.28)"></div>'
              '<div style="position:absolute;left:0;right:0;top:1470px;bottom:0;background:rgba(255,0,0,.28)"></div>'
              '<div style="position:absolute;left:0;width:35px;top:220px;height:1250px;background:rgba(255,0,0,.28)"></div>'
              '<div style="position:absolute;right:0;width:35px;top:220px;height:935px;background:rgba(255,0,0,.28)"></div>'
              '<div style="position:absolute;right:0;width:100px;top:1155px;height:315px;background:rgba(255,0,0,.28)"></div></div>')


def build_project(proj: Path, base: Path, words: list[dict], start: float, end: float, rules: dict,
                  safe: bool = False, content: tuple[int, int, int, int] | None = None,
                  prefer_y: float | None = None, stacked: list[tuple] | None = None) -> dict:
    """Write a HyperFrames project for one clip. `words` are transcript words in source time. `stacked` are
    the stretches (seconds into this video) with the app panel on top: words stay off the prize and its value there."""
    tpl = SKILL_DIR / "assets" / "template"
    (proj / "assets").mkdir(parents=True, exist_ok=True)
    for name in ("hyperframes.json", "package.json"):
        shutil.copyfile(tpl / name, proj / name)
    for d in ("fonts", "sfx"):
        shutil.copytree(tpl / "assets" / d, proj / "assets" / d, dirs_exist_ok=True)
    shutil.copyfile(base, proj / "assets" / "aroll.mp4")
    dur = end - start
    ws = _clean(words, start, end, rules.get("mask_profanity", True))
    spots = None
    hook_top = 250
    title_zone = HOOK_ZONE
    box = rules.get("caption_style") == "box"
    opener = None                    # the opening title's box; words avoid it only while it is up
    if not box and rules.get("open_title") and rules.get("_hook"):
        from . import placement
        w, h = title_size(rules["_hook"])
        # stacked clips: on the seam, below the card and its price and above the lower face. The face finder
        # misses people in hats and glasses, so a fixed spot is safer there.
        y = int(prefer_y) - 30 if prefer_y is not None else placement.plan_title(base, OPEN_TITLE_S, w, h)
        hook_top = y - h // 2
        opener = (540 - w // 2, hook_top - 10, 540 + w // 2, hook_top + h + 10)
    if int(rules.get("caption_words", 1)) <= 1:
        from . import placement
        n = len(rules.get("required_on_screen_text") or [])
        forbid = [(35, 240, 1045, 250 + 70 * n + 10)] if n else []
        if box:
            pb = price_box_rects(base)               # brief: never cover the green price box
            forbid += pb
            on_top = bool(pb) and pb[0][1] < HOOK_ZONE[3]        # box where the title normally goes: title moves low
            if on_top:
                hook_top = HOOK_LOW[1] + 12
            elif pb:                                             # brief: no text on the card, so the title sits above it
                hook_top, title_zone = 150, (35, 130, 1045, 330)
            if rules.get("_hook"):
                forbid.append(HOOK_LOW if on_top else title_zone)
            if pb and prefer_y is None:              # sit on the price box's edge that faces the card
                prefer_y = pb[0][3] + 18 if on_top else max(560, pb[0][1] - 18)
        intervals = []
        for i, w in enumerate(ws):
            nxt = ws[i + 1]["s"] if i + 1 < len(ws) else dur
            if box:
                width = int(len(w["t"]) * BOX_PX * 0.62) + 44
            else:
                px = WORD_PX + (12 if w["t"].startswith("$") else 0)
                width = int(len(w["t"]) * px * 0.72) + 2 * STROKE_PX
            intervals.append((w["s"], min(nxt, w["e"] + 0.25), width))
        if box and pb:
            # A card often fills the frame, so there is no "clear" spot to plan for: hold every word on one
            # line touching the top of the price box, where at most the card's bottom edge is behind it.
            spots = [placement.Spot(a, b, 540, prefer_y) for a, b, _ in intervals]
        else:
            in_stack = lambda a, b: any(a < q and b > p for p, q in stacked or [])
            planned = [(a, b, wd, ([opener] if opener and a < OPEN_TITLE_S + .2 else [])
                        + (list(PRIZE) if in_stack(a, b) else [])) for a, b, wd in intervals]
            spots = placement.plan_words(base, planned, dur, forbid, content=content, prefer_y=prefer_y,
                                         also_y=[PRIZE_GAP_Y] if stacked else None)
    page, punches = compose(ws, dur, rules, safe=safe, spots=spots, hook_top=hook_top)
    (proj / "index.html").write_text(page, encoding="utf-8", newline="\n")
    return {"duration": dur, "words": len(ws), "punches": [round(p, 2) for p in punches],
            "caption_spots": [(round(s.t0, 1), s.x, s.y) for s in spots or []]}


# Stacked clips, app panel on top: the won card with its label, and the total value under it. The line
# between the two is free (only the small words "Total Value" are there).
PRIZE = ((240, 0, 840, 645), (300, 799, 780, 845))
PRIZE_GAP_Y = 722


def title_size(text: str) -> tuple[int, int]:
    """Rough width and height of the title box (#hook: 50 px letters, balanced lines, 960 px wide at most)."""
    lines = max(1, -(-len(text) // 30))
    return min(960, -(-len(text) // lines) * 31 + 60), lines * 71 + 12


def _green_box(f) -> tuple[int, int, int, int] | None:
    """The price box in one RGB frame (any size): two long green horizontal lines, one above the other,
    starting at about the same x. A green stream light or button never has both."""
    import cv2
    import numpy as np
    H, W = f.shape[:2]
    r, g, b = (f[..., k].astype(int) for k in range(3))
    m = ((g > 120) & (g - r > 60) & (g - b > 60)).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8))
    line = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((1, int(0.38 * W)), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(line, 8)
    ln = sorted((tuple(int(v) for v in st[i][:4]) for i in range(1, n) if st[i][3] <= 0.02 * H), key=lambda e: e[1])
    best = None
    for a in ln:
        for c in ln:
            h = c[1] + c[3] - a[1]
            if 0.10 * H <= h <= 0.32 * H and abs(a[0] - c[0]) <= 0.05 * W and abs(a[2] - c[2]) <= 0.12 * W:
                x0, x1 = min(a[0], c[0]), max(a[0] + a[2], c[0] + c[2])
                if best is None or (x1 - x0) * h > (best[2] - best[0]) * (best[3] - best[1]):
                    best = (x0, a[1], x1, a[1] + h)
    return best


def price_box_rects(video: Path, samples: int = 8) -> list[tuple[int, int, int, int]]:
    """Where the app's floating price box sits (top or bottom of the frame), as one 1080x1920 rect."""
    try:
        import numpy as np
        dur = ff.probe(video).duration or 1
        raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(video), "-an", "-vf",
                              f"fps={samples / dur:.5f},scale=540:960", "-frames:v", str(samples),
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        frames = np.frombuffer(raw[: len(raw) // (540 * 960 * 3) * (540 * 960 * 3)], np.uint8).reshape(-1, 960, 540, 3)
        found = [r for r in map(_green_box, frames) if r]
        if not found:
            return []
        q = np.median(np.array(found), axis=0) * 2          # the box does not move; the median drops a stray frame
        pad = 24
        return [(max(0, int(q[0]) - pad), max(0, int(q[1]) - pad), min(1080, int(q[2]) + pad), min(1920, int(q[3]) + pad))]
    except Exception:               # placement still works without it
        return []


def hf(proj: Path, *args: str, log=print) -> None:
    rec = _platform()
    cmd = [*rec["hf"], *args]
    p = subprocess.run(cmd, cwd=proj, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"hyperframes {args[0]} failed: {(p.stderr or p.stdout)[-1500:]}")
    log((p.stdout or "").strip()[-400:])


def render(proj: Path, out: Path, log=print) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    hf(proj, "lint", log=log)
    hf(proj, "render", "-o", str(out), "--quality", "high", log=log)
    return out
