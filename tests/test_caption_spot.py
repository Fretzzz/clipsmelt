"""Captions have one fixed spot in the lower middle, in every clip; titles keep out of it."""
import re
import subprocess

import pytest

from clipagent.media import bold_edit as be
from clipagent.media import captions, placement

WORDS = [{"w": w, "s": 100 + i, "e": 100.6 + i} for i, w in enumerate(["we", "open", "it", "now"])]
SPOT = (captions.CAPTION_X, captions.CAPTION_Y)


@pytest.fixture
def base(tmp_path):
    v = tmp_path / "base.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0x181830:s=540x960:r=10:d=5",
                    "-pix_fmt", "yuv420p", str(v)], check=True)
    return v


def test_lower_middle():
    assert SPOT[0] == 540 and .55 < SPOT[1] / 1920 < .7


def test_preview_words_never_move(tmp_path):
    ass = captions.build(WORDS, 100.0, 105.0, tmp_path / "c.ass").read_text(encoding="utf-8")
    assert re.findall(r"\\pos\((\d+),(\d+)\)", ass) == [(str(SPOT[0]), str(SPOT[1]))] * 4


@pytest.fixture
def skill(tmp_path, monkeypatch):
    tpl = tmp_path / "skill" / "assets" / "template"          # stands in for the video-edit skill
    for d in ("fonts", "sfx"):
        (tpl / "assets" / d).mkdir(parents=True)
    for name in ("hyperframes.json", "package.json"):
        (tpl / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(be, "SKILL_DIR", tmp_path / "skill")


@pytest.mark.parametrize("rules, seam, price", [
    ({}, None, None), ({"open_title": True}, None, None), ({"open_title": True}, 960, None),
    ({"caption_style": "box"}, None, None), ({"caption_style": "box"}, None, (150, 60, 930, 440)),
    ({"caption_style": "box"}, None, (60, 1290, 1000, 1700))])
def test_final_words_never_move_and_the_title_stays_off_them(tmp_path, base, skill, monkeypatch, rules, seam, price):
    monkeypatch.setattr(be, "price_box_rects", lambda v: [price] if price else [])
    title = "This Gengar is worth $725 and the bids went to $1,100"
    be.build_project(tmp_path / "p", base, WORDS, 100.0, 105.0, {**rules, "_hook": title}, seam_y=seam)
    page = (tmp_path / "p" / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'class="grp1" style="left:(\d+)px;top:(\d+)px"', page) == [(str(SPOT[0]), str(SPOT[1]))] * 4
    top = re.search(r'id="hook" style="top:(\d+)px"', page)
    assert bool(top) == bool(rules)
    if top:
        y, half = int(top[1]), 48 if rules.get("caption_style") == "box" else 64
        assert y + be.title_size(title)[1] <= SPOT[1] - half or y >= SPOT[1] + half


def test_a_price_box_on_the_spot_moves_the_whole_clip_above_it(tmp_path, base, skill, monkeypatch):
    monkeypatch.setattr(be, "price_box_rects", lambda v: [(0, 1068, 936, 1602)])
    be.build_project(tmp_path / "p", base, WORDS, 100.0, 105.0, {"caption_style": "box", "_hook": "A title"})
    ys = {int(y) for y in re.findall(r'class="grp1" style="left:540px;top:(\d+)px"', (tmp_path / "p" / "index.html").read_text(encoding="utf-8"))}
    assert len(ys) == 1 and ys.pop() + be.BOX_PX <= 1068


def test_a_floating_title_leaves_the_caption_spot_free(base):
    y = placement.plan_title(base, 3.2, 800, 154)
    assert abs(y - SPOT[1]) >= (154 + placement.CAPTION_H) / 2
